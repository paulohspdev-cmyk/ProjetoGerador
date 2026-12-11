#!/usr/bin/env bash
# FAB-0106 A4/A5/A6 (auditoria FAB-0105; Q01 rev 56-59; decisão M01): segurança do deploy e do
# instalador.
#  A4  o rollback restaura o banco só com a bridge e os serviços que gravam CONFIRMADAMENTE parados;
#  A5  INT/TERM/HUP durante a troca de runtime executam o rollback (antes só ERR);
#  deploy/rollback: se qualquer serviço não parar, ABORTA sem alterar runtime/código/banco, religa
#      o que parou e sai != 0; troca de runtime com intenção registrada antes do mv; rollback
#      conferido passo a passo (incompleto = 70, nunca "concluído");
#  A6  install.sh numa VM já instalada RECUSA sempre (sem --reapply), antes de qualquer alteração.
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
      done ;;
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
# "command": com PYTHON_BIN=python3 (padrão no CI Linux) a função chamaria a si mesma até estourar
# a pilha (SIGSEGV, código 139).
python3() { echo "python3 $*" >>"${CALLS}"; command "${PYTHON_BIN}" "$@"; }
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
[[ "$(line_of '^quiesce_swap_services ')" -lt "$(line_of 'DB_SNAPSHOT_PARTIAL=')" ]] \
  || fail "snapshot do deploy sem confirmar a parada dos serviços"

# ------------- Q01 rev 59 / M01: deploy com serviço que não para aborta sem trocar nada (!= 0)
QUIESCE_FUNCS="$(extract "${DEPLOY}" unit_stopped)
$(extract "${DEPLOY}" record_active_services)
$(extract "${DEPLOY}" abort_services_not_stopped)
$(extract "${DEPLOY}" quiesce_swap_services)
$(extract "${DEPLOY}" arm_rollback_traps)"
d="${TMP}/quiesce"; mkdir -p "${d}/units"
for unit in rc-geradores-api rc-geradores-worker rc-geradores-bridge; do echo active >"${d}/units/${unit}"; done
echo inactive >"${d}/units/rc-geradores-provision"  # parado antes do deploy: não pode ser religado
set +e
CALLS="${d}/calls" UNITS_DIR="${d}/units" STUCK=rc-geradores-api bash -c "
set -Eeuo pipefail
source '${TMP}/fake_systemctl.sh'
${QUIESCE_FUNCS}
rollback() { echo ROLLBACK-CHAMADO; }
SERVICES=(rc-geradores-provision rc-geradores-api rc-geradores-worker rc-geradores-bridge)
SWAP_SERVICES=(rc-geradores-provision rc-geradores-api rc-geradores-worker)
record_active_services
arm_rollback_traps
quiesce_swap_services
echo TROCOU-RUNTIME" >"${d}/out" 2>&1
rc=$?
set -e
[[ "${rc}" != 0 ]] || fail "deploy com serviço preso deveria sair != 0"
! grep -Eq "TROCOU-RUNTIME|ROLLBACK-CHAMADO" "${d}/out" || fail "deploy com serviço preso seguiu/alterou: $(cat "${d}/out")"
grep -q "não pararam: rc-geradores-api" "${d}/out" || fail "abort sem identificar o serviço"
[[ "$(cat "${d}/units/rc-geradores-worker")" == active ]] || fail "abort não religou o serviço que parou"
[[ "$(cat "${d}/units/rc-geradores-provision")" == inactive ]] && ! grep -q "start rc-geradores-provision" "${d}/calls" \
  || fail "abort religou serviço que estava parado antes do deploy"
! grep -q '^python3' "${d}/calls" || fail "abort tocou no banco"

# ----------------------------- Q01 rev 57/58 (deploy): rollback conferido, nunca sucesso falso
DEPLOY_RB_FUNCS="$(extract "${DEPLOY}" unit_stopped)
$(extract "${DEPLOY}" record_active_services)
$(extract "${DEPLOY}" abort_services_not_stopped)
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
  printf 'v2\n' >"${d}/base/app.txt"  # código da release nova (o rollback restauraria v1)
  mkdir -p "${d}/v.old" "${d}/base/backend/.venv"; echo venv-v1 >"${d}/v.old/marker"; echo venv-v2 >"${d}/base/backend/.venv/marker"
  for unit in rc-geradores-api rc-geradores-worker rc-geradores-bridge; do echo active >"${d}/units/${unit}"; done
  echo inactive >"${d}/units/rc-geradores-provision"
  set +e
  CALLS="${d}/calls" UNITS_DIR="${d}/units" bash -c "
source '${TMP}/fake_systemctl.sh'
${DEPLOY_RB_FUNCS}
BASE='${d}/base'; BACKUP='${d}/backup'; STAGE='${d}/stage'; ENV_FILE='${d}/etc/rc.env'
PREV_BRANCH=''; PREV_HEAD=\$(git -C '${d}/base' rev-parse HEAD)
SERVICES=(rc-geradores-provision rc-geradores-api rc-geradores-worker rc-geradores-bridge); SWAP_SERVICES=(rc-geradores-api rc-geradores-worker)
record_active_services
OLD_OUTPUT='${d}/o.old'; OLD_VENV='${d}/v.old'; OLD_READER='${d}/r.old'
OUTPUT_SWAPPED=0; VENV_SWAPPED=1; READER_SWAPPED=0; OUTPUT_EXISTED=0; VENV_EXISTED=1; READER_EXISTED=0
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
[[ "$(cat "${TMP}/drb-ok/base/app.txt")" == v1 && "$(cat "${TMP}/drb-ok/base/backend/.venv/marker")" == venv-v1 ]] \
  || fail "rollback do deploy não restaurou código/venv"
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
# Q01 rev 59 / M01: rollback com serviço (ou a bridge, havendo banco a restaurar) que não para ->
# ABORTA sem alterar runtime, código nem banco, religa o que parou e sai 70.
for stuck in rc-geradores-api rc-geradores-bridge; do
  rc="$(run_deploy_rollback "stuck-${stuck}" "export STUCK=${stuck}")"
  d="${TMP}/drb-stuck-${stuck}"
  [[ "${rc}" == 70 ]] || fail "rollback com ${stuck} preso deveria sair 70 (rc=${rc}): $(cat "${d}/out")"
  grep -q "ROLLBACK ABORTADO" "${d}/out" && grep -q "não pararam: ${stuck}" "${d}/out" \
    || fail "rollback com ${stuck} preso sem aviso: $(cat "${d}/out")"
  [[ "$(read_db "${d}/live.db")" == migrado ]] || fail "rollback com ${stuck} preso alterou o banco"
  [[ "$(cat "${d}/base/app.txt")" == v2 ]] || fail "rollback com ${stuck} preso alterou o código"
  [[ "$(cat "${d}/base/backend/.venv/marker")" == venv-v2 && -d "${d}/v.old" ]] \
    || fail "rollback com ${stuck} preso alterou o runtime"
  [[ "$(cat "${d}/etc/rc.env")" == env-v2 ]] || fail "rollback com ${stuck} preso alterou o env"
  ! grep -q "Rollback concluído" "${d}/out" || fail "rollback abortado anunciou sucesso"
  [[ "$(cat "${d}/units/rc-geradores-worker")" == active ]] || fail "rollback abortado não religou o que parou"
  ! grep -q "start rc-geradores-provision" "${d}/calls" || fail "rollback abortado religou serviço parado antes do deploy"
done
echo "Deploy: serviço que não para aborta sem alterar nada (deploy e rollback); intenção antes do mv; snapshot só completo; rollback conferido (70): OK"

# ------------------------- A6 (decisão M01): install.sh numa VM já instalada recusa SEMPRE
A6_FUNCS="$(extract "${INSTALL}" existing_installation)
$(extract "${INSTALL}" refuse_existing_installation)"
run_install_guard() {  # run_install_guard <nome> <marcador 0|1> <git 0|1> [destino] -> código
  # destino: content (padrão: dir com arquivo do usuário) | empty | absent | file
  local vm="${TMP}/inst-$1" mode="${4:-content}"
  mkdir -p "${vm}/state"
  case "${mode}" in
    content) mkdir -p "${vm}/base"; echo v1 >"${vm}/base/app.txt" ;;
    empty) mkdir -p "${vm}/base" ;;
    file) echo v1 >"${vm}/base" ;;
    absent) : ;;
  esac
  [[ "$2" == 1 ]] && echo commit-v1 >"${vm}/state/deployed-commit"
  [[ "$3" == 1 ]] && mkdir -p "${vm}/base/.git"
  set +e
  bash -c "
set -euo pipefail
BASE='${vm}/base'; INSTALLED_MARKER='${vm}/state/deployed-commit'
${A6_FUNCS}
refuse_existing_installation || exit \$?
echo SEGUIU" >"${vm}/out" 2>&1
  local rc=$?
  set -e
  echo "${rc}"
}
for mode in absent empty; do
  rc="$(run_install_guard "clean-${mode}" 0 0 "${mode}")"
  [[ "${rc}" == 0 ]] && grep -q SEGUIU "${TMP}/inst-clean-${mode}/out" \
    || fail "VM limpa (destino ${mode}): instalação não seguiu (rc=${rc})"
done
# Q01 rev 60: destino ocupado sem marcador nem .git também recusa (nunca instala por cima/apaga).
rc="$(run_install_guard userfile 0 0 file)"
[[ "${rc}" == 4 && "$(cat "${TMP}/inst-userfile/base")" == v1 ]] || fail "arquivo no lugar do destino deveria recusar (rc=${rc})"
for c in "marker 1 0" "git 0 1" "both 1 1" "userdir 0 0"; do
  read -r name marker gitdir <<<"${c}"
  rc="$(run_install_guard "${name}" "${marker}" "${gitdir}")"
  out="${TMP}/inst-${name}/out"
  [[ "${rc}" == 4 ]] || fail "VM instalada (${name}) deveria recusar com 4 (rc=${rc})"
  ! grep -q SEGUIU "${out}" || fail "VM instalada (${name}): instalação seguiu"
  grep -q "deploy_release.sh" "${out}" && grep -q "docs/technical/BRIDGE_RUNBOOK.md" "${out}" \
    || fail "recusa (${name}) não aponta deploy_release.sh e o runbook"
  [[ "$(cat "${TMP}/inst-${name}/base/app.txt")" == v1 ]] || fail "recusa (${name}) alterou a instalação"
done
! grep -qi reapply "${INSTALL}" || fail "install.sh ainda tem --reapply"
! grep -Eq 'rm -rf "?\$\{?BASE' "${INSTALL}" || fail "install.sh ainda apaga o diretório de destino"
[[ -f "${ROOT}/docs/technical/BRIDGE_RUNBOOK.md" ]] || fail "runbook citado na recusa não existe"
first_line() { grep -n -- "$1" "${INSTALL}" | head -n1 | cut -d: -f1; }
guard_line="$(first_line '^refuse_existing_installation || exit')"
[[ -n "${guard_line}" ]] || fail "install.sh não chama a recusa"
for mutating in 'apt-get' 'systemctl ' 'useradd' 'rm -rf' 'git clone' 'set_env ' 'mkdir '; do
  l="$(first_line "^[^#]*${mutating}")"
  [[ -z "${l}" || "${guard_line}" -lt "${l}" ]] || fail "install.sh executa '${mutating}' (linha ${l}) antes da recusa"
done
STEP3="$(awk '/\[3\/15\]/,/^fi$/' "${INSTALL}")"
[[ -n "${STEP3}" ]] || fail "passo 3 do install.sh não encontrado"
! grep -Eq 'git .*(pull|fetch|checkout)' <<<"${STEP3}" || fail "install.sh ainda atualiza código num checkout existente"
! grep -q 'rm -rf' <<<"${STEP3}" || fail "passo 3 ainda apaga algo antes de clonar"
echo "A6 install.sh recusa (4) VM instalada ou destino ocupado, antes de qualquer alteração; nunca apaga o destino: OK"

echo "FAB-0106 deploy/instalação seguros: OK"

# FAB-0109 M14: downloads do install.sh com SHA-256.
bash "${ROOT}/ops/test_install_download_hashes.sh"
