#!/usr/bin/env bash
# FAB-0106 A4/A5/A6 (auditoria FAB-0105): segurança do deploy e da reinstalação.
#  A4  rollback restaura o banco só depois de parar a bridge (ela grava no SQLite e pode ter
#      sido preservada fora de SWAP_SERVICES);
#  A5  INT/TERM/HUP durante a troca de runtime executam o rollback (antes só ERR);
#  A6  install.sh numa VM já instalada exige --reapply, faz backup do banco/env antes e não
#      puxa código novo.
# As funções são extraídas dos scripts reais (como test_release_ref_resolution.sh); nada de
# systemctl/git de produção é executado.
set -Eeuo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
DEPLOY="${ROOT}/ops/deploy_release_v2.sh"
INSTALL="${ROOT}/ops/install.sh"
TMP="$(mktemp -d)"
trap 'rm -rf "${TMP}"' EXIT
PYTHON_BIN="${RC_TEST_PYTHON:-python3}"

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
# Depois de validada a release, sinais não fazem mais rollback.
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
# O rollback em curso ignora um segundo sinal (não é interrompido no meio).
extract "${DEPLOY}" rollback | sed -n '2,4p' | grep -q "trap '' INT TERM HUP" \
  || fail "rollback não ignora INT/TERM/HUP enquanto restaura"
echo "A5 INT/TERM/HUP executam o rollback; após validar, não: OK"

# ------------------------------------------------- A4: bridge parada antes de restaurar o banco
DB_FILE="${TMP}/rc-geradores.db"
DB_SNAPSHOT="${TMP}/product-db-before.sqlite3"
"${PYTHON_BIN}" - "${DB_FILE}" "${DB_SNAPSHOT}" <<'PY'
import sqlite3, sys
for path, value in ((sys.argv[1], "live"), (sys.argv[2], "snapshot")):
    c = sqlite3.connect(path)
    c.execute("create table t(v text)")
    c.execute("insert into t values (?)", (value,))
    c.commit()
    c.close()
PY
CALLS="${TMP}/systemctl-calls"
read_db() {
  "${PYTHON_BIN}" -c 'import sqlite3,sys; print(sqlite3.connect(sys.argv[1]).execute("select v from t").fetchone()[0])' "$1"
}
systemctl() {
  # Registra a chamada e o conteúdo do banco NAQUELE instante (antes/depois da troca).
  echo "systemctl $* db=$(read_db "${DB_FILE}")" >>"${CALLS}"
}
python3() { "${PYTHON_BIN}" "$@"; }
chown() { :; }
eval "$(extract "${DEPLOY}" restore_db_snapshot)"
restore_db_snapshot
grep -qx "systemctl stop rc-geradores-bridge db=live" "${CALLS}" \
  || fail "bridge não foi parada antes da troca do banco: $(cat "${CALLS}" 2>/dev/null)"
[[ "$(read_db "${DB_FILE}")" == "snapshot" ]] || fail "banco não foi restaurado do snapshot"
grep -q 'restore_db_snapshot' <(extract "${DEPLOY}" rollback) || fail "rollback não usa restore_db_snapshot"
unset -f systemctl python3 chown
echo "A4 rollback para a bridge antes de restaurar o banco: OK"

# --------------------------------------------- A6: install.sh numa VM já instalada exige --reapply
GUARD_FUNCS="$(extract "${INSTALL}" existing_installation)
$(extract "${INSTALL}" backup_before_reapply)
$(extract "${INSTALL}" guard_existing_installation)"
python3() { "${PYTHON_BIN}" "$@"; }
eval "${GUARD_FUNCS}"
STATE="${TMP}/state"
mkdir -p "${STATE}"
BASE="${TMP}/opt-rc"
ENV_FILE="${TMP}/rc-geradores.env"
INSTALLED_MARKER="${STATE}/deployed-commit"
REAPPLY_BACKUP_ROOT="${STATE}/backups"
REAPPLY_DB_FILE="${DB_FILE}"

# VM limpa: segue sem backup.
REAPPLY=0
guard_existing_installation >/dev/null 2>&1 || fail "VM limpa recusada"
[[ ! -d "${REAPPLY_BACKUP_ROOT}" ]] || fail "VM limpa não deveria gerar backup"

# VM instalada sem --reapply: recusa (código 4) sem tocar em nada.
printf 'abc123\n' >"${INSTALLED_MARKER}"
printf 'RC_ENVIRONMENT=production\n' >"${ENV_FILE}"
set +e
guard_existing_installation >/dev/null 2>"${TMP}/guard.err"
rc=$?
set -e
[[ ${rc} -eq 4 ]] || fail "VM instalada sem --reapply deveria recusar (código ${rc})"
grep -q "deploy_release.sh" "${TMP}/guard.err" || fail "recusa sem indicar o deploy transacional"
[[ ! -d "${REAPPLY_BACKUP_ROOT}" ]] || fail "recusa não pode gerar efeitos"

# Checkout git sem marcador (instalação anterior interrompida) também conta como instalada.
rm -f "${INSTALLED_MARKER}"
mkdir -p "${BASE}/.git"
set +e
guard_existing_installation >/dev/null 2>&1
rc=$?
set -e
[[ ${rc} -eq 4 ]] || fail "checkout existente sem --reapply deveria recusar (código ${rc})"
rmdir "${BASE}/.git"
printf 'abc123\n' >"${INSTALLED_MARKER}"

# Backup que falha (snapshot ilegível) aborta a reaplicação antes de qualquer mudança.
REAPPLY=1
printf 'não é sqlite' >"${TMP}/broken.db"
REAPPLY_DB_FILE="${TMP}/broken.db"
set +e
guard_existing_installation >/dev/null 2>&1
rc=$?
set -e
[[ ${rc} -eq 5 ]] || fail "backup com falha deveria abortar a reaplicação (código ${rc})"
rm -rf "${REAPPLY_BACKUP_ROOT}"
REAPPLY_DB_FILE="${DB_FILE}"

# Com --reapply: backup do banco (snapshot consistente), env e commit antes de qualquer mudança.
REAPPLY=1
guard_existing_installation >"${TMP}/guard.out"
backup_dir="$(find "${REAPPLY_BACKUP_ROOT}" -mindepth 1 -maxdepth 1 -type d -name 'reapply-*' | head -n1)"
[[ -n "${backup_dir}" ]] || fail "--reapply não criou backup"
[[ "$(read_db "${backup_dir}/product-db-before.sqlite3")" == "snapshot" ]] || fail "snapshot do banco ausente/errado"
cmp -s "${ENV_FILE}" "${backup_dir}/rc-geradores.env" || fail "env não copiado"
cmp -s "${INSTALLED_MARKER}" "${backup_dir}/deployed-commit" || fail "marcador não copiado"
grep -q "Reaplicação: backup" "${TMP}/guard.out" || fail "caminho do backup não informado"

# --reapply nunca puxa código novo (o passo [3/15] só faz pull/checkout se for clone novo).
awk '/\[3\/15\]/,/^fi$/' "${INSTALL}" | grep -Eq 'git .*(pull|fetch|checkout)' \
  && fail "install.sh ainda atualiza código num checkout existente"
grep -q 'guard_existing_installation || exit' "${INSTALL}" || fail "guarda não é chamada"
unset -f python3
echo "A6 install.sh exige --reapply, faz backup e não puxa código: OK"

echo "FAB-0106 deploy/instalação seguros: OK"
