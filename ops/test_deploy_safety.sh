#!/usr/bin/env bash
# FAB-0106 A4/A5/A6 (auditoria FAB-0105, Q01 rev 56/57/58): segurança do deploy e da reinstalação.
#  A4  rollback restaura o banco só com a bridge e os serviços que gravam CONFIRMADAMENTE
#      parados; se algum não parar, aborta sem tocar no banco;
#  A5  INT/TERM/HUP durante a troca de runtime executam o rollback (antes só ERR);
#  A6  install.sh numa VM já instalada exige --reapply; marcador sem checkout .git é recusado
#      (nunca apaga/clona); --reapply para os serviços (parada confirmada), faz backup completo
#      (código, banco, env, runtime, configuração) e restaura tudo em falha ou sinal.
# As funções são extraídas dos scripts reais (como test_release_ref_resolution.sh); systemctl é
# simulado e todo o estado fica num diretório temporário.
set -Eeuo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
DEPLOY="${ROOT}/ops/deploy_release_v2.sh"
INSTALL="${ROOT}/ops/install.sh"
TMP="$(mktemp -d)"
trap 'rm -rf "${TMP:?}"' EXIT
PYTHON_BIN="${RC_TEST_PYTHON:-python3}"
export PYTHON_BIN

extract() {  # extract <arquivo> <função>
  local source
  source="$(awk -v name="$2" '
    $0 ~ "^" name "\\(\\) \\{" { capture=1 }
    capture { print }
    capture && /^}$/ { exit }
  ' "$1")"
  [[ -n "${source}" ]] || { echo "FALHA: função $2 não encontrada em $1" >&2; exit 1; }
  printf '%s\n' "${source}"
}

fail() { echo "FALHA: $*" >&2; exit 1; }

make_db() {  # make_db <arquivo> <valor>
  "${PYTHON_BIN}" - "$1" "$2" <<'PY'
import sqlite3, sys
c = sqlite3.connect(sys.argv[1])
c.execute("create table if not exists t(v text)")
c.execute("delete from t")
c.execute("insert into t values (?)", (sys.argv[2],))
c.commit()
c.close()
PY
}

read_db() {
  "${PYTHON_BIN}" -c 'import sqlite3,sys; print(sqlite3.connect(sys.argv[1]).execute("select v from t").fetchone()[0])' "$1"
}

# systemctl simulado: estado por unit em $UNITS_DIR/<unit>; units listadas em $STUCK não param.
cat >"${TMP}/fake_systemctl.sh" <<'SH'
systemctl() {
  local cmd="${1:-}"; shift || true
  local quiet=0 unit
  echo "systemctl ${cmd} $*" >>"${CALLS}"
  case "${cmd}" in
    stop)
      for unit in "$@"; do
        [[ " ${STUCK:-} " == *" ${unit} "* ]] && continue
        echo inactive >"${UNITS_DIR}/${unit}"
      done
      # Sinal exatamente na janela: serviços já parados, runtime ainda intacto.
      if [[ -n "${SIGNAL_ON_STOP:-}" ]]; then local sig="${SIGNAL_ON_STOP}"; SIGNAL_ON_STOP=""; kill -"${sig}" $$; fi ;;
    start|restart)
      for unit in "$@"; do
        if [[ " ${FAIL_RESTART:-} " == *" ${unit} "* ]]; then return 1; fi
        echo active >"${UNITS_DIR}/${unit}"
      done ;;
    is-active)
      [[ "${1:-}" == "--quiet" ]] && { quiet=1; shift; }
      [[ "$(cat "${UNITS_DIR}/$1" 2>/dev/null || echo inactive)" == active ]] ;;
    show)
      # show -p ActiveState --value <unit>
      cat "${UNITS_DIR}/${4}" 2>/dev/null || echo inactive ;;
    daemon-reload) : ;;
  esac
}
python3() {
  echo "python3 $*" >>"${CALLS}"
  "${PYTHON_BIN}" "$@" || return $?
  if [[ -n "${SIGNAL_ON_SNAPSHOT:-}" ]]; then local sig="${SIGNAL_ON_SNAPSHOT}"; SIGNAL_ON_SNAPSHOT=""; kill -"${sig}" $$; fi
}
chown() { [[ -z "${FAIL_CHOWN:-}" ]]; }
# mv com sinal na janela exata: SIGNAL_ON_MV=before:SIG|after:SIG, no 1º mv cujo destino termina
# em MV_MATCH (antes do mv = intenção registrada e nada movido; depois = movido e nada mais).
mv() {
  local dest="${*: -1}" spec when sig
  if [[ -n "${SIGNAL_ON_MV:-}" && "${dest}" == *"${MV_MATCH:-.before-reapply}" ]]; then
    spec="${SIGNAL_ON_MV}"; SIGNAL_ON_MV=""; when="${spec%%:*}"; sig="${spec#*:}"
    if [[ "${when}" == before ]]; then kill -"${sig}" $$; fi
    command mv "$@" || return $?
    if [[ "${when}" == after ]]; then kill -"${sig}" $$; fi
    return 0
  fi
  command mv "$@"
}
SH

# ---------------------------------------------------------------- A5: sinais disparam rollback
SIGNAL_FUNCS="$(extract "${DEPLOY}" arm_rollback_traps)
$(extract "${DEPLOY}" disarm_rollback_traps)"
for pair in INT:130 TERM:143 HUP:129; do
  sig="${pair%%:*}"; expected="${pair##*:}"
  marker="${TMP}/rollback-${sig}"
  set +e
  bash -c "${SIGNAL_FUNCS}
rollback() { echo rolled >>'${marker}'; }
arm_rollback_traps
kill -${sig} \$\$
sleep 5
echo 'não deveria continuar' >>'${marker}.cont'" 2>/dev/null
  rc=$?
  set -e
  [[ -f "${marker}" && "$(cat "${marker}")" == "rolled" ]] || fail "SIG${sig} não executou o rollback"
  [[ ! -e "${marker}.cont" ]] || fail "deploy continuou depois de SIG${sig}"
  [[ ${rc} -eq ${expected} ]] || fail "SIG${sig}: código ${rc}, esperado ${expected}"
done
set +e
exec 3>&2 2>/dev/null  # o shell pai anuncia "Terminated" (esperado aqui)
( bash -c "${SIGNAL_FUNCS}
rollback() { echo rolled >>'${TMP}/rollback-disarmed'; }
arm_rollback_traps
disarm_rollback_traps
kill -TERM \$\$
sleep 5" ) 2>/dev/null
exec 2>&3 3>&-
set -e
[[ ! -e "${TMP}/rollback-disarmed" ]] || fail "rollback disparado depois de disarm_rollback_traps"
[[ "$(extract "${DEPLOY}" rollback | sed -n '2,4p')" == *"trap '' INT TERM HUP"* ]] \
  || fail "rollback não ignora INT/TERM/HUP enquanto restaura"
echo "A5 INT/TERM/HUP executam o rollback; após validar, não: OK"

# ------------------------------------- A4: restaurar o banco só com bridge/serviços parados
A4_FUNCS="$(extract "${DEPLOY}" unit_stopped)
$(extract "${DEPLOY}" restore_db_snapshot)"
run_restore() {  # run_restore <stuck-units> -> código de saída
  local dir="${TMP}/a4-$1"
  mkdir -p "${dir}/units"
  make_db "${dir}/live.db" live
  make_db "${dir}/snap.db" snapshot
  for unit in rc-geradores-bridge rc-geradores-api rc-geradores-worker; do echo active >"${dir}/units/${unit}"; done
  set +e
  CALLS="${dir}/calls" UNITS_DIR="${dir}/units" STUCK="$2" bash -c "
source '${TMP}/fake_systemctl.sh'
${A4_FUNCS}
DB_SNAPSHOT='${dir}/snap.db'; DB_FILE='${dir}/live.db'
SWAP_SERVICES=(rc-geradores-api rc-geradores-worker)
systemctl stop \"\${SWAP_SERVICES[@]}\"
restore_db_snapshot" 2>"${dir}/err"
  local rc=$?
  set -e
  echo "${rc}"
}
rc="$(run_restore ok '')"
[[ "${rc}" == 0 ]] || fail "restore com serviços parados falhou (${rc}): $(cat "${TMP}/a4-ok/err")"
[[ "$(read_db "${TMP}/a4-ok/live.db")" == snapshot ]] || fail "banco não restaurado do snapshot"
grep -n "stop rc-geradores-bridge" "${TMP}/a4-ok/calls" >/dev/null || fail "bridge não foi parada"
[[ "$(grep -n 'stop rc-geradores-bridge' "${TMP}/a4-ok/calls" | cut -d: -f1)" -lt \
   "$(grep -n '^python3' "${TMP}/a4-ok/calls" | cut -d: -f1)" ]] || fail "banco trocado antes de parar a bridge"
# Q01 rev 56 (1): a bridge não para -> aborta SEM tocar no banco.
rc="$(run_restore bridge rc-geradores-bridge)"
[[ "${rc}" != 0 ]] || fail "restore deveria abortar com a bridge ativa"
[[ "$(read_db "${TMP}/a4-bridge/live.db")" == live ]] || fail "banco sobrescrito com a bridge ativa"
! grep -q '^python3' "${TMP}/a4-bridge/calls" || fail "restore executado com a bridge ativa"
grep -q "não parou" "${TMP}/a4-bridge/err" || fail "abort sem mensagem"
# Idem para um serviço de SWAP que não parou.
rc="$(run_restore api rc-geradores-api)"
[[ "${rc}" != 0 && "$(read_db "${TMP}/a4-api/live.db")" == live ]] || fail "banco sobrescrito com a API ativa"
DEPLOY_ROLLBACK="$(extract "${DEPLOY}" rollback)"
[[ "${DEPLOY_ROLLBACK}" == *"restore_db_snapshot ||"* ]] || fail "rollback não trata a recusa do restore"
echo "A4 banco só é restaurado com bridge/serviços parados; senão aborta sem tocar: OK"

# ------------------------- Q01 rev 58 (deploy): troca de runtime com sinal na janela exata do mv
SWAP_FUNCS="$(extract "${DEPLOY}" swap_aside)
$(extract "${DEPLOY}" restore_aside)"
run_swap() {  # run_swap <nome> <SIGNAL_ON_MV> <existia 0|1> -> código; estado em ${TMP}/sw-<nome>
  local dir="${TMP}/sw-$1"
  mkdir -p "${dir}"
  if [[ "$3" == 1 ]]; then mkdir -p "${dir}/rt"; echo v1 >"${dir}/rt/marker"; fi
  set +e
  CALLS="${dir}/calls" SIGNAL_ON_MV="$2" MV_MATCH=.before-x bash -c "
set -Eeuo pipefail
source '${TMP}/fake_systemctl.sh'
${SWAP_FUNCS}
VENV_SWAPPED=0; VENV_EXISTED=0
trap 'restore_aside VENV \"${dir}/rt\" \"${dir}/rt.before-x\" || echo RESTORE-FALHOU; exit 143' TERM
swap_aside VENV '${dir}/rt' '${dir}/rt.before-x'
mkdir -p '${dir}/rt'; echo v2 >'${dir}/rt/marker'
kill -TERM \$\$
sleep 5" >"${dir}/out" 2>&1
  local rc=$?
  set -e
  echo "${rc}"
}
for spec in before:TERM after:TERM none; do
  name="${spec/:/-}"
  rc="$(run_swap "${name}" "$([[ "${spec}" == none ]] || echo "${spec}")" 1)"
  [[ "${rc}" == 143 ]] || fail "troca de runtime (${spec}): código ${rc}"
  ! grep -q RESTORE-FALHOU "${TMP}/sw-${name}/out" || fail "troca de runtime (${spec}): restore falhou"
  [[ "$(cat "${TMP}/sw-${name}/rt/marker" 2>/dev/null)" == v1 && ! -e "${TMP}/sw-${name}/rt.before-x" ]] \
    || fail "sinal ${spec} na troca de runtime: original não restaurado"
done
rc="$(run_swap absent '' 0)"
[[ "${rc}" == 143 && ! -e "${TMP}/sw-absent/rt" ]] || fail "runtime criado pelo deploy não removido no rollback"
grep -Eq '^(VENV|READER|OUTPUT)_SWAPPED=1$' "${DEPLOY}" && fail "flag de troca setada fora de swap_aside (depois do mv)"
for name in VENV READER OUTPUT; do
  grep -q "^swap_aside ${name} " "${DEPLOY}" || fail "${name} não usa swap_aside"
  grep -q "restore_aside ${name} .* || failed+=" "${DEPLOY}" || fail "${name}: rollback não confere restore_aside"
done
line_of() { grep -n -- "$1" "${DEPLOY}" | head -n1 | cut -d: -f1; }
[[ "$(line_of '^RAPID_NETWORK_APPLIED=1')" -lt "$(line_of 'configure_rapid_network.sh" --apply')" ]] \
  || fail "RAPID_NETWORK_APPLIED marcado só depois de aplicar a rede"
[[ "$(line_of 'python3 - "${DB_FILE}" "${DB_SNAPSHOT_PARTIAL}"')" -lt "$(line_of '^  DB_SNAPSHOT="${BACKUP}/product-db-before.sqlite3"')" ]] \
  || fail "DB_SNAPSHOT vale antes de o snapshot estar completo"
[[ "$(line_of 'snapshot não seria autoritativo')" -lt "$(line_of 'DB_SNAPSHOT_PARTIAL=')" ]] \
  || fail "snapshot do deploy sem confirmar a parada dos serviços"

# ----------------------------- Q01 rev 57/58 (deploy): rollback conferido, nunca sucesso falso
DEPLOY_RB_FUNCS="$(extract "${DEPLOY}" unit_stopped)
$(extract "${DEPLOY}" restore_db_snapshot)
$(extract "${DEPLOY}" restore_aside)
$(extract "${DEPLOY}" rollback)"
run_deploy_rollback() {  # run_deploy_rollback <nome> <script antes do rollback> -> código
  local d="${TMP}/drb-$1"
  mkdir -p "${d}/units" "${d}/backup" "${d}/stage" "${d}/etc"
  git init -q "${d}/base"; git -C "${d}/base" config core.autocrlf false
  printf 'v1\n' >"${d}/base/app.txt"; git -C "${d}/base" add app.txt
  git -C "${d}/base" -c user.name=t -c user.email=t@t commit -qm v1
  tar -C "${d}/base" --exclude=./.git -czf "${d}/backup/source-before.tgz" .
  echo env-v1 >"${d}/backup/rc-geradores.env"; echo env-v2 >"${d}/etc/rc.env"
  make_db "${d}/live.db" migrado; make_db "${d}/backup/snap.db" live
  for unit in rc-geradores-api rc-geradores-worker rc-geradores-bridge; do echo active >"${d}/units/${unit}"; done
  set +e
  CALLS="${d}/calls" UNITS_DIR="${d}/units" bash -c "
source '${TMP}/fake_systemctl.sh'
${DEPLOY_RB_FUNCS}
BASE='${d}/base'; BACKUP='${d}/backup'; STAGE='${d}/stage'; ENV_FILE='${d}/etc/rc.env'
PREV_BRANCH=''; PREV_HEAD=\$(git -C '${d}/base' rev-parse HEAD)
SERVICES=(rc-geradores-api rc-geradores-worker rc-geradores-bridge); SWAP_SERVICES=(rc-geradores-api rc-geradores-worker)
OLD_OUTPUT='${d}/o.old'; OLD_VENV='${d}/v.old'; OLD_READER='${d}/r.old'
OUTPUT_SWAPPED=0; VENV_SWAPPED=0; READER_SWAPPED=0; OUTPUT_EXISTED=0; VENV_EXISTED=0; READER_EXISTED=0
RAPID_NETWORK_APPLIED=0; RAPID_NETWORK_SERVICES=(); MARKER_EXISTED=0; WEB_TLS_MODE=external_proxy
DB_FILE='${d}/live.db'; DB_SNAPSHOT='${d}/backup/snap.db'; ROLLBACK_FAILED_RC=70
$2
rollback
exit 1" >"${d}/out" 2>&1
  local rc=$?
  set -e
  echo "${rc}"
}
rc="$(run_deploy_rollback ok '')"
[[ "${rc}" == 1 ]] || fail "rollback do deploy completo: código ${rc}: $(cat "${TMP}/drb-ok/out")"
grep -q "Rollback concluído" "${TMP}/drb-ok/out" || fail "rollback do deploy completo sem confirmação"
[[ "$(read_db "${TMP}/drb-ok/live.db")" == live && "$(cat "${TMP}/drb-ok/etc/rc.env")" == env-v1 ]] \
  || fail "rollback do deploy não restaurou banco/env"
rc="$(run_deploy_rollback chown 'export FAIL_CHOWN=1')"
[[ "${rc}" == 70 ]] || fail "deploy: chown do banco falhando deveria sair 70 (rc=${rc})"
grep -q "chown/chmod" "${TMP}/drb-chown/out" && grep -q "falhou: banco" "${TMP}/drb-chown/out" \
  || fail "deploy: falha de chown/chmod do banco não reportada: $(cat "${TMP}/drb-chown/out")"
! grep -q "Rollback concluído" "${TMP}/drb-chown/out" || fail "deploy: chown falhou e anunciou sucesso"
rc="$(run_deploy_rollback tar 'echo corrompido >"$BACKUP/source-before.tgz"')"
[[ "${rc}" == 70 ]] && grep -q "falhou: código (source-before.tgz)" "${TMP}/drb-tar/out" \
  || fail "deploy: passo do rollback falhando não reportado (rc=${rc})"
! grep -q "Rollback concluído" "${TMP}/drb-tar/out" || fail "deploy: rollback com falha anunciou sucesso"
rc="$(run_deploy_rollback restart 'export FAIL_RESTART=rc-geradores-api')"
[[ "${rc}" == 70 ]] && grep -q "falhou: religar serviços RC" "${TMP}/drb-restart/out" \
  || fail "deploy: religar falhando não reportado (rc=${rc})"
! grep -Eq '\|\| true' <<<"$(extract "${DEPLOY}" rollback)" || fail "rollback do deploy ainda ignora falhas (|| true)"
echo "Deploy: intenção da troca antes do mv, snapshot só completo, rollback conferido (70): OK"

# --------------------------------------------- A6: install.sh numa VM já instalada
A6_NAMES=(existing_installation unit_stopped stop_units_verified restart_previously_active
  reapply_prepare reapply_rollback reapply_on_exit reapply_finish guard_existing_installation)
: >"${TMP}/a6_funcs.sh"
for name in "${A6_NAMES[@]}"; do extract "${INSTALL}" "${name}" >>"${TMP}/a6_funcs.sh"; done
# Configuração real do install.sh (listas de serviços/caminhos), para conferir a cobertura.
grep -q '^  "\$ENV_FILE"$' "${INSTALL}" || fail "env fora do backup da reaplicação"
grep -q '^  /opt/scada/BaseDAT$' "${INSTALL}" || fail "BaseDAT fora do backup da reaplicação"
grep -q '^REAPPLY_RUNTIME_DIRS=(backend/.venv .rapid-reader .output)$' "${INSTALL}" || fail "runtime fora do backup"
grep -q '^RC_SERVICES=(rc-geradores-provision rc-geradores-worker rc-geradores-bridge rc-geradores-api rc-geradores-frontend)$' \
  "${INSTALL}" || fail "serviços RC incompletos na reaplicação"

new_vm() {  # new_vm <nome>: VM simulada instalada, com serviços ativos
  local vm="${TMP}/vm-$1"
  mkdir -p "${vm}/units" "${vm}/etc/systemd" "${vm}/scada/BaseDAT" "${vm}/state"
  git init -q "${vm}/base"; git -C "${vm}/base" config core.autocrlf false
  printf 'v1\n' >"${vm}/base/app.txt"
  git -C "${vm}/base" add app.txt
  git -C "${vm}/base" -c user.name=t -c user.email=t@t commit -qm v1
  mkdir -p "${vm}/base/backend/.venv" "${vm}/base/.rapid-reader" "${vm}/base/.output"
  echo venv-v1 >"${vm}/base/backend/.venv/marker"
  echo reader-v1 >"${vm}/base/.rapid-reader/marker"
  echo output-v1 >"${vm}/base/.output/marker"
  echo 'RC_ENABLE_IG200_CONTROL=0' >"${vm}/etc/rc-geradores.env"
  echo commit-v1 >"${vm}/state/deployed-commit"
  echo 'unit-v1' >"${vm}/etc/systemd/rc-geradores-api.service"
  echo 'dat-v1' >"${vm}/scada/BaseDAT/device.dat"
  make_db "${vm}/state/rc.db" live
  for unit in rc-geradores-provision rc-geradores-worker rc-geradores-bridge rc-geradores-api \
    rc-geradores-frontend scadaserver6 scadacomm6; do echo active >"${vm}/units/${unit}"; done
  echo "${vm}"
}

run_reapply() {  # run_reapply <vm> <REAPPLY> <stuck> <script depois da guarda> -> código
  # Ganchos opcionais por ambiente: SIGNAL_ON_STOP, SIGNAL_ON_SNAPSHOT, FAIL_RESTART.
  local vm="$1"
  set +e
  CALLS="${vm}/calls" UNITS_DIR="${vm}/units" STUCK="$3" bash -c "
set -euo pipefail
source '${TMP}/fake_systemctl.sh'
BASE='${vm}/base'
ENV_FILE='${vm}/etc/rc-geradores.env'
INSTALLED_MARKER='${vm}/state/deployed-commit'
REAPPLY_BACKUP_ROOT='${vm}/backups'
REAPPLY_DB_FILE='${vm}/state/rc.db'
REAPPLY=$2
RC_SERVICES=(rc-geradores-provision rc-geradores-worker rc-geradores-bridge rc-geradores-api rc-geradores-frontend)
RAPID_SERVICES=(scadaagent6 scadaserver6 scadacomm6 scadaweb6)
REAPPLY_MANAGED_PATHS=(\"\$ENV_FILE\" \"\$INSTALLED_MARKER\" '${vm}/etc/systemd/rc-geradores-api.service'
  '${vm}/etc/systemd/rc-geradores-api.service.d' '${vm}/scada/BaseDAT')
REAPPLY_RUNTIME_DIRS=(backend/.venv .rapid-reader .output)
REAPPLY_STATE=''
REAPPLY_BACKUP=''
REAPPLY_ROLLBACK_FAILED_RC=70
source '${TMP}/a6_funcs.sh'
guard_existing_installation || exit \$?
$4" >"${vm}/out" 2>&1
  local rc=$?
  set -e
  echo "${rc}"
}

assert_vm_original() {  # tudo como antes da reaplicação
  local vm="$1" what="$2"
  [[ "$(cat "${vm}/base/backend/.venv/marker")" == venv-v1 ]] || fail "${what}: venv não restaurado"
  [[ "$(cat "${vm}/base/.rapid-reader/marker")" == reader-v1 ]] || fail "${what}: leitor não restaurado"
  [[ "$(cat "${vm}/base/.output/marker")" == output-v1 ]] || fail "${what}: frontend não restaurado"
  [[ "$(cat "${vm}/base/app.txt")" == v1 ]] || fail "${what}: código não restaurado"
  [[ "$(cat "${vm}/etc/rc-geradores.env")" == RC_ENABLE_IG200_CONTROL=0 ]] || fail "${what}: env não restaurado"
  [[ "$(cat "${vm}/etc/systemd/rc-geradores-api.service")" == unit-v1 ]] || fail "${what}: unit não restaurada"
  [[ ! -e "${vm}/etc/systemd/rc-geradores-api.service.d" ]] || fail "${what}: drop-in novo não removido"
  [[ "$(cat "${vm}/scada/BaseDAT/device.dat")" == dat-v1 ]] || fail "${what}: BaseDAT não restaurado"
  [[ ! -e "${vm}/scada/BaseDAT/new.dat" ]] || fail "${what}: arquivo novo do BaseDAT não removido"
  [[ "$(cat "${vm}/units/rc-geradores-bridge")" == active ]] || fail "${what}: serviços não religados"
  [[ "$(cat "${vm}/units/scadaserver6")" == active ]] || fail "${what}: Rapid não religado"
  ! ls -d "${vm}"/base/*.before-reapply "${vm}"/base/backend/*.before-reapply >/dev/null 2>&1 \
    || fail "${what}: sobras .before-reapply"
}

# O que a instalação faria depois da guarda (muda tudo o que o rollback precisa desfazer).
MUTATE='mkdir -p "$BASE/backend/.venv" "$BASE/.rapid-reader" "$BASE/.output"
echo venv-v2 >"$BASE/backend/.venv/marker"; echo reader-v2 >"$BASE/.rapid-reader/marker"
echo output-v2 >"$BASE/.output/marker"; echo v2 >"$BASE/app.txt"
echo RC_ENABLE_IG200_CONTROL=1 >"$ENV_FILE"
echo unit-v2 >"${REAPPLY_MANAGED_PATHS[2]}"; mkdir -p "${REAPPLY_MANAGED_PATHS[3]}"
echo dat-v2 >"${REAPPLY_MANAGED_PATHS[4]}/device.dat"; echo novo >"${REAPPLY_MANAGED_PATHS[4]}/new.dat"
python3 -c "import sqlite3,sys; c=sqlite3.connect(sys.argv[1]); c.execute(\"update t set v=?\", (\"migrado\",)); c.commit()" "$REAPPLY_DB_FILE"'

# 1) VM limpa: nenhum efeito.
vm="${TMP}/vm-clean"; mkdir -p "${vm}/units" "${vm}/state" "${vm}/etc"
rc="$(run_reapply "${vm}" 0 '' 'echo seguiu')"
[[ "${rc}" == 0 && ! -d "${vm}/backups" ]] || fail "VM limpa: rc=${rc}"

# 2) VM instalada sem --reapply: recusa (4) sem efeitos.
vm="$(new_vm refuse)"
rc="$(run_reapply "${vm}" 0 '' 'echo seguiu')"
[[ "${rc}" == 4 && ! -d "${vm}/backups" ]] || fail "sem --reapply deveria recusar (rc=${rc})"
grep -q deploy_release.sh "${vm}/out" || fail "recusa sem indicar o deploy transacional"
[[ "$(cat "${vm}/units/rc-geradores-api")" == active ]] || fail "recusa parou serviços"

# 3) Q01 rev 56 (2): marcador sem checkout .git + --reapply -> recusa (6), nada apagado/clonado.
vm="$(new_vm nogit)"
mv "${vm}/base/.git" "${vm}/git-elsewhere"
rc="$(run_reapply "${vm}" 1 '' 'echo seguiu')"
[[ "${rc}" == 6 ]] || fail "marcador sem .git deveria recusar (rc=${rc})"
[[ -f "${vm}/base/app.txt" && ! -d "${vm}/backups" ]] || fail "marcador sem .git: algo foi alterado"
grep -q "intervenção manual" "${vm}/out" || fail "recusa sem pedir intervenção"
awk '/\[3\/15\]/,/^fi$/' "${INSTALL}" | awk '/REAPPLY" -eq 1 \|\| -f "\$INSTALLED_MARKER"/{g=1} /rm -rf/{if(!g) bad=1} END{exit bad}' \
  || fail "passo 3 pode apagar/clonar antes de recusar a reaplicação"
STEP3="$(awk '/\[3\/15\]/,/^fi$/' "${INSTALL}")"
[[ -n "${STEP3}" ]] || fail "passo 3 do install.sh não encontrado"
! grep -Eq 'git .*(pull|fetch|checkout)' <<<"${STEP3}" \
  || fail "install.sh ainda atualiza código num checkout existente"

# 4) Serviço que não para: aborta (7) sem tocar em nada e religa o que estava ativo.
vm="$(new_vm stuck)"
rc="$(run_reapply "${vm}" 1 rc-geradores-bridge 'echo seguiu')"
[[ "${rc}" == 7 ]] || fail "serviço preso deveria abortar a reaplicação (rc=${rc})"
! grep -q seguiu "${vm}/out" || fail "instalação seguiu com serviço ativo"
[[ "$(read_db "${vm}/state/rc.db")" == live && "$(cat "${vm}/base/backend/.venv/marker")" == venv-v1 ]] \
  || fail "abort alterou banco/runtime"
[[ "$(cat "${vm}/units/rc-geradores-api")" == active ]] || fail "abort não religou os serviços"

# 5) Q01 rev 56 (3): falha no meio -> serviços parados ANTES do backup e rollback integral.
vm="$(new_vm fail)"
rc="$(run_reapply "${vm}" 1 '' "${MUTATE}
false")"
[[ "${rc}" != 0 ]] || fail "falha no meio deveria sair com erro"
grep -q "ROLLBACK INTEGRAL" "${vm}/out" || fail "rollback não executado: $(cat "${vm}/out")"
first_snapshot="$(grep -n '^python3 - .*rc.db' "${vm}/calls" | head -n1 | cut -d: -f1)"
stop_line="$(grep -n '^systemctl stop rc-geradores-provision' "${vm}/calls" | head -n1 | cut -d: -f1)"
[[ -n "${first_snapshot}" && -n "${stop_line}" && "${stop_line}" -lt "${first_snapshot}" ]] \
  || fail "backup do banco feito antes de parar os serviços"
[[ "$(read_db "${vm}/state/rc.db")" == live ]] || fail "banco migrado não foi restaurado"
assert_vm_original "${vm}" "falha"
backup="$(find "${vm}/backups" -mindepth 1 -maxdepth 1 -name 'reapply-*' | head -n1)"
for f in product-db-before.sqlite3 source-before.tgz managed-before.tgz git-head active-services.txt; do
  [[ -s "${backup}/${f}" ]] || fail "backup completo sem ${f}"
done

# 6) Sinal (queda da sessão) no meio: rollback integral e código 129.
vm="$(new_vm hup)"
rc="$(run_reapply "${vm}" 1 '' "${MUTATE}
kill -HUP \$\$
sleep 5")"
[[ "${rc}" == 129 ]] || fail "SIGHUP na reaplicação: código ${rc}"
[[ "$(read_db "${vm}/state/rc.db")" == live ]] || fail "SIGHUP: banco não restaurado"
assert_vm_original "${vm}" "SIGHUP"

# 7) Rollback com serviço que não para: NÃO sobrescreve o banco (preserva snapshot e avisa).
vm="$(new_vm rbstuck)"
rc="$(run_reapply "${vm}" 1 '' "${MUTATE}
echo active >\"\${UNITS_DIR}/rc-geradores-api\"; STUCK=rc-geradores-api
false")"
[[ "${rc}" == 70 ]] || fail "rollback incompleto deveria sair com 70 (rc=${rc})"
[[ "$(read_db "${vm}/state/rc.db")" == migrado ]] || fail "banco sobrescrito com a API ativa no rollback"
grep -q "banco NÃO restaurado" "${vm}/out" || fail "rollback sem aviso do banco não restaurado"
grep -q "ROLLBACK INCOMPLETO" "${vm}/out" || fail "rollback incompleto sem aviso"
! grep -q "Rollback da reaplicação concluído" "${vm}/out" || fail "rollback incompleto anunciou sucesso"

# 9) Q01 rev 57 (1): sinal EXATAMENTE na janela (serviços parados, runtime intacto).
for case in "stop:HUP:129" "snapshot:TERM:143" "stop:INT:130"; do
  hook="${case%%:*}"; rest="${case#*:}"; sig="${rest%%:*}"; expected="${rest##*:}"
  vm="$(new_vm "win-${hook}-${sig}")"
  if [[ "${hook}" == stop ]]; then
    rc="$(SIGNAL_ON_STOP="${sig}" run_reapply "${vm}" 1 '' 'echo seguiu')"
  else
    rc="$(SIGNAL_ON_SNAPSHOT="${sig}" run_reapply "${vm}" 1 '' 'echo seguiu')"
  fi
  [[ "${rc}" == "${expected}" ]] || fail "SIG${sig} na janela (${hook}): código ${rc}, esperado ${expected}: $(cat "${vm}/out")"
  ! grep -q seguiu "${vm}/out" || fail "SIG${sig} na janela: instalação continuou"
  for unit in rc-geradores-provision rc-geradores-worker rc-geradores-bridge rc-geradores-api rc-geradores-frontend; do
    [[ "$(cat "${vm}/units/${unit}")" == active ]] || fail "SIG${sig} na janela (${hook}): ${unit} ficou parado"
  done
  [[ "$(read_db "${vm}/state/rc.db")" == live && "$(cat "${vm}/base/backend/.venv/marker")" == venv-v1 ]] \
    || fail "SIG${sig} na janela alterou banco/runtime"
  ! grep -Eq "concluído|validada" "${vm}/out" || fail "SIG${sig} na janela anunciou sucesso"
  grep -q "religando serviços" "${vm}/out" || fail "SIG${sig} na janela (${hook}): saída do tratamento perdida"
done

# 10) Q01 rev 57 (2): passo do rollback falhando -> código 70, falha listada, nada de "concluído".
vm="$(new_vm rbtar)"
rc="$(run_reapply "${vm}" 1 '' "${MUTATE}
echo corrompido >\"\$REAPPLY_BACKUP/source-before.tgz\"
false")"
[[ "${rc}" == 70 ]] || fail "rollback com passo falhando deveria sair 70 (rc=${rc})"
grep -q "ROLLBACK INCOMPLETO" "${vm}/out" || fail "falha do rollback não reportada"
grep -q "falhou: código (source-before.tgz)" "${vm}/out" || fail "passo que falhou não identificado"
! grep -q "Rollback da reaplicação concluído" "${vm}/out" || fail "rollback com falha anunciou sucesso"
[[ "$(read_db "${vm}/state/rc.db")" == live ]] || fail "demais passos do rollback não executados"

vm="$(new_vm rbrestart)"
rc="$(FAIL_RESTART=rc-geradores-api run_reapply "${vm}" 1 '' "${MUTATE}
false")"
[[ "${rc}" == 70 ]] || fail "religar falhando deveria sair 70 (rc=${rc})"
grep -q "falhou: religar serviços" "${vm}/out" || fail "falha ao religar não reportada"
! grep -q "Rollback da reaplicação concluído" "${vm}/out" || fail "religar falhou e anunciou sucesso"

# Na janela, religar falhando também é reportado (70), sem sucesso falso.
vm="$(new_vm winrestart)"
rc="$(FAIL_RESTART=rc-geradores-api SIGNAL_ON_STOP=HUP run_reapply "${vm}" 1 '' 'echo seguiu')"
[[ "${rc}" == 70 ]] || fail "janela com religar falhando deveria sair 70 (rc=${rc})"
grep -q "não religaram" "${vm}/out" || fail "janela: falha ao religar não reportada: $(cat "${vm}/out")"

# 11) Q01 rev 58 (1): sinal na janela exata do mv do runtime (antes/depois do mv, 1º e 2º dir).
for case in "before:TERM:143:.venv.before-reapply" "after:TERM:143:.venv.before-reapply" \
  "after:HUP:129:.venv.before-reapply" "after:INT:130:.rapid-reader.before-reapply"; do
  IFS=: read -r when sig expected match <<<"${case}"
  vm="$(new_vm "mv-${when}-${sig}-${match%%.before*}")"
  rc="$(SIGNAL_ON_MV="${when}:${sig}" MV_MATCH="${match}" run_reapply "${vm}" 1 '' 'echo seguiu')"
  [[ "${rc}" == "${expected}" ]] || fail "SIG${sig} ${when} do mv (${match}): código ${rc}: $(cat "${vm}/out")"
  ! grep -q seguiu "${vm}/out" || fail "SIG${sig} ${when} do mv: instalação continuou"
  grep -q "Rollback da reaplicação concluído" "${vm}/out" || fail "SIG${sig} ${when} do mv: rollback incompleto: $(cat "${vm}/out")"
  [[ "$(read_db "${vm}/state/rc.db")" == live ]] || fail "SIG${sig} ${when} do mv: banco alterado"
  assert_vm_original "${vm}" "SIG${sig} ${when} do mv (${match})"
done

# 12) Q01 rev 58 (2): chown/chmod do banco restaurado falhando -> falha listada, código 70.
vm="$(new_vm rbchown)"
rc="$(FAIL_CHOWN=1 run_reapply "${vm}" 1 '' "${MUTATE}
false")"
[[ "${rc}" == 70 ]] || fail "chown do banco falhando deveria sair 70 (rc=${rc})"
grep -q "falhou: permissões do banco restaurado (chown/chmod)" "${vm}/out" || fail "falha de chown/chmod não reportada"
! grep -q "Rollback da reaplicação concluído" "${vm}/out" || fail "chown falhou e anunciou sucesso"

# 13) Sobra .before-reapply de execução anterior: recusa (6) sem tocar em nada.
vm="$(new_vm leftover)"
mkdir -p "${vm}/base/.output.before-reapply"
rc="$(run_reapply "${vm}" 1 '' 'echo seguiu')"
[[ "${rc}" == 6 && ! -d "${vm}/backups" ]] || fail "sobra .before-reapply deveria recusar (rc=${rc})"
[[ "$(cat "${vm}/units/rc-geradores-api")" == active ]] || fail "recusa por sobra parou serviços"

# 14) Backup de configuração ilegível: o rollback não apaga a configuração atual (70).
vm="$(new_vm rbmanaged)"
rc="$(run_reapply "${vm}" 1 '' "${MUTATE}
echo corrompido >\"\$REAPPLY_BACKUP/managed-before.tgz\"
false")"
[[ "${rc}" == 70 ]] || fail "managed ilegível deveria sair 70 (rc=${rc})"
grep -q "managed-before.tgz ilegível; nada removido" "${vm}/out" || fail "managed ilegível não reportado"
[[ -f "${vm}/etc/rc-geradores.env" && -f "${vm}/scada/BaseDAT/device.dat" ]] \
  || fail "rollback apagou configuração sem backup legível"

# 8) Sucesso: mudanças ficam, sobras removidas, sem rollback.
vm="$(new_vm ok)"
rc="$(run_reapply "${vm}" 1 '' "${MUTATE}
reapply_finish")"
[[ "${rc}" == 0 ]] || fail "reaplicação válida falhou: $(cat "${vm}/out")"
! grep -q "ROLLBACK" "${vm}/out" || fail "rollback em reaplicação válida"
[[ "$(read_db "${vm}/state/rc.db")" == migrado && "$(cat "${vm}/base/.output/marker")" == output-v2 ]] \
  || fail "reaplicação válida perdeu as mudanças"
! ls -d "${vm}"/base/*.before-reapply "${vm}"/base/backend/*.before-reapply >/dev/null 2>&1 \
  || fail "sobras .before-reapply após sucesso"
grep -q 'if \[\[ "\$REAPPLY_STATE" == "active" \]\]; then reapply_finish; fi' "${INSTALL}" \
  || fail "install.sh não finaliza a reaplicação"
echo "A6 --reapply: recusa estado inconsistente, janelas (parada e mv) cobertas, backup completo, rollback integral conferido: OK"

echo "FAB-0106 deploy/instalação seguros: OK"
