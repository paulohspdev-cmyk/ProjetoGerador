#!/usr/bin/env bash
set -euo pipefail

BASE="/opt/rc-geradores"
REPO="https://github.com/paulohspdev-cmyk/ProjetoGerador.git"
ENV_FILE="/etc/rc-geradores.env"
RAPID_VERSION="6.4.7"
RAPID_URL="https://rapidscada.org/download/rapidscada_${RAPID_VERSION}_linux_en.zip"
TMP="/tmp/rc-geradores-install"
ENABLE_CONTROL=0
SKIP_INITIAL_GENERATOR=0
ADMIN_EMAIL="admin@rcgeradores.local"
ADMIN_NAME="Administrador"
ADMIN_PASSWORD_FILE=""
IG200_TAG="GEN001"
IG200_NAME="Gerador 01"
IG200_SITE="Principal"
IG200_PORT=15001
IG200_UNIT=2
IG200_DEVICE=200
INITIAL_GENERATOR_ID=""
INITIAL_LOCAL_PORT=""
TLS_SELF_SIGNED=0
WEB_TLS_MODE_OVERRIDE=""
EXTERNAL_PROXY_CIDRS_OVERRIDE=""
PUBLIC_BASE_URL_OVERRIDE=""
REAPPLY=0
INSTALLED_MARKER="/var/lib/rc-geradores/deployed-commit"
REAPPLY_BACKUP_ROOT="/var/lib/rc-geradores/reapply-backups"  # root-only (0700 por backup)
REAPPLY_DB_FILE="/var/lib/rc-geradores/rc-geradores.db"

usage() {
  cat <<'EOF'
Uso: sudo bash ops/install.sh [opções]

Opções:
  --enable-control              habilita START/STOP homologado da ComAp InteliGen 200
  --reapply                     reaplica a configuração numa VM JÁ instalada: faz backup do
                                banco/env antes e NÃO atualiza o código (use deploy_release.sh)
  --admin-email EMAIL           e-mail do primeiro administrador
  --admin-name NOME             nome do primeiro administrador
  --admin-password-file ARQ     arquivo chmod 600 com a senha inicial (automação segura)
  --web-tls-mode MODO           managed ou external_proxy
  --external-proxy-cidrs CIDRS   peers do NPM autorizados em 3000/8090
  --public-base-url URL          URL HTTPS pública publicada pelo NPM
  --skip-initial-generator      instala a plataforma sem cadastrar/provisionar gerador
  --ig200-tag TAG               tag do primeiro IG200 (padrão GEN001)
  --ig200-name NOME             nome do primeiro IG200
  --ig200-site SITE             site do primeiro IG200
  --ig200-port PORTA            porta TCP reversa externa (padrão 15001)
  --ig200-unit UNIT             Modbus Unit ID (padrão 2)
  --ig200-device DEVICE         Rapid Device (padrão 200)
  -h, --help                    mostra esta ajuda

Instala em VM Ubuntu limpa:
  Rapid SCADA 6.4.7
  bridge reverse TCP somente leitura para o Rapid
  API FastAPI + frontend TanStack + worker + provisionador privilegiado
  SQLite do produto + login/RBAC + relatórios/backups/notificações
  upstream HTTP para proxy externo por padrão; Nginx local somente em modo managed

Por padrão cadastra e provisiona um ComAp InteliGen 200 com os parâmetros acima.
Use --skip-initial-generator para instalar a plataforma vazia e cadastrar depois pelo painel.

A senha inicial é solicitada no terminal e nunca é persistida em texto claro.
Para automação, --admin-password-file lê a senha de arquivo proprietário chmod 600.
SMTP e WhatsApp permanecem desabilitados até receberem configuração real.
HTTPS é obrigatório na borda. Em RC_WEB_TLS_MODE=external_proxy, o instalador
preserva o proxy externo e não instala/configura Nginx local. No modo managed,
RC_TLS_CERT_FILE/RC_TLS_KEY_FILE podem fornecer certificado real; sem eles, o
instalador cria certificado local autoassinado para bootstrap.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --enable-control) ENABLE_CONTROL=1; shift ;;
    --reapply) REAPPLY=1; shift ;;
    --admin-email) ADMIN_EMAIL="${2:?Informe o e-mail}"; shift 2 ;;
    --admin-name) ADMIN_NAME="${2:?Informe o nome}"; shift 2 ;;
    --admin-password-file) ADMIN_PASSWORD_FILE="${2:?Informe o arquivo}"; shift 2 ;;
    --web-tls-mode) WEB_TLS_MODE_OVERRIDE="${2:?Informe managed ou external_proxy}"; shift 2 ;;
    --external-proxy-cidrs) EXTERNAL_PROXY_CIDRS_OVERRIDE="${2:?Informe o IP/CIDR do NPM}"; shift 2 ;;
    --public-base-url) PUBLIC_BASE_URL_OVERRIDE="${2:?Informe a URL HTTPS pública}"; shift 2 ;;
    --skip-initial-generator) SKIP_INITIAL_GENERATOR=1; shift ;;
    --ig200-tag) IG200_TAG="${2:?Informe a tag}"; shift 2 ;;
    --ig200-name) IG200_NAME="${2:?Informe o nome}"; shift 2 ;;
    --ig200-site) IG200_SITE="${2:?Informe o site}"; shift 2 ;;
    --ig200-port) IG200_PORT="${2:?Informe a porta}"; shift 2 ;;
    --ig200-unit) IG200_UNIT="${2:?Informe o Unit ID}"; shift 2 ;;
    --ig200-device) IG200_DEVICE="${2:?Informe o Rapid Device}"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Opção desconhecida: $1"; usage; exit 2 ;;
  esac
done

if [[ $EUID -ne 0 ]]; then
  echo "Execute como root: sudo bash $0"
  exit 1
fi

# Resolve o modo web ANTES de instalar pacotes. Em instalação limpa, o
# operador pode declarar external_proxy na própria linha de comando e evitar
# que nginx seja sequer instalado/iniciado por engano.
WEB_TLS_MODE="${RC_WEB_TLS_MODE:-external_proxy}"
if [[ -f "$ENV_FILE" ]]; then
  configured_tls_mode="$(sed -n 's/^RC_WEB_TLS_MODE=//p' "$ENV_FILE" | tail -n1 | tr -d '\r' | xargs)"
  [[ -n "$configured_tls_mode" ]] && WEB_TLS_MODE="$configured_tls_mode"
fi
if [[ -n "$WEB_TLS_MODE_OVERRIDE" ]]; then
  WEB_TLS_MODE="$WEB_TLS_MODE_OVERRIDE"
fi
case "$WEB_TLS_MODE" in
  managed|external_proxy) ;;
  *)
    echo "ERRO: --web-tls-mode/RC_WEB_TLS_MODE deve ser managed ou external_proxy" >&2
    exit 2
    ;;
esac

EXTERNAL_PROXY_CIDRS=""
PUBLIC_BASE_URL=""
if [[ -f "$ENV_FILE" ]]; then
  EXTERNAL_PROXY_CIDRS="$(sed -n 's/^RC_EXTERNAL_PROXY_ALLOWED_CIDRS=//p' "$ENV_FILE" | tail -n1 | tr -d '\r' | xargs)"
  PUBLIC_BASE_URL="$(sed -n 's/^RC_PUBLIC_BASE_URL=//p' "$ENV_FILE" | tail -n1 | tr -d '\r' | xargs)"
fi
[[ -n "$EXTERNAL_PROXY_CIDRS_OVERRIDE" ]] && EXTERNAL_PROXY_CIDRS="$EXTERNAL_PROXY_CIDRS_OVERRIDE"
[[ -n "$PUBLIC_BASE_URL_OVERRIDE" ]] && PUBLIC_BASE_URL="$PUBLIC_BASE_URL_OVERRIDE"

if [[ "$WEB_TLS_MODE" == "external_proxy" ]]; then
  [[ -n "$EXTERNAL_PROXY_CIDRS" ]] || {
    echo "ERRO: external_proxy exige --external-proxy-cidrs ou RC_EXTERNAL_PROXY_ALLOWED_CIDRS no env." >&2
    exit 2
  }
  [[ "$PUBLIC_BASE_URL" == https://* ]] || {
    echo "ERRO: external_proxy exige --public-base-url/RC_PUBLIC_BASE_URL com URL https:// real do NPM." >&2
    exit 2
  }
fi

validate_range() {
  local label="$1" value="$2" min="$3" max="$4"
  if [[ ! "$value" =~ ^[0-9]+$ ]] || (( value < min || value > max )); then
    echo "ERRO: $label deve estar entre $min e $max (recebido: $value)" >&2
    exit 2
  fi
}

validate_range "porta IG200" "$IG200_PORT" 1 65535
validate_range "Modbus Unit ID" "$IG200_UNIT" 1 247
validate_range "Rapid Device" "$IG200_DEVICE" 1 2147483647

if [[ -n "$ADMIN_PASSWORD_FILE" ]]; then
  [[ -f "$ADMIN_PASSWORD_FILE" && -r "$ADMIN_PASSWORD_FILE" ]] || {
    echo "ERRO: arquivo de senha não encontrado/legível: $ADMIN_PASSWORD_FILE" >&2
    exit 2
  }
fi

# FAB-0106 A6 (Q01 rev 55/56/57): numa VM já instalada este script fazia git pull da main,
# recriava o venv, migrava e apagava o leitor Rapid com os serviços ativos e SEM backup nem
# rollback. Agora:
# - exige --reapply; código novo só pelo deploy_release.sh (transacional);
# - marcador de instalação sem checkout .git = estado inconsistente: recusa (nunca apaga/clona);
# - --reapply PARA os serviços RC (parada confirmada), faz backup completo (código, banco, env,
#   venv/leitor/frontend, units/drop-ins, rede, web e configuração Rapid) e restaura TUDO se
#   qualquer passo falhar ou o script receber INT/TERM/HUP;
# - o estado é armado ANTES de parar qualquer serviço (rev 57): um sinal na janela entre a
#   parada e a troca do runtime religa o que estava ativo; depois dela, rollback integral;
# - cada passo do rollback é conferido; rollback incompleto sai com código 70 e nunca anuncia
#   sucesso (rev 57);
# - o runtime tem journal de intenção gravado ANTES do 1º mv e o rollback descobre o estado de
#   cada diretório pelo que existe (rev 58): sinal entre o mv e qualquer registro não perde nada.
RC_SERVICES=(rc-geradores-provision rc-geradores-worker rc-geradores-bridge rc-geradores-api rc-geradores-frontend)
RAPID_SERVICES=(scadaagent6 scadaserver6 scadacomm6 scadaweb6)
REAPPLY_MANAGED_PATHS=(
  "$ENV_FILE"
  "$INSTALLED_MARKER"
  /var/lib/rc-geradores/rapid-bindings.json
  /etc/systemd/system/rc-geradores-api.service
  /etc/systemd/system/rc-geradores-api.service.d
  /etc/systemd/system/rc-geradores-frontend.service
  /etc/systemd/system/rc-geradores-frontend.service.d
  /etc/systemd/system/rc-geradores-bridge.service
  /etc/systemd/system/rc-geradores-bridge.service.d
  /etc/systemd/system/rc-geradores-worker.service
  /etc/systemd/system/rc-geradores-worker.service.d
  /etc/systemd/system/rc-geradores-provision.service
  /etc/systemd/system/rc-geradores-provision.service.d
  /etc/systemd/system/rc-geradores-web-firewall.service
  /etc/rc-geradores-web.nft
  /etc/systemd/system/scadaagent6.service.d
  /etc/systemd/system/scadaserver6.service.d
  /etc/systemd/system/scadacomm6.service.d
  /etc/systemd/system/scadaweb6.service.d
  /etc/nginx/sites-available/rc-geradores
  /etc/nginx/sites-enabled
  /etc/ssl/rc-geradores
  /opt/scada/BaseDAT
  /opt/scada/ScadaComm/Config
)
REAPPLY_RUNTIME_DIRS=(backend/.venv .rapid-reader .output)
# "" = nada feito; quiesced = serviços podem estar parados, nada mais mudou;
# active = runtime/configuração podem ter mudado (exige rollback integral).
REAPPLY_STATE=""
REAPPLY_BACKUP=""
REAPPLY_ROLLBACK_FAILED_RC=70

existing_installation() {
  [[ -f "$INSTALLED_MARKER" || -d "$BASE/.git" ]]
}

unit_stopped() {
  # Parada confirmada pelo estado real (não pelo código de saída do stop): só inactive/failed.
  local state
  state="$(systemctl show -p ActiveState --value "$1" 2>/dev/null)" || return 1
  [[ "$state" == "inactive" || "$state" == "failed" ]]
}

stop_units_verified() {
  local unit
  systemctl stop "$@" 2>/dev/null || true
  for unit in "$@"; do
    unit_stopped "$unit" || { echo "ERRO: $unit não parou." >&2; return 1; }
  done
}

restart_previously_active() {
  # Religa o que estava ativo antes da reaplicação; falha em qualquer um = retorno != 0.
  local svc failed=0
  [[ -f "$REAPPLY_BACKUP/active-services.txt" ]] || return 0
  systemctl daemon-reload 2>/dev/null || { echo "ERRO: daemon-reload falhou." >&2; failed=1; }
  while IFS= read -r svc; do
    [[ -n "$svc" ]] || continue
    if ! systemctl restart "$svc" 2>/dev/null; then
      echo "ERRO: $svc não religou." >&2
      failed=1
    fi
  done <"$REAPPLY_BACKUP/active-services.txt"
  return "$failed"
}

reapply_prepare() {
  local svc path rel dir
  local -a existing=()
  REAPPLY_BACKUP="${REAPPLY_BACKUP_ROOT:?}/reapply-$(date +%Y%m%d-%H%M%S)"
  mkdir -p "$REAPPLY_BACKUP" && chmod 0700 "$REAPPLY_BACKUP" || return 5
  # A lista completa do que estava ativo vem ANTES de armar o estado e de parar qualquer coisa.
  : >"$REAPPLY_BACKUP/active-services.tmp"
  for svc in "${RC_SERVICES[@]}" "${RAPID_SERVICES[@]}"; do
    if systemctl is-active --quiet "$svc" 2>/dev/null; then
      echo "$svc" >>"$REAPPLY_BACKUP/active-services.tmp"
    fi
  done
  mv "$REAPPLY_BACKUP/active-services.tmp" "$REAPPLY_BACKUP/active-services.txt" || return 5
  REAPPLY_STATE="quiesced"  # a partir daqui qualquer saída religa os serviços
  # 1) Quiescência: nada grava no banco nem lê o venv/leitor durante a troca.
  if ! stop_units_verified "${RC_SERVICES[@]}"; then
    echo "ERRO: serviços RC não pararam; reaplicação abortada sem alterar nada." >&2
    return 7
  fi
  # 2) Banco (API de backup do SQLite, já sem escritores), marcador e commit.
  if [[ ! -f "$REAPPLY_DB_FILE" ]]; then
    : >"$REAPPLY_BACKUP/db-absent" || return 5  # o rollback remove um banco criado pela reaplicação
  else
    if ! python3 - "$REAPPLY_DB_FILE" "$REAPPLY_BACKUP/product-db-before.sqlite3" <<'PY'
import sqlite3, sys
src, dst = sys.argv[1:3]
a = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
b = sqlite3.connect(dst)
try:
    a.backup(b)
finally:
    b.close()
    a.close()
c = sqlite3.connect(f"file:{dst}?mode=ro", uri=True)
try:
    rows = [r[0] for r in c.execute("PRAGMA quick_check")]
finally:
    c.close()
if rows != ["ok"]:
    raise SystemExit("snapshot SQLite da reaplicação inválido: " + "; ".join(rows))
PY
    then
      echo "ERRO: snapshot do banco falhou; reaplicação abortada sem alterar nada." >&2
      return 5
    fi
  fi
  if ! git -c safe.directory="$BASE" -C "$BASE" rev-parse HEAD >"$REAPPLY_BACKUP/git-head" 2>/dev/null; then
    echo "ERRO: commit atual ilegível; reaplicação abortada sem alterar nada." >&2
    return 5
  fi
  # 3) Código (como o deploy: sem .git e sem os diretórios de runtime, salvos à parte).
  tar --exclude='./.git' --exclude='./node_modules' --exclude='./.output*' \
    --exclude='./backend/.venv*' --exclude='./.rapid-reader*' \
    -C "$BASE" -czf "$REAPPLY_BACKUP/source-before.tgz" . || return 5
  # 4) Configuração de sistema e Rapid (env incluso): só o que existe; o que não existia será
  #    removido no rollback.
  : >"$REAPPLY_BACKUP/managed-existing.txt"
  for path in "${REAPPLY_MANAGED_PATHS[@]}"; do
    if [[ -e "$path" || -L "$path" ]]; then
      existing+=("${path#/}")
      echo "$path" >>"$REAPPLY_BACKUP/managed-existing.txt"
    fi
  done
  if (( ${#existing[@]} )); then
    tar -C / -czf "$REAPPLY_BACKUP/managed-before.tgz" "${existing[@]}" || return 5
  fi
  # 5) Runtime: venv, leitor e frontend saem do lugar (o rollback os devolve intactos).
  #    Journal de intenção: quais existiam, gravado (atômico) ANTES de armar e do 1º mv. O rollback
  #    não depende de registro depois do mv: <dir>.before-reapply presente = movido.
  : >"$REAPPLY_BACKUP/runtime-existing.tmp" || return 5
  for rel in "${REAPPLY_RUNTIME_DIRS[@]}"; do
    if [[ -e "${BASE:?}/${rel:?}" ]]; then echo "$rel" >>"$REAPPLY_BACKUP/runtime-existing.tmp" || return 5; fi
  done
  mv "$REAPPLY_BACKUP/runtime-existing.tmp" "$REAPPLY_BACKUP/runtime-existing.txt" || return 5
  REAPPLY_STATE="active"  # antes do 1º mv: daqui em diante qualquer saída restaura tudo
  while IFS= read -r rel; do
    dir="${BASE:?}/${rel:?}"
    mv "$dir" "$dir.before-reapply" || return 5
  done <"$REAPPLY_BACKUP/runtime-existing.txt"
  echo "Reaplicação: serviços parados; backup completo em $REAPPLY_BACKUP"
}

reapply_rollback() {
  # Devolve 0 só se TODOS os passos deram certo; caso contrário lista as falhas e devolve != 0.
  local rel path head db_ok=1
  local -a failed=()
  trap '' INT TERM HUP  # um segundo sinal não interrompe o rollback
  set +e
  REAPPLY_STATE=""
  echo; echo "========================================="; echo " FALHA NA REAPLICAÇÃO - ROLLBACK INTEGRAL"; echo "========================================="
  if ! stop_units_verified "${RC_SERVICES[@]}"; then
    db_ok=0
    failed+=("serviços RC não pararam")
  fi
  # Runtime: o estado de cada diretório é descoberto pelo que existe (rev 58).
  if [[ -f "$REAPPLY_BACKUP/runtime-existing.txt" ]]; then
    for rel in "${REAPPLY_RUNTIME_DIRS[@]}"; do
      dir="${BASE:?}/${rel:?}"
      if [[ -e "$dir.before-reapply" ]]; then
        { rm -rf "${dir:?}" && mv "$dir.before-reapply" "$dir"; } \
          || failed+=("runtime $rel não restaurado (cópia em $dir.before-reapply)")
      elif grep -Fxq "$rel" "$REAPPLY_BACKUP/runtime-existing.txt"; then
        [[ -e "$dir" ]] || failed+=("runtime $rel ausente (não estava movido)")  # mv não aconteceu
      else
        rm -rf "${dir:?}" || failed+=("remoção do runtime novo $rel")
      fi
    done
  else
    failed+=("journal do runtime ausente; runtime não verificado")
  fi
  head="$(cat "$REAPPLY_BACKUP/git-head" 2>/dev/null)"
  if [[ -z "$head" ]] \
    || ! git -c safe.directory="$BASE" -C "$BASE" checkout --detach "$head" >/dev/null 2>&1 \
    || ! git -c safe.directory="$BASE" -C "$BASE" reset --hard "$head" >/dev/null 2>&1; then
    failed+=("checkout do commit ${head:-desconhecido}")
  fi
  if ! tar -C "$BASE" -xzf "$REAPPLY_BACKUP/source-before.tgz"; then
    failed+=("código (source-before.tgz)")
  fi
  # Configuração: só remove o que existe agora se o backup for legível (senão nada é apagado).
  if [[ -s "$REAPPLY_BACKUP/managed-existing.txt" ]] \
    && ! tar -tzf "$REAPPLY_BACKUP/managed-before.tgz" >/dev/null 2>&1; then
    failed+=("configuração: managed-before.tgz ilegível; nada removido")
  elif [[ ! -f "$REAPPLY_BACKUP/managed-existing.txt" ]]; then
    failed+=("configuração: lista managed-existing.txt ausente; nada removido")
  else
    for path in "${REAPPLY_MANAGED_PATHS[@]}"; do
      [[ "$path" == /?*/?* ]] || continue  # nunca um diretório de topo
      rm -rf "${path:?}" || failed+=("remoção de $path")
    done
    if [[ -f "$REAPPLY_BACKUP/managed-before.tgz" ]]; then
      tar -C / -xzf "$REAPPLY_BACKUP/managed-before.tgz" || failed+=("configuração (managed-before.tgz)")
    fi
  fi
  if [[ -f "$REAPPLY_BACKUP/product-db-before.sqlite3" ]]; then
    if (( db_ok )); then
      if python3 - "$REAPPLY_BACKUP/product-db-before.sqlite3" "$REAPPLY_DB_FILE" <<'PY'
import os, shutil, sqlite3, sys
src, dst = sys.argv[1:3]
tmp = dst + ".rollback.tmp"
shutil.copy2(src, tmp)
c = sqlite3.connect(f"file:{tmp}?mode=ro", uri=True)
try:
    ok = [r[0] for r in c.execute("PRAGMA integrity_check")] == ["ok"]
finally:
    c.close()
if not ok:
    raise SystemExit("snapshot de rollback SQLite inválido")
for suffix in ("-wal", "-shm"):
    try:
        os.unlink(dst + suffix)
    except FileNotFoundError:
        pass
os.replace(tmp, dst)
PY
      then
        # rev 58: dono/modo errados = API/worker sem acesso ao banco restaurado; é falha.
        if ! chown rcgeradores:rcgeradores "$REAPPLY_DB_FILE" || ! chmod 0640 "$REAPPLY_DB_FILE"; then
          failed+=("permissões do banco restaurado (chown/chmod)")
        fi
      else
        failed+=("banco (snapshot em $REAPPLY_BACKUP)")
      fi
    else
      failed+=("banco NÃO restaurado: serviços ativos (snapshot em $REAPPLY_BACKUP)")
    fi
  elif [[ -f "$REAPPLY_BACKUP/db-absent" ]]; then
    if (( db_ok )); then
      rm -f "${REAPPLY_DB_FILE:?}" "${REAPPLY_DB_FILE:?}-wal" "${REAPPLY_DB_FILE:?}-shm" \
        || failed+=("remoção do banco criado pela reaplicação")
    else
      failed+=("banco criado pela reaplicação NÃO removido: serviços ativos")
    fi
  else
    failed+=("estado anterior do banco desconhecido (sem snapshot nem db-absent)")
  fi
  restart_previously_active || failed+=("religar serviços")
  if (( ${#failed[@]} )); then
    echo "ERRO: ROLLBACK INCOMPLETO; intervenção manual necessária. Backup em $REAPPLY_BACKUP." >&2
    printf '  - falhou: %s\n' "${failed[@]}" >&2
    return 1
  fi
  echo "Rollback da reaplicação concluído; backup preservado em $REAPPLY_BACKUP."
}

reapply_on_exit() {
  local rc=$?
  trap '' INT TERM HUP  # nada interrompe o tratamento de saída
  # O sinal pode chegar durante um comando com saída redirecionada (ex.: "systemctl stop ...
  # 2>/dev/null"); o rollback e seus erros sempre vão para a saída original do script.
  # (exec fora de grupo/redirecionamento: dentro de "{ ...; } 2>/dev/null" o bash desfaria a troca)
  if { true >&8 && true >&9; } 2>/dev/null; then exec 1>&8 2>&9; fi
  case "$REAPPLY_STATE" in
    active)
      if reapply_rollback; then
        (( rc == 0 )) && rc=1
      else
        rc=$REAPPLY_ROLLBACK_FAILED_RC
      fi
      ;;
    quiesced)
      # Saída (erro ou sinal) depois de parar serviços e antes de trocar o runtime: nada mais
      # mudou; só religa o que estava ativo.
      trap '' INT TERM HUP
      REAPPLY_STATE=""
      echo "Reaplicação interrompida antes de alterar o runtime; religando serviços." >&2
      if restart_previously_active; then
        (( rc == 0 )) && rc=1
      else
        echo "ERRO: serviços não religaram; intervenção manual necessária." >&2
        rc=$REAPPLY_ROLLBACK_FAILED_RC
      fi
      ;;
  esac
  exit "$rc"
}

reapply_finish() {
  local rel
  REAPPLY_STATE=""
  trap - INT TERM HUP
  echo "Reaplicação validada; backup em $REAPPLY_BACKUP"
  for rel in "${REAPPLY_RUNTIME_DIRS[@]}"; do
    if [[ -e "${BASE:?}/${rel:?}.before-reapply" ]]; then
      rm -rf "${BASE:?}/${rel:?}.before-reapply" \
        || echo "AVISO: sobra ${BASE}/${rel}.before-reapply não removida; remova manualmente." >&2
    fi
  done
}

guard_existing_installation() {
  existing_installation || return 0
  if [[ "$REAPPLY" -ne 1 ]]; then
    echo "ERRO: RC Geradores já instalado em $BASE." >&2
    echo "  Atualizar código: sudo bash $BASE/ops/deploy_release.sh <ref> (transacional, com rollback)." >&2
    echo "  Reaplicar configuração (ex.: --enable-control): repita o comando com --reapply." >&2
    return 4
  fi
  if [[ ! -d "$BASE/.git" ]]; then
    echo "ERRO: marcador de instalação presente mas $BASE não é um checkout git." >&2
    echo "  Estado inconsistente: nada foi alterado; exige intervenção manual." >&2
    return 6
  fi
  local rel
  for rel in "${REAPPLY_RUNTIME_DIRS[@]}"; do
    if [[ -e "${BASE:?}/${rel:?}.before-reapply" ]]; then
      echo "ERRO: sobra de reaplicação anterior: ${BASE}/${rel}.before-reapply." >&2
      echo "  Estado inconsistente: nada foi alterado; exige intervenção manual." >&2
      return 6
    fi
  done
  # Traps armados ANTES de parar qualquer serviço; o que fazer na saída depende de REAPPLY_STATE.
  exec 8>&1 9>&2  # saída original, restaurada em reapply_on_exit
  trap reapply_on_exit EXIT
  trap 'exit 130' INT
  trap 'exit 143' TERM
  trap 'exit 129' HUP
  reapply_prepare  # falha -> exit com o código; o EXIT religa (quiesced) ou restaura (active)
}

guard_existing_installation || exit $?

export DEBIAN_FRONTEND=noninteractive
VM_IP="$(hostname -I 2>/dev/null | awk '{print $1}')"

echo "============================================================"
echo " RC GERADORES - INSTALAÇÃO LIMPA DE PRODUÇÃO"
echo "============================================================"
echo "Rapid SCADA -> API -> painel; bridge apenas para reverse TCP"
echo

echo "[1/15] Dependências do sistema..."
apt-get update
SYSTEM_PACKAGES=(
  git curl ca-certificates unzip jq openssl sudo iproute2 nftables
  python3 python3-venv python3-pip build-essential
)
if [[ "$WEB_TLS_MODE" != "external_proxy" ]]; then
  SYSTEM_PACKAGES+=(nginx)
fi
apt-get install -y "${SYSTEM_PACKAGES[@]}"

NODE_MAJOR=0
if command -v node >/dev/null 2>&1; then
  NODE_MAJOR="$(node -p 'Number(process.versions.node.split(".")[0])' 2>/dev/null || echo 0)"
fi
if (( NODE_MAJOR < 22 )); then
  curl -fsSL https://deb.nodesource.com/setup_22.x -o /tmp/nodesource_setup.sh
  bash /tmp/nodesource_setup.sh
  apt-get install -y nodejs
fi

DOTNET8_SDK=0
DOTNET8_RUNTIME=0
if command -v dotnet >/dev/null 2>&1; then
  dotnet --list-sdks 2>/dev/null | grep -q '^8\.' && DOTNET8_SDK=1 || true
  dotnet --list-runtimes 2>/dev/null | grep -q '^Microsoft.NETCore.App 8\.' && DOTNET8_RUNTIME=1 || true
fi
if (( DOTNET8_SDK == 0 || DOTNET8_RUNTIME == 0 )); then
  if ! apt-get install -y dotnet-sdk-8.0; then
    . /etc/os-release
    curl -fsSL "https://packages.microsoft.com/config/ubuntu/${VERSION_ID}/packages-microsoft-prod.deb" \
      -o /tmp/packages-microsoft-prod.deb
    dpkg -i /tmp/packages-microsoft-prod.deb
    apt-get update
    apt-get install -y dotnet-sdk-8.0
  fi
fi

node --version
npm --version
dotnet --version
python3 --version

dotnet --list-sdks | grep -q '^8\.' || { echo "ERRO: .NET SDK 8 não ficou disponível." >&2; exit 3; }
dotnet --list-runtimes | grep -q '^Microsoft.NETCore.App 8\.' || { echo "ERRO: .NET Runtime 8 não ficou disponível." >&2; exit 3; }

echo "[2/15] Instalando/validando Rapid SCADA ${RAPID_VERSION}..."
if [[ ! -f /opt/scada/ScadaComm/Config/ScadaCommConfig.xml || ! -f /opt/scada/BaseDAT/cnl.dat ]]; then
  rm -rf "$TMP"
  mkdir -p "$TMP/pkg"
  curl -fL "$RAPID_URL" -o "$TMP/rapidscada.zip"
  unzip -tq "$TMP/rapidscada.zip"
  unzip -q "$TMP/rapidscada.zip" -d "$TMP/pkg"
  DEB="$(find "$TMP/pkg" -type f -name 'rapidscada_*_all.deb' | head -n1 || true)"
  if [[ -n "$DEB" ]]; then
    dpkg -i "$DEB" || { apt-get -f install -y; dpkg -i "$DEB"; }
  else
    SCADA_DIR="$(find "$TMP/pkg" -type d -name scada | head -n1 || true)"
    DAEMONS_DIR="$(find "$TMP/pkg" -type d -name daemons | head -n1 || true)"
    [[ -n "$SCADA_DIR" && -n "$DAEMONS_DIR" ]] || {
      echo "ERRO: pacote Rapid SCADA com estrutura inesperada."
      exit 3
    }
    mkdir -p /opt/scada
    cp -a "$SCADA_DIR"/. /opt/scada/
    chmod +x /opt/scada/make_executable.sh
    /opt/scada/make_executable.sh
    cp -a "$DAEMONS_DIR"/. /etc/systemd/system/
  fi
else
  echo "Rapid SCADA já encontrado; preservando a instalação."
fi

for file in \
  /opt/scada/ScadaComm/Config/ScadaCommConfig.xml \
  /opt/scada/BaseDAT/commline.dat \
  /opt/scada/BaseDAT/device.dat \
  /opt/scada/BaseDAT/cnl.dat; do
  [[ -f "$file" ]] || { echo "ERRO: Rapid SCADA incompleto: $file"; exit 3; }
done
systemctl daemon-reload

echo "[3/15] Baixando/atualizando ProjetoGerador..."
if [[ -d "$BASE/.git" ]]; then
  # Só chega aqui com --reapply (guard_existing_installation): nunca puxa código novo.
  echo "Reaplicação: mantendo o commit implantado $(git -C "$BASE" rev-parse --short HEAD)."
  echo "Código novo só pelo deploy_release.sh."
elif [[ "$REAPPLY" -eq 1 || -f "$INSTALLED_MARKER" ]]; then
  echo "ERRO: reaplicação sem checkout em $BASE; nada será apagado nem clonado." >&2
  exit 6
else
  rm -rf "$BASE"
  git clone --branch main --single-branch "$REPO" "$BASE"
fi

test -f "$BASE/package.json"
test -f "$BASE/backend/requirements.txt"
test -f "$BASE/controllers/production/comap/inteligen-200/manifest.json"

if ! id rcgeradores >/dev/null 2>&1; then
  useradd --system --home "$BASE" --shell /usr/sbin/nologin rcgeradores
fi
# O backup completo roda sem privilégio como rcgeradores. As tabelas BaseDAT
# alteradas pelo provisionador permanecem root-owned, mas o grupo do serviço
# recebe somente leitura; rapid_dat.py preserva esses metadados em cada replace.
for file in \
  /opt/scada/BaseDAT/commline.dat \
  /opt/scada/BaseDAT/device.dat \
  /opt/scada/BaseDAT/cnl.dat; do
  chgrp rcgeradores "$file"
  chmod 0640 "$file"
done
install -d -m 0750 -o rcgeradores -g rcgeradores \
  /var/lib/rc-geradores \
  /var/lib/rc-geradores/backups \
  /var/lib/rc-geradores/reports \
  /var/lib/rc-geradores/rapid-provision \
  /var/log/rc-geradores
install -d -m 0770 -o root -g rcgeradores /run/rc-geradores

chmod +x \
  "$BASE/ops/install.sh" "$BASE/ops/status.sh" "$BASE/ops/vm-smoke.sh" \
  "$BASE/ops/configure_external_proxy_network.sh" \
  "$BASE/ops/bootstrap_admin.py" "$BASE/controllers/tools/bootstrap_ig200.py" \
  "$BASE/rapid/provisioning/provision_ig200.sh" \
  "$BASE/rapid/provisioning/provision_generator.py" \
  "$BASE/rapid/provisioning/rapid_dat.py"

echo "[4/15] Configuração do ambiente..."
if [[ ! -f "$ENV_FILE" ]]; then
  cp "$BASE/infrastructure/env/rc-geradores.env.example" "$ENV_FILE"
fi

set_env() {
  local key="$1" value="$2"
  if grep -q "^${key}=" "$ENV_FILE"; then
    sed -i "s|^${key}=.*|${key}=${value}|" "$ENV_FILE"
  else
    printf '%s=%s\n' "$key" "$value" >>"$ENV_FILE"
  fi
}

set_env RC_PROJECT_ROOT "$BASE"
set_env RC_ADMIN_NAME "$ADMIN_NAME"
set_env RC_ADMIN_EMAIL "$ADMIN_EMAIL"
set_env RC_ADMIN_PASSWORD ""
set_env RC_ENABLE_IG200_CONTROL "$ENABLE_CONTROL"
set_env RC_RAPID_BINDINGS "/var/lib/rc-geradores/rapid-bindings.json"
set_env RC_PROVISION_SOCKET "/run/rc-geradores/provision.sock"
set_env RC_AUTH_COOKIE_SECURE "1"
set_env RC_WEB_TLS_MODE "$WEB_TLS_MODE"
if [[ "$WEB_TLS_MODE" == "external_proxy" ]]; then
  set_env RC_EXTERNAL_PROXY_ALLOWED_CIDRS "$EXTERNAL_PROXY_CIDRS"
  set_env RC_TRUSTED_PROXY_CIDRS "$EXTERNAL_PROXY_CIDRS"
  set_env RC_PUBLIC_BASE_URL "$PUBLIC_BASE_URL"
  set_env RC_CORS_ORIGINS "$PUBLIC_BASE_URL"
elif [[ -n "$VM_IP" ]]; then
  if ! grep -Eq '^RC_CORS_ORIGINS=.+$' "$ENV_FILE"; then
    set_env RC_CORS_ORIGINS "https://localhost,https://127.0.0.1,https://${VM_IP}"
  fi
  if ! grep -Eq '^RC_PUBLIC_BASE_URL=.+$' "$ENV_FILE"; then
    set_env RC_PUBLIC_BASE_URL "https://${VM_IP}"
  fi
fi
chmod 640 "$ENV_FILE"
chown root:rcgeradores "$ENV_FILE"

set -a
# shellcheck disable=SC1090
source "$ENV_FILE"
set +a
WEB_TLS_MODE="${RC_WEB_TLS_MODE:-$WEB_TLS_MODE}"
RAPID_LOCAL_OFFSET="${RC_RAPID_LOCAL_OFFSET:-10000}"
validate_range "RC_RAPID_LOCAL_OFFSET" "$RAPID_LOCAL_OFFSET" 1 65534
if (( SKIP_INITIAL_GENERATOR == 0 && IG200_PORT + RAPID_LOCAL_OFFSET > 65535 )); then
  echo "ERRO: porta IG200 + RC_RAPID_LOCAL_OFFSET excede 65535." >&2
  exit 2
fi

echo "[5/15] Backend, migrations e banco do produto..."
python3 -m venv "$BASE/backend/.venv"
"$BASE/backend/.venv/bin/pip" install --upgrade pip
"$BASE/backend/.venv/bin/pip" install -r "$BASE/backend/requirements.txt"

export PYTHONPATH="$BASE/backend"
"$BASE/backend/.venv/bin/python" - <<'PY'
from app import db, ops_store, platform_store, transport_store
from app.migrations import run_migrations
db.init_db()
ops_store.init_ops_db()
platform_store.init_platform_db()
transport_store.init_transport_db()
version = run_migrations()
print(f"Banco/migrations RC Geradores: schema v{version} OK")
PY

echo
echo "Primeiro acesso ao RC Geradores"
ADMIN_ARGS=(--name "$ADMIN_NAME" --email "$ADMIN_EMAIL")
if [[ -n "$ADMIN_PASSWORD_FILE" ]]; then
  ADMIN_ARGS+=(--password-file "$ADMIN_PASSWORD_FILE")
fi
"$BASE/backend/.venv/bin/python" "$BASE/ops/bootstrap_admin.py" "${ADMIN_ARGS[@]}"

if (( SKIP_INITIAL_GENERATOR == 0 )); then
  "$BASE/backend/.venv/bin/python" "$BASE/controllers/tools/bootstrap_ig200.py" \
    --tag "$IG200_TAG" --name "$IG200_NAME" --site "$IG200_SITE" \
    --port "$IG200_PORT" --unit "$IG200_UNIT" --rapid-device "$IG200_DEVICE"

  read -r INITIAL_GENERATOR_ID IG200_TAG IG200_PORT IG200_UNIT IG200_DEVICE < <(
    "$BASE/backend/.venv/bin/python" - "$IG200_TAG" <<'PY'
import sys
from app import db
g = db.get_generator(sys.argv[1])
if not g:
    raise SystemExit(f"gerador {sys.argv[1]} não encontrado após bootstrap")
print(g['id'], g['tag'], g['listen_port'], g['modbus_unit'], g.get('rapid_device_num') or 0)
PY
  )
  INITIAL_LOCAL_PORT=$((IG200_PORT + RAPID_LOCAL_OFFSET))
fi

echo "[6/15] Provisionamento industrial inicial..."
if (( SKIP_INITIAL_GENERATOR == 0 )); then
  "$BASE/backend/.venv/bin/python" "$BASE/rapid/provisioning/provision_generator.py" \
    "$INITIAL_GENERATOR_ID" --no-restart
else
  echo "Plataforma vazia solicitada; nenhum gerador foi provisionado no Rapid SCADA."
fi
chown -R rcgeradores:rcgeradores /var/lib/rc-geradores /var/log/rc-geradores

echo "[7/15] Compilando leitor oficial do Rapid SCADA Server..."
SCADA_COMMON="$(find /opt/scada -type f -name ScadaCommon.dll -print -quit 2>/dev/null || true)"
[[ -n "$SCADA_COMMON" && -f "$SCADA_COMMON" ]] || {
  echo "ERRO: ScadaCommon.dll não encontrado."
  exit 4
}
OUT="$BASE/.rapid-reader"
rm -rf "$OUT"
mkdir -p "$OUT"
dotnet build "$BASE/rapid/reader/RcRapidReader.csproj" \
  -c Release -o "$OUT" -p:ScadaCommonPath="$SCADA_COMMON" --nologo
SCADA_DLL_DIR="$(dirname "$SCADA_COMMON")"
find "$SCADA_DLL_DIR" -maxdepth 1 -type f -name 'Scada*.dll' \
  -exec cp --update=none {} "$OUT/" \; 2>/dev/null || true
chown -R root:root "$OUT"
chmod -R u=rwX,go=rX "$OUT"

echo "[8/15] Compilando frontend para Linux/Node..."
cd "$BASE"
# /etc/rc-geradores.env define NODE_ENV=production para o runtime. O npm,
# nesse modo, omite devDependencies por padrão; porém Vite, TypeScript e o
# adaptador de configuração são necessários durante a compilação.
npm ci --include=dev
NITRO_PRESET=node-server npm run build
test -f "$BASE/.output/server/index.mjs"
chown -R root:root "$BASE/.output"
chmod -R u=rwX,go=rX "$BASE/.output"
# Depois do build, mantenha somente dependências de runtime na VM.
npm prune --omit=dev

echo "[9/15] Instalando serviços systemd RC..."
for unit in \
  rc-geradores-api.service \
  rc-geradores-frontend.service \
  rc-geradores-bridge.service \
  rc-geradores-worker.service \
  rc-geradores-provision.service; do
  cp "$BASE/infrastructure/systemd/$unit" "/etc/systemd/system/$unit"
done
systemctl daemon-reload

# A bridge sobe antes do Communicator. Quando existem bindings reverse_tcp,
# isso garante que as portas locais já estejam disponíveis no primeiro polling.
systemctl enable rc-geradores-bridge.service >/dev/null
systemctl restart rc-geradores-bridge.service

for svc in scadaagent6.service scadaserver6.service scadacomm6.service scadaweb6.service; do
  if systemctl list-unit-files "$svc" --no-legend 2>/dev/null | grep -q "$svc"; then
    systemctl enable "$svc" >/dev/null || true
  fi
done
systemctl restart scadaagent6.service 2>/dev/null || true
systemctl restart scadaserver6.service
sleep 2
systemctl restart scadacomm6.service
systemctl restart scadaweb6.service 2>/dev/null || true

if [[ -n "${RC_RAPID_ADMIN_ALLOWED_CIDRS:-}" ]]; then
  bash "$BASE/ops/configure_rapid_network.sh" --apply
else
  echo "AVISO: RC_RAPID_ADMIN_ALLOWED_CIDRS não configurado; portas nativas do Rapid permanecem sem filtro systemd."
fi

# Provisionador é root restrito por socket; API e worker continuam sem root.
systemctl enable rc-geradores-provision.service rc-geradores-api.service \
  rc-geradores-worker.service rc-geradores-frontend.service >/dev/null
systemctl restart rc-geradores-provision.service
systemctl restart rc-geradores-api.service
"${BASE}/backend/.venv/bin/python" "${BASE}/ops/ensure_periodic_backup.py"
systemctl restart rc-geradores-worker.service
systemctl restart rc-geradores-frontend.service

echo "[10/15] Configurando camada web..."
if [[ "$WEB_TLS_MODE" == "external_proxy" ]]; then
  echo "TLS/HTTPS delegado ao proxy externo; preparando upstreams diretos protegidos por nftables."
  bash "$BASE/ops/configure_external_proxy_network.sh" --apply
else
  TLS_DIR="/etc/ssl/rc-geradores"
  TLS_CERT="$TLS_DIR/fullchain.pem"
  TLS_KEY="$TLS_DIR/privkey.pem"
  install -d -m 0755 -o root -g root "$TLS_DIR"

  if [[ -n "${RC_TLS_CERT_FILE:-}" || -n "${RC_TLS_KEY_FILE:-}" ]]; then
    [[ -n "${RC_TLS_CERT_FILE:-}" && -n "${RC_TLS_KEY_FILE:-}" ]] || {
      echo "ERRO: configure RC_TLS_CERT_FILE e RC_TLS_KEY_FILE juntos." >&2
      exit 5
    }
    [[ -f "$RC_TLS_CERT_FILE" && -f "$RC_TLS_KEY_FILE" ]] || {
      echo "ERRO: certificado/chave TLS configurados não existem." >&2
      exit 5
    }
    install -m 0644 -o root -g root "$RC_TLS_CERT_FILE" "$TLS_CERT"
    install -m 0600 -o root -g root "$RC_TLS_KEY_FILE" "$TLS_KEY"
  elif [[ ! -s "$TLS_CERT" || ! -s "$TLS_KEY" ]]; then
    TLS_SELF_SIGNED=1
    TLS_NAME="${VM_IP:-rc-geradores.local}"
    if [[ "$TLS_NAME" =~ ^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
      TLS_SAN="IP:${TLS_NAME},DNS:rc-geradores.local"
    else
      TLS_SAN="DNS:${TLS_NAME},DNS:rc-geradores.local"
    fi
    openssl req -x509 -nodes -newkey rsa:3072 -sha256 -days 825 \
      -keyout "$TLS_KEY" -out "$TLS_CERT" \
      -subj "/CN=${TLS_NAME}" -addext "subjectAltName=${TLS_SAN}"
    chmod 0600 "$TLS_KEY"
    chmod 0644 "$TLS_CERT"
  fi

  openssl x509 -in "$TLS_CERT" -noout -subject -dates
  openssl pkey -in "$TLS_KEY" -noout -check >/dev/null
  cp "$BASE/infrastructure/nginx/rc-geradores.conf" /etc/nginx/sites-available/rc-geradores
  ln -sfn /etc/nginx/sites-available/rc-geradores /etc/nginx/sites-enabled/rc-geradores
  rm -f /etc/nginx/sites-enabled/default /etc/nginx/sites-enabled/rc-scada
  nginx -t
  systemctl enable nginx >/dev/null
  systemctl restart nginx
fi
echo "[11/15] Validando API, frontend e camada web..."
for _ in $(seq 1 30); do
  curl -fsS http://127.0.0.1:8090/api/health >/tmp/rc-health.json 2>/dev/null && break
  sleep 1
done
curl -fsS http://127.0.0.1:8090/api/health | jq .
curl -fsS http://127.0.0.1:3000/ >/dev/null
if [[ "$WEB_TLS_MODE" == "external_proxy" ]]; then
  bash "$BASE/ops/configure_external_proxy_network.sh" --check-runtime
  echo "HTTPS externo pertence ao NPM; upstreams diretos e firewall local estão OK."
else
  curl -kfsS https://127.0.0.1/api/health | jq .
fi

echo "[12/15] Validando serviços e sockets..."
INSTALL_SERVICES=(
  rc-geradores-bridge
  rc-geradores-provision
  rc-geradores-api
  rc-geradores-worker
  rc-geradores-frontend
  scadaserver6
  scadacomm6
)
if [[ "$WEB_TLS_MODE" != "external_proxy" ]]; then
  INSTALL_SERVICES+=(nginx)
fi
for svc in "${INSTALL_SERVICES[@]}"; do
  if ! systemctl is-active --quiet "$svc"; then
    echo "ERRO: serviço $svc não está ativo."
    systemctl --no-pager --full status "$svc" || true
    exit 5
  fi
done
[[ -S /run/rc-geradores/control.sock ]] || {
  echo "ERRO: socket de controle local não foi criado."
  exit 5
}
[[ -S /run/rc-geradores/provision.sock ]] || {
  echo "ERRO: socket do provisionador não foi criado."
  exit 5
}

echo "[13/15] Validando BaseDAT e runtime bindings..."
python3 "$BASE/rapid/provisioning/rapid_dat.py" check \
  /opt/scada/BaseDAT/commline.dat \
  /opt/scada/BaseDAT/device.dat \
  /opt/scada/BaseDAT/cnl.dat

if (( SKIP_INITIAL_GENERATOR == 0 )); then
  test -s "${RC_RAPID_BINDINGS:-/var/lib/rc-geradores/rapid-bindings.json}"
  BINDING_JSON="$(jq -c --arg id "$INITIAL_GENERATOR_ID" 'map(select(.generator_id == $id)) | if length == 1 then .[0] else empty end' "${RC_RAPID_BINDINGS:-/var/lib/rc-geradores/rapid-bindings.json}")"
  [[ -n "$BINDING_JSON" ]] || { echo "ERRO: binding do $IG200_TAG não encontrado." >&2; exit 5; }
  RAPID_LINE="$(jq -r '.rapid_line_num' <<<"$BINDING_JSON")"
  RAPID_DEVICE="$(jq -r '.rapid_device_num' <<<"$BINDING_JSON")"
  python3 - /opt/scada/ScadaComm/Config/ScadaCommConfig.xml "$RAPID_LINE" "$RAPID_DEVICE" <<'PY'
import sys
import xml.etree.ElementTree as ET
cfg, line_num, device_num = sys.argv[1], sys.argv[2], sys.argv[3]
root = ET.parse(cfg).getroot()
line = next((x for x in root.findall('./Lines/Line') if x.get('number') == line_num), None)
if line is None:
    raise SystemExit(f'Line {line_num} não encontrada no Communicator')
device = next((x for x in line.findall('./DevicePolling/Device') if x.get('number') == device_num), None)
if device is None:
    raise SystemExit(f'Device {device_num} não encontrado na Line {line_num}')
print(f'Rapid materializado: Line {line_num} / Device {device_num}')
PY
fi

echo "[14/15] Smoke test completo da VM..."
if (( SKIP_INITIAL_GENERATOR == 0 )); then
  "$BASE/ops/vm-smoke.sh" --require-generator
else
  "$BASE/ops/vm-smoke.sh"
fi
"$BASE/ops/status.sh" || true

echo "[15/15] Instalação concluída."
if [[ "$REAPPLY_STATE" == "active" ]]; then reapply_finish; fi
IP="${VM_IP:-$(hostname -I | awk '{print $1}')}"
echo
echo "============================================================"
echo " RC GERADORES INSTALADO"
echo "============================================================"
if [[ "$WEB_TLS_MODE" == "external_proxy" ]]; then
  echo " Interface local: http://127.0.0.1:3000/ (publique via proxy externo)"
  echo " API local:       http://127.0.0.1:8090/api/health"
else
  echo " Interface:       https://${IP:-IP_DA_VM}/"
  echo " API health:      https://${IP:-IP_DA_VM}/api/health"
fi
echo " Usuário inicial: $ADMIN_EMAIL"
echo " Banco:           /var/lib/rc-geradores/rc-geradores.db"
echo " Rapid SCADA:     /opt/scada"
if (( SKIP_INITIAL_GENERATOR == 0 )); then
  echo " IG200 inicial:   ${IG200_TAG} / TCP ${IG200_PORT} / Unit ${IG200_UNIT} / Device ${IG200_DEVICE}"
  echo " Bridge Rapid:    127.0.0.1:${INITIAL_LOCAL_PORT}"
else
  echo " Gerador inicial: não criado (--skip-initial-generator)"
fi
echo " Worker:          ativo"
echo " Provisionador:   ativo (socket local privilegiado)"
echo " SMTP/WhatsApp:   desabilitados até configurar credenciais reais"
if [[ "$WEB_TLS_MODE" == "external_proxy" ]]; then
  echo " HTTPS:           DELEGADO AO PROXY EXTERNO"
elif (( TLS_SELF_SIGNED == 1 )); then
  echo " HTTPS:           ATIVO com certificado autoassinado; substitua por certificado confiável antes de Internet pública"
else
  echo " HTTPS:           ATIVO"
fi
if (( ENABLE_CONTROL == 1 )); then
  echo " START/STOP:      HABILITADO somente para IG200 homologado"
else
  echo " START/STOP:      DESABILITADO por padrão"
fi
echo
echo " Diagnóstico: sudo $BASE/ops/status.sh"
echo " Smoke test:  sudo $BASE/ops/vm-smoke.sh"
echo "============================================================"
