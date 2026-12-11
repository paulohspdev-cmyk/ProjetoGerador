#!/usr/bin/env bash
set -Eeuo pipefail

BASE="${RC_PROJECT_ROOT:-/opt/rc-geradores}"
ENV_FILE="${RC_ENV_FILE:-/etc/rc-geradores.env}"
REF="${1:-origin/main}"
STAMP="$(date +%Y%m%d-%H%M%S)"
STAGE="/tmp/rc-geradores-deploy-${STAMP}"
BACKUP_ROOT="/var/lib/rc-geradores/backups"
# FAB-0109 M13: o backup de deploy (env, units, banco, código) é lido pelo rollback COMO ROOT e
# copiado para /etc. Ele ficava em BACKUP_ROOT, que pertence a rcgeradores: o usuário de serviço
# podia trocar o diretório e escalar para root no próximo rollback. Agora fica fora de
# /var/lib/rc-geradores, num diretório só do root (0700).
DEPLOY_BACKUP_ROOT="${RC_DEPLOY_BACKUP_ROOT:-/var/backups/rc-geradores-deploy}"
BACKUP="${DEPLOY_BACKUP_ROOT}/deploy-${STAMP}"
NEW_OUTPUT="${BASE}/.output.new-${STAMP}"
OLD_OUTPUT="${BASE}/.output.before-${STAMP}"
OLD_VENV="${BASE}/backend/.venv.before-${STAMP}"
OLD_READER="${BASE}/.rapid-reader.before-${STAMP}"
TEST_PORT="${RC_DEPLOY_TEST_PORT:-3101}"
WEB_TLS_MODE="${RC_WEB_TLS_MODE:-managed}"
TEST_PID=""
CONTROL_SOCKET="/run/rc-geradores/control.sock"
DB_FILE="/var/lib/rc-geradores/rc-geradores.db"
NGINX_SITE="/etc/nginx/sites-available/rc-geradores"
NGINX_ENABLED_DIR="/etc/nginx/sites-enabled"
TLS_DIR="/etc/ssl/rc-geradores"
SCADA_COMMON=""
PREV_HEAD=""
PREV_BRANCH=""
MARKER_EXISTED=0
VENV_SWAPPED=0
READER_SWAPPED=0
OUTPUT_SWAPPED=0
VENV_EXISTED=0
READER_EXISTED=0
OUTPUT_EXISTED=0
ROLLBACK_FAILED_RC=70
DB_SNAPSHOT=""
NGINX_SITE_EXISTED=0
NGINX_ENABLED_EXISTED=0
TLS_DIR_EXISTED=0
RAPID_NETWORK_APPLIED=0
RAPID_NETWORK_DROPIN="50-rc-geradores-network.conf"
RAPID_NETWORK_SERVICES=(scadaserver6 scadaagent6 scadaweb6)

SERVICES=(rc-geradores-provision rc-geradores-worker rc-geradores-bridge rc-geradores-api rc-geradores-frontend)
SWAP_SERVICES=("${SERVICES[@]}")
BRIDGE_RESTART_NEEDED=1

log() { printf '\n=== %s ===\n' "$*"; }
fail() { echo "ERRO: $*" >&2; exit 1; }

resolve_release_commit() {
  local ref="$1"
  local branch=""
  local remote_match=""

  case "${ref}" in
    origin/*) branch="${ref#origin/}" ;;
    refs/heads/*) branch="${ref#refs/heads/}" ;;
    refs/remotes/origin/*) branch="${ref#refs/remotes/origin/}" ;;
  esac

  if [[ -n "${branch}" ]]; then
    git check-ref-format --branch "${branch}" >/dev/null 2>&1 || return 1
    git -c safe.directory="${BASE}" -C "${BASE}" fetch --quiet --no-tags origin "refs/heads/${branch}"
    git -c safe.directory="${BASE}" -C "${BASE}" rev-parse 'FETCH_HEAD^{commit}'
    return
  fi

  if [[ "${ref}" =~ ^[0-9a-fA-F]{40}$ ]]; then
    if ! git -c safe.directory="${BASE}" -C "${BASE}" cat-file -e "${ref}^{commit}" 2>/dev/null; then
      git -c safe.directory="${BASE}" -C "${BASE}" fetch --quiet --no-tags origin "${ref}"
    fi
    git -c safe.directory="${BASE}" -C "${BASE}" rev-parse "${ref}^{commit}"
    return
  fi

  if git check-ref-format --branch "${ref}" >/dev/null 2>&1; then
    remote_match="$(git -c safe.directory="${BASE}" -C "${BASE}" ls-remote --exit-code origin "refs/heads/${ref}" 2>/dev/null | awk 'NR == 1 { print $1 }' || true)"
    if [[ -n "${remote_match}" ]]; then
      git -c safe.directory="${BASE}" -C "${BASE}" fetch --quiet --no-tags origin "refs/heads/${ref}"
      git -c safe.directory="${BASE}" -C "${BASE}" rev-parse 'FETCH_HEAD^{commit}'
      return
    fi
  fi

  git -c safe.directory="${BASE}" -C "${BASE}" rev-parse "${ref}^{commit}"
}

preserve_previous_frontend_assets() {
  local previous_output="$1"
  local next_output="$2"
  local previous_assets="${previous_output}/public/assets"
  local next_assets="${next_output}/public/assets"
  local previous_manifest="${previous_output}/.rc-current-assets"
  local next_manifest="${next_output}/.rc-current-assets"
  local rel src dest
  local preserved=0

  [[ -d "${next_assets}" ]] || {
    echo "build novo sem diretório public/assets: ${next_assets}" >&2
    return 1
  }

  # Registra somente os assets nativos desta release ANTES de adicionar o fallback.
  # Assim o próximo deploy preserva apenas uma geração anterior e não acumula
  # chunks antigos indefinidamente.
  find "${next_assets}" -type f -printf '%P\n' | sort >"${next_manifest}"

  if [[ ! -d "${previous_assets}" ]]; then
    echo "Assets anteriores: nenhum"
    return 0
  fi

  copy_previous_asset() {
    rel="$1"
    [[ -n "${rel}" ]] || return 0
    [[ "${rel}" != /* && "${rel}" != ".." && "${rel}" != ../* && "${rel}" != */../* && "${rel}" != */.. ]] || return 0
    src="${previous_assets}/${rel}"
    dest="${next_assets}/${rel}"
    [[ -f "${src}" ]] || return 0
    [[ -e "${dest}" ]] && return 0
    mkdir -p "$(dirname "${dest}")"
    cp -a "${src}" "${dest}"
    preserved=$((preserved + 1))
  }

  if [[ -f "${previous_manifest}" ]]; then
    while IFS= read -r rel; do
      copy_previous_asset "${rel}"
    done <"${previous_manifest}"
  else
    # Primeira implantação deste mecanismo: a release antiga ainda não possui
    # manifesto, então preservamos somente os assets que ela contém agora.
    while IFS= read -r -d '' src; do
      copy_previous_asset "${src#${previous_assets}/}"
    done < <(find "${previous_assets}" -type f -print0)
  fi

  echo "Assets anteriores preservados para clientes com release aberta: ${preserved}"
}

cleanup() {
  if [[ -n "${TEST_PID}" ]]; then
    kill "${TEST_PID}" 2>/dev/null || true
    wait "${TEST_PID}" 2>/dev/null || true
  fi
  rm -rf "${STAGE}" "${NEW_OUTPUT}" 2>/dev/null || true
}
trap cleanup EXIT

[[ ${EUID} -eq 0 ]] || fail "execute como root: sudo bash ops/deploy_release.sh [ref]"
[[ -d "${BASE}/.git" ]] || fail "repositório não encontrado em ${BASE}"
[[ -f "${BASE}/package.json" ]] || fail "package.json não encontrado em ${BASE}"
[[ -f "${ENV_FILE}" ]] || fail "arquivo de ambiente não encontrado: ${ENV_FILE}"

set -a
# shellcheck disable=SC1090
source "${ENV_FILE}"
set +a
CONTROL_SOCKET="${RC_RAPID_CONTROL_SOCKET:-${CONTROL_SOCKET}}"
DB_FILE="${RC_DB_FILE:-${RC_DATA_DIR:-/var/lib/rc-geradores}/rc-geradores.db}"
WEB_TLS_MODE="${RC_WEB_TLS_MODE:-${WEB_TLS_MODE}}"

REQUIRED_CMDS=(git tar npm node curl systemctl runuser ss python3 dotnet install cp mv hostname id find awk stat dirname)
if [[ "${WEB_TLS_MODE}" != "external_proxy" ]]; then REQUIRED_CMDS+=(nginx openssl); fi
for cmd in "${REQUIRED_CMDS[@]}"; do
  command -v "${cmd}" >/dev/null 2>&1 || fail "comando obrigatório não encontrado: ${cmd}"
done
id rcgeradores >/dev/null 2>&1 || fail "usuário de serviço rcgeradores não existe"
for file in \
  /opt/scada/BaseDAT/commline.dat \
  /opt/scada/BaseDAT/device.dat \
  /opt/scada/BaseDAT/cnl.dat; do
  [[ -f "${file}" ]] || fail "Rapid SCADA incompleto: ${file}"
  chgrp rcgeradores "${file}"
  chmod 0640 "${file}"
done
python3 -m venv --help >/dev/null 2>&1 || fail "python3-venv não está disponível"
dotnet --list-sdks 2>/dev/null | grep -q '^8\.' || fail ".NET SDK 8 é obrigatório para publicar o leitor Rapid"
SCADA_COMMON="$(find /opt/scada -type f -name ScadaCommon.dll -print -quit 2>/dev/null || true)"
[[ -n "${SCADA_COMMON}" && -f "${SCADA_COMMON}" ]] || fail "ScadaCommon.dll não encontrado antes do deploy"
if [[ "${WEB_TLS_MODE}" != "external_proxy" ]]; then
  nginx -t >/dev/null 2>&1 || fail "configuração Nginx atual é inválida; corrija antes do deploy"
else
  log "TLS/HTTPS delegado ao proxy externo; deploy não tocará em certificado ou configuração HTTPS"
fi

log "VALIDANDO CHECKOUT ATUAL"
PREV_HEAD="$(git -c safe.directory="${BASE}" -C "${BASE}" rev-parse HEAD)"
PREV_BRANCH="$(git -c safe.directory="${BASE}" -C "${BASE}" symbolic-ref --short -q HEAD || true)"
DIRTY="$(git -c safe.directory="${BASE}" -C "${BASE}" status --porcelain --untracked-files=no)"
[[ -z "${DIRTY}" ]] || { echo "${DIRTY}" >&2; fail "há alterações locais rastreadas em ${BASE}"; }

log "RESOLVENDO RELEASE ${REF}"
COMMIT="$(resolve_release_commit "${REF}")" || fail "não foi possível resolver/fazer fetch da release ${REF}"
[[ -n "${COMMIT}" ]] || fail "release ${REF} resolveu para SHA vazio"
echo "Commit: ${COMMIT}"

# Conexões de modem reverse TCP são iniciadas pelo equipamento remoto. Reiniciar
# a bridge em um deploy puramente visual/API derruba essas sessões e alguns DTUs
# demoram minutos para reconectar. Preservamos a bridge quando nenhum arquivo
# do seu runtime/dependências mudou; alterações relevantes continuam forçando
# restart normalmente.
# RCG-07 FAB-0091 (E01 N10): o conjunto vem do grafo de imports do ExecStart da
# unit (ops/bridge_restart_deps.py), calculado na revisão anterior e na nova.
# Qualquer erro na análise mantém o restart (falha segura).
# --no-renames: rename vira remocao + adicao; o caminho antigo tambem entra (Q01 FAB-0092).
CHANGED_FILES="$(git -c safe.directory="${BASE}" -C "${BASE}" diff --name-only --no-renames "${PREV_HEAD}" "${COMMIT}")"
BRIDGE_DEPS_SCRIPT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/bridge_restart_deps.py"
BRIDGE_DEPS_RC=0
BRIDGE_DEPS_HITS="$(python3 "${BRIDGE_DEPS_SCRIPT}" --repo "${BASE}" --old "${PREV_HEAD}" --new "${COMMIT}" --changed-from-stdin <<<"${CHANGED_FILES}")" || BRIDGE_DEPS_RC=$?
if [[ ! -f "${BRIDGE_DEPS_SCRIPT}" ]]; then
  log "BRIDGE SERÁ REINICIADA — ANALISADOR DE DEPENDÊNCIAS AUSENTE (FALHA SEGURA)"
elif (( BRIDGE_DEPS_RC == 1 )); then
  BRIDGE_RESTART_NEEDED=0
  SWAP_SERVICES=(rc-geradores-provision rc-geradores-worker rc-geradores-api rc-geradores-frontend)
  log "BRIDGE PRESERVADA — RELEASE SEM ALTERAÇÃO NO RUNTIME DE COMUNICAÇÃO"
elif (( BRIDGE_DEPS_RC == 0 )); then
  log "BRIDGE SERÁ REINICIADA — RELEASE ALTERA RUNTIME/DEPENDÊNCIAS DE COMUNICAÇÃO:"
  printf '  %s\n' ${BRIDGE_DEPS_HITS}
else
  log "BRIDGE SERÁ REINICIADA — ANÁLISE DE DEPENDÊNCIAS FALHOU (código ${BRIDGE_DEPS_RC}; FALHA SEGURA)"
fi

log "CRIANDO STAGING LIMPO"
mkdir -p "${STAGE}"
git -c safe.directory="${BASE}" -C "${BASE}" archive "${COMMIT}" | tar -x -C "${STAGE}"
cd "${STAGE}"

test -f scripts/validation/check-architecture.mjs || fail "release sem guardrail de arquitetura"
test -f scripts/validation/check-functional-surfaces.mjs || fail "release sem guardrail funcional"
test -f backend/requirements.txt || fail "release sem requirements do backend"
test -f rapid/reader/RcRapidReader.csproj || fail "release sem projeto do leitor Rapid"
test -f infrastructure/systemd/rc-geradores-api.service || fail "release sem unidades systemd"
if [[ "${WEB_TLS_MODE}" != "external_proxy" ]]; then
  test -f infrastructure/nginx/rc-geradores.conf || fail "release sem configuração Nginx"
  test -f ops/configure_https.sh || fail "release sem hardening HTTPS"
fi
test -f ops/preflight_vm.sh || fail "release sem preflight seguro da VM"
grep -q 'require_remove = require_remove_permission' backend/app/auth.py || fail "release sem bloqueio da exclusão direta de gerador"
grep -q '"device": rapid_device' backend/app/control.py || fail "controle IG200 ainda está fixando Rapid Device"

log "PRE-FLIGHT DO RELEASE ANTES DE PARAR SERVIÇOS"
RC_PROJECT_ROOT="${BASE}" RC_ENV_FILE="${ENV_FILE}" RC_DEPLOY_TEST_PORT="${TEST_PORT}" \
  bash "${STAGE}/ops/preflight_vm.sh" "${REF}" "${COMMIT}"

log "VALIDANDO FRONTEND FORA DA PRODUÇÃO"
npm ci --include=dev
npm run check:architecture
npm run check:functional
npm run lint
npm run typecheck
NITRO_PRESET=node-server npm run build
npm prune --omit=dev
[[ -f .output/server/index.mjs ]] || fail "build não gerou .output/server/index.mjs"

log "SMOKE ISOLADO NA PORTA ${TEST_PORT}"
if ss -ltn 2>/dev/null | grep -q ":${TEST_PORT} "; then fail "porta ${TEST_PORT} já está ocupada"; fi
runuser -u rcgeradores -- env NODE_ENV=production HOST=127.0.0.1 PORT="${TEST_PORT}" node "${STAGE}/.output/server/index.mjs" >"/tmp/rc-deploy-${STAMP}.log" 2>&1 &
TEST_PID=$!
SMOKE_OK=0
for _ in $(seq 1 30); do
  if curl -fsS "http://127.0.0.1:${TEST_PORT}/" >/dev/null 2>&1; then SMOKE_OK=1; break; fi
  sleep 0.5
done
if [[ ${SMOKE_OK} -ne 1 ]]; then cat "/tmp/rc-deploy-${STAMP}.log" >&2 || true; fail "frontend novo não respondeu"; fi
kill "${TEST_PID}" 2>/dev/null || true
wait "${TEST_PID}" 2>/dev/null || true
TEST_PID=""

log "BACKUP TRANSACIONAL DA PRODUÇÃO"
# O diretório raiz também é usado pelo backup completo executado pelo worker
# não privilegiado. Se o primeiro deploy o criar como root, os backups
# agendados falham com EACCES.
install -d -m 0750 -o rcgeradores -g rcgeradores "${BACKUP_ROOT}"
case "${DEPLOY_BACKUP_ROOT}/" in
  /var/lib/rc-geradores/*) fail "RC_DEPLOY_BACKUP_ROOT não pode ficar sob /var/lib/rc-geradores (dono rcgeradores)" ;;
esac
[[ ! -L "${DEPLOY_BACKUP_ROOT}" ]] || fail "${DEPLOY_BACKUP_ROOT} é link simbólico"
install -d -m 0700 -o root -g root "${DEPLOY_BACKUP_ROOT}"
[[ "$(stat -c '%U:%G:%a' "${DEPLOY_BACKUP_ROOT}")" == "root:root:700" ]] \
  || fail "${DEPLOY_BACKUP_ROOT} deveria ser root:root 0700"
[[ "$(stat -c '%U' "$(dirname "${DEPLOY_BACKUP_ROOT}")")" == "root" ]] \
  || fail "pai de ${DEPLOY_BACKUP_ROOT} deveria pertencer ao root"
install -d -m 0700 -o root -g root "${BACKUP}"
printf '%s\n' "${PREV_HEAD}" >"${BACKUP}/git-head-before"
printf '%s\n' "${PREV_BRANCH}" >"${BACKUP}/git-branch-before"
cp -a "${ENV_FILE}" "${BACKUP}/rc-geradores.env"
if [[ -f /var/lib/rc-geradores/rapid-bindings.json ]]; then cp -a /var/lib/rc-geradores/rapid-bindings.json "${BACKUP}/rapid-bindings.json"; fi
if [[ -f /var/lib/rc-geradores/deployed-commit ]]; then cp -a /var/lib/rc-geradores/deployed-commit "${BACKUP}/deployed-commit-before"; MARKER_EXISTED=1; fi

mkdir -p "${BACKUP}/systemd" "${BACKUP}/web"
: >"${BACKUP}/systemd-existing.txt"
for unit in "${STAGE}"/infrastructure/systemd/*.service; do
  name="$(basename "${unit}")"
  if [[ -f "/etc/systemd/system/${name}" ]]; then
    cp -a "/etc/systemd/system/${name}" "${BACKUP}/systemd/${name}"
    echo "${name}" >>"${BACKUP}/systemd-existing.txt"
  fi
done

mkdir -p "${BACKUP}/rapid-network"
: >"${BACKUP}/rapid-network-existing.txt"
: >"${BACKUP}/rapid-network-active.txt"
for svc in "${RAPID_NETWORK_SERVICES[@]}"; do
  dir="/etc/systemd/system/${svc}.service.d"
  target="${dir}/${RAPID_NETWORK_DROPIN}"
  if [[ -f "${target}" ]]; then
    cp -a "${target}" "${BACKUP}/rapid-network/${svc}.conf"
    echo "${svc}" >>"${BACKUP}/rapid-network-existing.txt"
  fi
  if systemctl is-active --quiet "${svc}.service"; then
    echo "${svc}" >>"${BACKUP}/rapid-network-active.txt"
  fi
done

if [[ "${WEB_TLS_MODE}" != "external_proxy" ]]; then
  if [[ -e "${NGINX_SITE}" || -L "${NGINX_SITE}" ]]; then
    cp -a "${NGINX_SITE}" "${BACKUP}/web/nginx-site-before"
    NGINX_SITE_EXISTED=1
  fi
  if [[ -d "${NGINX_ENABLED_DIR}" ]]; then
    cp -a "${NGINX_ENABLED_DIR}" "${BACKUP}/web/sites-enabled-before"
    NGINX_ENABLED_EXISTED=1
  fi
  if [[ -d "${TLS_DIR}" ]]; then
    cp -a "${TLS_DIR}" "${BACKUP}/web/tls-before"
    TLS_DIR_EXISTED=1
  fi
fi

tar --exclude='.git' --exclude='node_modules' --exclude='.output*' --exclude='backend/.venv*' --exclude='.rapid-reader*' -C "${BASE}" -czf "${BACKUP}/source-before.tgz" .

echo "Backup: ${BACKUP}"

unit_stopped() {
  # Parada confirmada pelo estado real (não pelo código de saída do stop): só inactive/failed.
  local state
  state="$(systemctl show -p ActiveState --value "$1" 2>/dev/null)" || return 1
  [[ "${state}" == "inactive" || "${state}" == "failed" ]]
}

restore_db_snapshot() {
  # FAB-0106 A4: a bridge também grava no SQLite (traffic_store). Quando o deploy a preserva,
  # ela fica fora de SWAP_SERVICES e segue com o banco aberto: trocar o arquivo e apagar
  # -wal/-shm sob ela perde escritas e pode deixar um WAL órfão sobre o snapshot. Para a
  # bridge ANTES de restaurar e, se ela (ou qualquer serviço que grava) não parar, ABORTA sem
  # tocar no banco (Q01 rev 56). O rollback religa todos os SERVICES no fim.
  local unit
  systemctl stop rc-geradores-bridge 2>/dev/null || true
  for unit in rc-geradores-bridge "${SWAP_SERVICES[@]}"; do
    if ! unit_stopped "${unit}"; then
      echo "ERRO: ${unit} não parou; banco NÃO restaurado (snapshot preservado em ${DB_SNAPSHOT})." >&2
      echo "      Intervenção manual: pare o serviço e restaure o snapshot." >&2
      return 1
    fi
  done
  python3 - "${DB_SNAPSHOT}" "${DB_FILE}" <<'PY'
import os, shutil, sqlite3, sys
src, dst = sys.argv[1:3]
tmp = dst + ".rollback.tmp"
shutil.copy2(src, tmp)
c = sqlite3.connect(f"file:{tmp}?mode=ro", uri=True)
try:
    rows=[r[0] for r in c.execute("PRAGMA quick_check")]
    integrity=[r[0] for r in c.execute("PRAGMA integrity_check")]
finally:
    c.close()
if rows != ["ok"] or integrity != ["ok"]:
    raise SystemExit("snapshot de rollback SQLite inválido")
for suffix in ("-wal", "-shm"):
    try:
        os.unlink(dst + suffix)
    except FileNotFoundError:
        pass
os.replace(tmp, dst)
PY
  [[ $? -eq 0 ]] || return 1
  # Q01 rev 58: banco restaurado com dono/modo errados = API/worker sem acesso; é falha.
  if ! chown rcgeradores:rcgeradores "${DB_FILE}" || ! chmod 0640 "${DB_FILE}"; then
    echo "ERRO: banco restaurado, mas chown/chmod de ${DB_FILE} falhou." >&2
    return 1
  fi
}

# Q01 rev 58: a intenção é registrada ANTES do mv (EXISTED e SWAPPED), e o rollback descobre o
# estado pelo que existe: um sinal entre o mv e o registro não deixa mais o runtime original
# esquecido em <dir>.before-*.
swap_aside() {  # swap_aside <VAR> <atual> <antigo>
  local var="$1" cur="$2" old="$3"
  rm -rf "${old:?}"
  if [[ -e "${cur}" ]]; then printf -v "${var}_EXISTED" 1; else printf -v "${var}_EXISTED" 0; fi
  printf -v "${var}_SWAPPED" 1
  if [[ -e "${cur}" ]]; then mv "${cur}" "${old}"; fi
}

restore_aside() {  # restore_aside <VAR> <atual> <antigo> -> 0 só se o original voltou
  local var="$1" cur="$2" old="$3" swapped existed
  swapped="${var}_SWAPPED"; existed="${var}_EXISTED"
  [[ "${!swapped}" -eq 1 ]] || return 0
  if [[ -e "${old}" ]]; then
    rm -rf "${cur:?}" && mv "${old}" "${cur}"
  elif [[ "${!existed}" -eq 1 ]]; then
    [[ -e "${cur}" ]]  # o mv não chegou a acontecer: o original continua no lugar
  else
    rm -rf "${cur:?}"  # não existia antes: remove o que o deploy criou
  fi
}

# FAB-0106 (decisão M01 após Q01 rev 59): se QUALQUER serviço que precisa parar não parar, o
# deploy/rollback ABORTA sem alterar runtime, código nem banco, religa o que parou e sai != 0.
ACTIVE_BEFORE_SERVICES=()
record_active_services() {  # Q01 rev 60: estado anterior, para o abort religar SÓ o que estava ativo
  local unit
  ACTIVE_BEFORE_SERVICES=()
  for unit in "${SERVICES[@]}"; do
    if systemctl is-active --quiet "${unit}" 2>/dev/null; then ACTIVE_BEFORE_SERVICES+=("${unit}"); fi
  done
}

abort_services_not_stopped() {  # abort_services_not_stopped <exit> <units não paradas...>
  local rc="$1" unit
  shift
  trap - ERR
  trap '' INT TERM HUP
  set +e
  echo "ERRO: não pararam: $*. ABORTADO sem alterar runtime, código nem banco." >&2
  for unit in "${ACTIVE_BEFORE_SERVICES[@]}"; do
    if ! systemctl start "${unit}" 2>/dev/null; then
      echo "ERRO: falha ao religar ${unit}; intervenção manual necessária." >&2
    fi
  done
  exit "${rc}"
}

quiesce_swap_services() {  # para os serviços da troca; se algum não parar, aborta sem trocar nada
  local unit
  local -a stuck=()
  systemctl stop "${SWAP_SERVICES[@]}" 2>/dev/null || true
  for unit in "${SWAP_SERVICES[@]}"; do unit_stopped "${unit}" || stuck+=("${unit}"); done
  if (( ${#stuck[@]} )); then abort_services_not_stopped 1 "${stuck[@]}"; fi
}

# FAB-0106 A5: além de ERR, Ctrl-C (INT), kill (TERM) e queda da sessão SSH (HUP) no meio da
# troca de runtime também restauram a produção anterior, em vez de deixar serviços parados.
arm_rollback_traps() {
  trap 'rc=$?; rollback; exit "$rc"' ERR
  trap 'rollback; exit 130' INT
  trap 'rollback; exit 143' TERM
  trap 'rollback; exit 129' HUP
}

disarm_rollback_traps() {
  trap - ERR INT TERM HUP
}

rollback() {
  trap - ERR
  trap '' INT TERM HUP  # um segundo sinal não interrompe o rollback já em curso
  set +e
  # Q01 rev 58: cada passo é conferido; qualquer falha é listada e o script sai com 70
  # (intervenção manual), nunca com "Rollback concluído".
  local unit svc dir target
  local -a failed=() must_stop=("${SWAP_SERVICES[@]}") stuck=()
  echo; echo "========================================="; echo " FALHA - ROLLBACK TRANSACIONAL"; echo "========================================="
  # Q01 rev 59: antes de tocar em qualquer coisa, tudo que lê o runtime ou grava no banco precisa
  # estar CONFIRMADAMENTE parado (a bridge também, se o banco será restaurado). Senão o rollback
  # não altera nada: religa o que parou, lista e sai 70 (intervenção manual).
  if [[ -n "${DB_SNAPSHOT}" && -f "${DB_SNAPSHOT}" ]]; then must_stop+=(rc-geradores-bridge); fi
  systemctl stop "${must_stop[@]}" 2>/dev/null
  for unit in "${must_stop[@]}"; do unit_stopped "${unit}" || stuck+=("${unit}"); done
  if (( ${#stuck[@]} )); then
    echo "ERRO: ROLLBACK ABORTADO para ${PREV_HEAD}: runtime, código e banco NÃO foram restaurados." >&2
    echo "  Intervenção manual: pare os serviços e rode deploy_release.sh ${PREV_HEAD}. Backup em ${BACKUP}." >&2
    abort_services_not_stopped "${ROLLBACK_FAILED_RC}" "${stuck[@]}"
  fi

  restore_aside OUTPUT "${BASE}/.output" "${OLD_OUTPUT}" || failed+=("frontend .output (anterior em ${OLD_OUTPUT})")
  restore_aside VENV "${BASE}/backend/.venv" "${OLD_VENV}" || failed+=("venv (anterior em ${OLD_VENV})")
  restore_aside READER "${BASE}/.rapid-reader" "${OLD_READER}" || failed+=("leitor Rapid (anterior em ${OLD_READER})")

  if [[ -n "${PREV_BRANCH}" ]]; then
    git -c safe.directory="${BASE}" -C "${BASE}" checkout -B "${PREV_BRANCH}" "${PREV_HEAD}" || failed+=("checkout ${PREV_HEAD}")
  else
    git -c safe.directory="${BASE}" -C "${BASE}" checkout --detach "${PREV_HEAD}" || failed+=("checkout ${PREV_HEAD}")
  fi
  git -c safe.directory="${BASE}" -C "${BASE}" reset --hard "${PREV_HEAD}" || failed+=("reset ${PREV_HEAD}")
  tar -C "${BASE}" -xzf "${BACKUP}/source-before.tgz" || failed+=("código (source-before.tgz)")

  for unit in "${STAGE}"/infrastructure/systemd/*.service; do
    rm -f "/etc/systemd/system/$(basename "${unit}")" || failed+=("remoção da unit $(basename "${unit}")")
  done
  if [[ -d "${BACKUP}/systemd" ]]; then
    cp -a "${BACKUP}/systemd"/*.service /etc/systemd/system/ || failed+=("units systemd anteriores")
  fi

  if [[ ${RAPID_NETWORK_APPLIED} -eq 1 ]]; then
    for svc in "${RAPID_NETWORK_SERVICES[@]}"; do
      dir="/etc/systemd/system/${svc}.service.d"
      target="${dir}/${RAPID_NETWORK_DROPIN}"
      rm -f "${target}" || failed+=("remoção de ${target}")
      if grep -Fxq "${svc}" "${BACKUP}/rapid-network-existing.txt" 2>/dev/null; then
        { install -d -m 0755 "${dir}" && cp -a "${BACKUP}/rapid-network/${svc}.conf" "${target}"; } \
          || failed+=("drop-in de rede ${svc}")
      fi
    done
  fi
  systemctl daemon-reload || failed+=("daemon-reload")
  if [[ ${RAPID_NETWORK_APPLIED} -eq 1 && -f "${BACKUP}/rapid-network-active.txt" ]]; then
    while IFS= read -r svc; do
      [[ -n "${svc}" ]] || continue
      systemctl restart "${svc}.service" >/dev/null 2>&1 || failed+=("religar ${svc}")
    done <"${BACKUP}/rapid-network-active.txt"
  fi

  if [[ -n "${DB_SNAPSHOT}" && -f "${DB_SNAPSHOT}" ]]; then
    restore_db_snapshot || failed+=("banco (snapshot preservado em ${DB_SNAPSHOT})")
  fi

  cp -a "${BACKUP}/rc-geradores.env" "${ENV_FILE}" || failed+=("env")
  if [[ ${MARKER_EXISTED} -eq 1 && -f "${BACKUP}/deployed-commit-before" ]]; then
    cp -a "${BACKUP}/deployed-commit-before" /var/lib/rc-geradores/deployed-commit || failed+=("marcador deployed-commit")
  else
    rm -f /var/lib/rc-geradores/deployed-commit || failed+=("remoção do marcador deployed-commit")
  fi

  if [[ "${WEB_TLS_MODE}" != "external_proxy" ]]; then
    if [[ ${NGINX_SITE_EXISTED} -eq 1 && -e "${BACKUP}/web/nginx-site-before" ]]; then
      { rm -f "${NGINX_SITE}" && cp -a "${BACKUP}/web/nginx-site-before" "${NGINX_SITE}"; } || failed+=("site nginx")
    else
      rm -f "${NGINX_SITE}" || failed+=("remoção do site nginx")
    fi
    if [[ ${NGINX_ENABLED_EXISTED} -eq 1 && -d "${BACKUP}/web/sites-enabled-before" ]]; then
      { rm -rf "${NGINX_ENABLED_DIR:?}" && cp -a "${BACKUP}/web/sites-enabled-before" "${NGINX_ENABLED_DIR}"; } \
        || failed+=("sites-enabled")
    fi
    if [[ ${TLS_DIR_EXISTED} -eq 1 && -d "${BACKUP}/web/tls-before" ]]; then
      { rm -rf "${TLS_DIR:?}" && cp -a "${BACKUP}/web/tls-before" "${TLS_DIR}"; } || failed+=("TLS")
    else
      rm -rf "${TLS_DIR:?}" || failed+=("remoção do TLS novo")
    fi
    { nginx -t >/dev/null 2>&1 && systemctl restart nginx >/dev/null 2>&1; } || failed+=("nginx")
  fi

  systemctl start "${SERVICES[@]}" 2>/dev/null || failed+=("religar serviços RC")
  if (( ${#failed[@]} )); then
    echo "ERRO: ROLLBACK INCOMPLETO para ${PREV_HEAD}; intervenção manual necessária. Backup em ${BACKUP}." >&2
    printf '  - falhou: %s\n' "${failed[@]}" >&2
    exit "${ROLLBACK_FAILED_RC}"
  fi
  echo "Rollback concluído para ${PREV_HEAD}."
}

# A partir daqui qualquer erro inesperado (ou sinal) também restaura a produção anterior.
record_active_services  # antes de armar e de parar qualquer coisa
arm_rollback_traps

log "PARANDO SERVIÇOS RC PARA TROCA DE RUNTIME"
quiesce_swap_services  # se algum não parar: aborta sem trocar nada, religa e sai != 0

log "CRIANDO SNAPSHOT AUTORITATIVO APÓS INTERROMPER ESCRITAS"
if [[ -f "${DB_FILE}" ]]; then
  # Q01 rev 58: o snapshot só passa a valer (DB_SNAPSHOT) depois de completo e conferido; um
  # sinal no meio da cópia não pode fazer o rollback restaurar um arquivo parcial/vazio.
  DB_SNAPSHOT_PARTIAL="${BACKUP}/product-db-before.sqlite3.partial"
  python3 - "${DB_FILE}" "${DB_SNAPSHOT_PARTIAL}" <<'PY'
import sqlite3, sys
src, dst = sys.argv[1:3]
a = sqlite3.connect(src); b = sqlite3.connect(dst)
try: a.backup(b)
finally: b.close(); a.close()
c = sqlite3.connect(f"file:{dst}?mode=ro", uri=True)
try: rows = [r[0] for r in c.execute("PRAGMA quick_check")]
finally: c.close()
if rows != ["ok"]: raise SystemExit("snapshot SQLite inválido: " + "; ".join(rows))
print("Snapshot SQLite pós-quiescência: OK")
PY
  chmod 0640 "${DB_SNAPSHOT_PARTIAL}"
  mv "${DB_SNAPSHOT_PARTIAL}" "${BACKUP}/product-db-before.sqlite3"
  DB_SNAPSHOT="${BACKUP}/product-db-before.sqlite3"
fi

log "ALINHANDO CHECKOUT AO COMMIT ${COMMIT}"
git -c safe.directory="${BASE}" -C "${BASE}" checkout --detach "${COMMIT}"
git -c safe.directory="${BASE}" -C "${BASE}" reset --hard "${COMMIT}"
[[ "$(git -c safe.directory="${BASE}" -C "${BASE}" rev-parse HEAD)" == "${COMMIT}" ]] || { rollback; fail "HEAD não ficou no commit solicitado"; }

log "INSTALANDO VENV DO BACKEND"
swap_aside VENV "${BASE}/backend/.venv" "${OLD_VENV}"
if ! python3 -m venv "${BASE}/backend/.venv"; then rollback; fail "falha ao criar venv"; fi
if ! "${BASE}/backend/.venv/bin/pip" install --disable-pip-version-check -r "${BASE}/backend/requirements.txt"; then rollback; fail "falha ao instalar dependências Python"; fi
chown -R root:root "${BASE}/backend/.venv"
chmod -R u=rwX,go=rX "${BASE}/backend/.venv"

log "COMPILANDO LEITOR RAPID"
[[ -f "${SCADA_COMMON}" ]] || { rollback; fail "ScadaCommon.dll desapareceu durante o deploy"; }
swap_aside READER "${BASE}/.rapid-reader" "${OLD_READER}"
mkdir -p "${BASE}/.rapid-reader"
if ! dotnet build "${BASE}/rapid/reader/RcRapidReader.csproj" -c Release -o "${BASE}/.rapid-reader" -p:ScadaCommonPath="${SCADA_COMMON}" --nologo; then rollback; fail "falha ao compilar leitor Rapid"; fi
find "$(dirname "${SCADA_COMMON}")" -maxdepth 1 -type f -name 'Scada*.dll' -exec cp --update=none {} "${BASE}/.rapid-reader/" \; 2>/dev/null || true
chown -R root:root "${BASE}/.rapid-reader"
chmod -R u=rwX,go=rX "${BASE}/.rapid-reader"

log "INSTALANDO UNIDADES SYSTEMD VERSIONADAS"
for unit in "${BASE}"/infrastructure/systemd/*.service; do install -m 0644 "${unit}" "/etc/systemd/system/$(basename "${unit}")"; done
systemctl daemon-reload

log "EXECUTANDO MIGRAÇÕES/INICIALIZAÇÃO COM SNAPSHOT PRÉVIO"
set -a
# shellcheck disable=SC1090
source "${ENV_FILE}"
set +a
export PYTHONPATH="${BASE}/backend"
if ! "${BASE}/backend/.venv/bin/python" "${BASE}/ops/migrate_db.py"; then
  rollback
  fail "migrações versionadas falharam"
fi
if ! "${BASE}/backend/.venv/bin/python" "${BASE}/ops/ensure_periodic_backup.py"; then
  rollback
  fail "não foi possível garantir backup periódico"
fi
if ! "${BASE}/backend/.venv/bin/python" - <<'PY'
from app import db, domain_store
domain_store.sync_legacy_generators()
with db.connect() as conn:
    quick=[r[0] for r in conn.execute("PRAGMA quick_check")]
    integrity=[r[0] for r in conn.execute("PRAGMA integrity_check")]
    foreign_keys=conn.execute("PRAGMA foreign_key_check").fetchall()
if quick != ["ok"]: raise SystemExit("SQLite quick_check pós-migração falhou: " + "; ".join(quick))
if integrity != ["ok"]: raise SystemExit("SQLite integrity_check pós-migração falhou: " + "; ".join(integrity))
if foreign_keys: raise SystemExit("SQLite foreign_key_check pós-migração falhou: " + repr(foreign_keys[:20]))
from app.main import app
print(app.title, app.version, "backend preflight OK")
PY
then rollback; fail "backend pós-migração falhou"; fi

log "TROCA ATÔMICA DO FRONTEND"
rm -rf "${NEW_OUTPUT}" "${OLD_OUTPUT}"
cp -a "${STAGE}/.output" "${NEW_OUTPUT}"
if ! preserve_previous_frontend_assets "${BASE}/.output" "${NEW_OUTPUT}"; then
  rollback
  fail "falha ao preservar assets da release anterior"
fi
chown -R root:root "${NEW_OUTPUT}"
chmod -R u=rwX,go=rX "${NEW_OUTPUT}"
swap_aside OUTPUT "${BASE}/.output" "${OLD_OUTPUT}"
mv "${NEW_OUTPUT}" "${BASE}/.output"

if [[ "${WEB_TLS_MODE}" == "external_proxy" ]]; then
  log "PROXY EXTERNO — HTTPS NÃO SERÁ ALTERADO"
  echo "RC_WEB_TLS_MODE=external_proxy: certificados, redirect e proxy TLS permanecem sob responsabilidade do Nginx Proxy Manager."
else
  log "APLICANDO HARDENING WEB/HTTPS"
  chmod +x "${BASE}/ops/configure_https.sh"
  if ! RC_HTTPS_SKIP_APP_SMOKE=1 bash "${BASE}/ops/configure_https.sh"; then rollback; fail "não foi possível aplicar HTTPS"; fi
fi
# shellcheck disable=SC1090
source "${ENV_FILE}"
CONTROL_SOCKET="${RC_RAPID_CONTROL_SOCKET:-${CONTROL_SOCKET}}"
WEB_TLS_MODE="${RC_WEB_TLS_MODE:-${WEB_TLS_MODE}}"

log "APLICANDO POLÍTICA DE REDE RAPID SCADA"
RAPID_NETWORK_APPLIED=1  # antes: aplicação parcial também é desfeita (backup feito antes)
if ! bash "${BASE}/ops/configure_rapid_network.sh" --apply; then
  rollback
  fail "não foi possível aplicar política de rede do Rapid SCADA"
fi

log "REINICIANDO SERVIÇOS"
START_SERVICES=(rc-geradores-api rc-geradores-provision rc-geradores-worker rc-geradores-frontend)
if [[ ${BRIDGE_RESTART_NEEDED} -eq 1 ]]; then
  START_SERVICES=(rc-geradores-api rc-geradores-provision rc-geradores-bridge rc-geradores-worker rc-geradores-frontend)
fi
for svc in "${START_SERVICES[@]}"; do
  systemctl restart "${svc}" 2>/dev/null || { rollback; fail "falha ao reiniciar ${svc}"; }
done
sleep 4

log "VALIDAÇÃO DE PRODUÇÃO"
FAIL=0
for svc in "${SERVICES[@]}"; do if systemctl is-active --quiet "${svc}"; then echo "${svc}: OK"; else echo "${svc}: FALHOU"; FAIL=1; fi; done

FRONTEND_HEADERS="/tmp/rc-deploy-${STAMP}-frontend.headers"
FRONTEND_HTML="/tmp/rc-deploy-${STAMP}-frontend.html"
if curl -fsS -D "${FRONTEND_HEADERS}" -o "${FRONTEND_HTML}" http://127.0.0.1:3000/login; then
  if grep -qi '^Cache-Control:.*no-store' "${FRONTEND_HEADERS}"; then
    echo "Frontend HTML no-store: OK"
  else
    echo "Frontend HTML no-store: FALHOU"
    FAIL=1
  fi

  ASSET_LIST="$(
    python3 - "${FRONTEND_HTML}" <<'PY'
import re
import sys

html = open(sys.argv[1], encoding="utf-8").read()
assets = sorted(
    set(
        re.findall(
            r"""(?:src|href)=["'](/assets/[^"'?#]+\.(?:js|css))["']""",
            html,
            flags=re.IGNORECASE,
        )
    )
)
if not assets:
    raise SystemExit("HTML não referencia assets JS/CSS")
print("\n".join(assets))
PY
  )" || {
    echo "Frontend assets: FALHOU ao extrair referências"
    FAIL=1
    ASSET_LIST=""
  }

  if [[ -n "${ASSET_LIST}" ]]; then
    ASSET_FAIL=0
    while IFS= read -r asset; do
      [[ -n "${asset}" ]] || continue
      if ! curl -fsS -o /dev/null "http://127.0.0.1:3000${asset}"; then
        echo "Frontend asset ausente: ${asset}"
        ASSET_FAIL=1
      fi
    done <<<"${ASSET_LIST}"
    if [[ ${ASSET_FAIL} -eq 0 ]]; then
      echo "Frontend assets referenciados: OK"
    else
      echo "Frontend assets referenciados: FALHOU"
      FAIL=1
    fi
  fi
else
  echo "Frontend interno: FALHOU"
  FAIL=1
fi
rm -f "${FRONTEND_HEADERS}" "${FRONTEND_HTML}"

curl -fsS http://127.0.0.1:8090/api/health >/dev/null 2>&1 && echo "API interna: OK" || { echo "API interna: FALHOU"; FAIL=1; }
if [[ "${WEB_TLS_MODE}" == "external_proxy" ]]; then
  echo "HTTPS: delegado ao Nginx Proxy Manager; nenhuma validação/alteração TLS local executada."
else
  nginx -t >/dev/null 2>&1 && echo "Nginx: OK" || { echo "Nginx: FALHOU"; FAIL=1; }
  curl -kfsS https://127.0.0.1/api/health >/dev/null 2>&1 && echo "API HTTPS: OK" || { echo "API HTTPS: FALHOU"; FAIL=1; }
  curl -sSI http://127.0.0.1/api/health 2>/dev/null | grep -qi '^Location: https://' && echo "Redirect HTTP->HTTPS: OK" || { echo "Redirect HTTP->HTTPS: FALHOU"; FAIL=1; }
fi
test -S "${CONTROL_SOCKET}" && echo "Controle socket: OK" || { echo "Controle socket: FALHOU"; FAIL=1; }
CURRENT_HEAD="$(git -c safe.directory="${BASE}" -C "${BASE}" rev-parse HEAD)"
[[ "${CURRENT_HEAD}" == "${COMMIT}" ]] && echo "Git HEAD: OK (${CURRENT_HEAD})" || { echo "Git HEAD: FALHOU"; FAIL=1; }
[[ -z "$(git -c safe.directory="${BASE}" -C "${BASE}" status --porcelain --untracked-files=no)" ]] && echo "Git tracked status: OK" || { echo "Git tracked status: FALHOU"; FAIL=1; }
bash "${BASE}/ops/vm-smoke.sh" && echo "VM smoke: OK" || { echo "VM smoke: FALHOU"; FAIL=1; }

if [[ ${FAIL} -ne 0 ]]; then rollback; exit 1; fi

log "REGISTRANDO RELEASE VALIDADA"
printf '%s\n' "${COMMIT}" >/var/lib/rc-geradores/deployed-commit
chown root:rcgeradores /var/lib/rc-geradores/deployed-commit
chmod 0640 /var/lib/rc-geradores/deployed-commit
[[ "$(cat /var/lib/rc-geradores/deployed-commit)" == "${CURRENT_HEAD}" ]] || { rollback; fail "deployed-commit divergiu do HEAD"; }

# A partir deste ponto a nova release foi integralmente validada.
disarm_rollback_traps
rm -rf "${OLD_OUTPUT:?}" "${OLD_VENV:?}" "${OLD_READER:?}" \
  || echo "AVISO: release instalada, mas sobras ${OLD_OUTPUT}/${OLD_VENV}/${OLD_READER} não foram removidas." >&2

# Também poda os deploy-* antigos de BACKUP_ROOT (antes do M13) até a mesma retenção.
if ! { bash "${BASE}/ops/prune_deploy_backups.sh" "${DEPLOY_BACKUP_ROOT}" "${RC_DEPLOY_BACKUP_RETENTION:-30}" \
       && bash "${BASE}/ops/prune_deploy_backups.sh" "${BACKUP_ROOT}" "${RC_DEPLOY_BACKUP_RETENTION:-30}"; }; then
  echo "AVISO: falha ao aplicar retenção de backups de deploy; release permanece instalada." >&2
fi

log "RELEASE INSTALADA COM SUCESSO"
echo "Commit: ${COMMIT}"
echo "HEAD: ${CURRENT_HEAD}"
echo "HTTPS: $([[ "${WEB_TLS_MODE}" == "external_proxy" ]] && echo 'delegado ao Nginx Proxy Manager' || echo 'gerenciado localmente')"
echo "Backup transacional: ${BACKUP}"