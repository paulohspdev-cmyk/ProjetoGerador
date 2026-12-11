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
INSTALLED_MARKER="/var/lib/rc-geradores/deployed-commit"
# FAB-0109 M14: SHA-256 dos downloads executados como root (sem valor embutido: o operador
# informa o hash publicado/conferido; a instalação recusa sem ele, antes de alterar a VM).
RAPID_ZIP_SHA256="${RC_RAPID_ZIP_SHA256:-}"
NODESOURCE_SETUP_SHA256="${RC_NODESOURCE_SETUP_SHA256:-}"
MS_PROD_DEB_SHA256="${RC_MS_PROD_DEB_SHA256:-}"

usage() {
  cat <<'EOF'
Uso: sudo bash ops/install.sh [opções]

Opções:
  --enable-control              habilita START/STOP homologado da ComAp InteliGen 200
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
  --rapid-sha256 HEX            SHA-256 do zip do Rapid SCADA (ou RC_RAPID_ZIP_SHA256)
  --nodesource-sha256 HEX       SHA-256 do setup_22.x da NodeSource, se o Node 22 faltar
                                (ou RC_NODESOURCE_SETUP_SHA256)
  --ms-deb-sha256 HEX           SHA-256 do packages-microsoft-prod.deb, se o apt não tiver o
                                .NET 8 (ou RC_MS_PROD_DEB_SHA256)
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
    --admin-email) ADMIN_EMAIL="${2:?Informe o e-mail}"; shift 2 ;;
    --admin-name) ADMIN_NAME="${2:?Informe o nome}"; shift 2 ;;
    --admin-password-file) ADMIN_PASSWORD_FILE="${2:?Informe o arquivo}"; shift 2 ;;
    --web-tls-mode) WEB_TLS_MODE_OVERRIDE="${2:?Informe managed ou external_proxy}"; shift 2 ;;
    --external-proxy-cidrs) EXTERNAL_PROXY_CIDRS_OVERRIDE="${2:?Informe o IP/CIDR do NPM}"; shift 2 ;;
    --public-base-url) PUBLIC_BASE_URL_OVERRIDE="${2:?Informe a URL HTTPS pública}"; shift 2 ;;
    --skip-initial-generator) SKIP_INITIAL_GENERATOR=1; shift ;;
    --rapid-sha256) RAPID_ZIP_SHA256="${2:?Informe o SHA-256}"; shift 2 ;;
    --nodesource-sha256) NODESOURCE_SETUP_SHA256="${2:?Informe o SHA-256}"; shift 2 ;;
    --ms-deb-sha256) MS_PROD_DEB_SHA256="${2:?Informe o SHA-256}"; shift 2 ;;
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

# FAB-0106 A6 (decisão M01 após Q01 rev 59): este script é só para VM LIMPA. Numa VM já
# instalada ele fazia git pull da main, recriava o venv, migrava e apagava o leitor Rapid com os
# serviços ativos, sem backup nem rollback, e reescrevia nftables/Nginx. Agora recusa SEMPRE,
# antes de qualquer alteração; código novo e reconfiguração vão pelo deploy transacional.
existing_installation() {
  # Instalada = marcador, checkout git OU destino existente e não vazio (qualquer conteúdo, ou um
  # arquivo/link no lugar do diretório): nunca se instala/clona por cima nem se apaga o destino.
  [[ -f "$INSTALLED_MARKER" || -d "$BASE/.git" ]] && return 0
  [[ -e "$BASE" || -L "$BASE" ]] || return 1
  [[ -d "$BASE" && ! -L "$BASE" ]] || return 0
  [[ -n "$(ls -A "$BASE" 2>/dev/null)" ]] || [[ ! -r "$BASE" ]]
}

refuse_existing_installation() {
  existing_installation || return 0
  echo "ERRO: RC Geradores já instalado ou destino ocupado: $BASE (marcador $INSTALLED_MARKER," >&2
  echo "  checkout git, ou destino existente e não vazio)." >&2
  echo "  Nada foi alterado: install.sh é só para VM limpa (destino ausente ou vazio)." >&2
  echo "  Atualizar código/configuração: sudo bash $BASE/ops/deploy_release.sh <ref> (transacional," >&2
  echo "  com backup e rollback). Procedimento: docs/technical/BRIDGE_RUNBOOK.md." >&2
  return 4
}

refuse_existing_installation || exit $?

# FAB-0109 M14: nada baixado é executado/instalado sem conferir o SHA-256 informado.
valid_sha256() { [[ "${1,,}" =~ ^[0-9a-f]{64}$ ]]; }
verify_sha256() {  # arquivo, hash esperado, opção para informar
  local file="$1" expected="${2,,}" option="$3" actual
  valid_sha256 "$expected" || { echo "ERRO: informe $option com o SHA-256 de $(basename "$file")." >&2; exit 5; }
  actual="$(sha256sum "$file" | awk '{print $1}')"
  [[ "$actual" == "$expected" ]] || {
    echo "ERRO: SHA-256 de $(basename "$file") não confere (obtido $actual, esperado $expected); nada instalado com ele." >&2
    exit 5
  }
}
rapid_needs_install() { [[ ! -f /opt/scada/ScadaComm/Config/ScadaCommConfig.xml || ! -f /opt/scada/BaseDAT/cnl.dat ]]; }
NODE_MAJOR=0
if command -v node >/dev/null 2>&1; then
  NODE_MAJOR="$(node -p 'Number(process.versions.node.split(".")[0])' 2>/dev/null || echo 0)"
fi
# Recusa antes de qualquer alteração quando um download obrigatório não tem hash válido.
if rapid_needs_install && ! valid_sha256 "$RAPID_ZIP_SHA256"; then
  echo "ERRO: o Rapid SCADA será baixado; informe --rapid-sha256 (SHA-256 do zip ${RAPID_VERSION}). Nada foi alterado." >&2
  exit 5
fi
if (( NODE_MAJOR < 22 )) && ! valid_sha256 "$NODESOURCE_SETUP_SHA256"; then
  echo "ERRO: o Node 22 será instalado pela NodeSource; informe --nodesource-sha256. Nada foi alterado." >&2
  exit 5
fi
# Q01 rev 73: o caso .NET também é decidido antes do 1º apt mutável. Sem .NET 8 e sem candidato
# dotnet-sdk-8.0 nas listas do apt (leitura, sem apt-get update), o .deb da Microsoft será
# baixado: o hash é exigido já aqui, não depois de instalar pacotes.
DOTNET8_SDK=0
DOTNET8_RUNTIME=0
if command -v dotnet >/dev/null 2>&1; then
  dotnet --list-sdks 2>/dev/null | grep -q '^8\.' && DOTNET8_SDK=1 || true
  dotnet --list-runtimes 2>/dev/null | grep -q '^Microsoft.NETCore.App 8\.' && DOTNET8_RUNTIME=1 || true
fi
dotnet_apt_candidate() {
  local candidate
  candidate="$(apt-cache policy dotnet-sdk-8.0 2>/dev/null | awk '/Candidate:/ {print $2; exit}')"
  [[ -n "$candidate" && "$candidate" != "(none)" ]]
}
if (( DOTNET8_SDK == 0 || DOTNET8_RUNTIME == 0 )) && ! dotnet_apt_candidate && ! valid_sha256 "$MS_PROD_DEB_SHA256"; then
  echo "ERRO: .NET 8 ausente e o apt não oferece dotnet-sdk-8.0; o pacote da Microsoft será baixado:" >&2
  echo "  informe --ms-deb-sha256 (ou rode apt-get update e tente de novo). Nada foi alterado." >&2
  exit 5
fi
# FIM da pré-checagem M14 (nada foi alterado até aqui).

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

if (( NODE_MAJOR < 22 )); then
  curl -fsSL https://deb.nodesource.com/setup_22.x -o /tmp/nodesource_setup.sh
  verify_sha256 /tmp/nodesource_setup.sh "$NODESOURCE_SETUP_SHA256" --nodesource-sha256
  bash /tmp/nodesource_setup.sh
  apt-get install -y nodejs
fi

if (( DOTNET8_SDK == 0 || DOTNET8_RUNTIME == 0 )); then
  if ! apt-get install -y dotnet-sdk-8.0; then
    valid_sha256 "$MS_PROD_DEB_SHA256" || {
      echo "ERRO: apt-get install dotnet-sdk-8.0 falhou e o fallback (.deb da Microsoft) exige --ms-deb-sha256." >&2
      echo "  Os pacotes do passo [1/15] já foram instalados (idempotentes); rode de novo com o hash." >&2
      exit 5
    }
    . /etc/os-release
    curl -fsSL "https://packages.microsoft.com/config/ubuntu/${VERSION_ID}/packages-microsoft-prod.deb" \
      -o /tmp/packages-microsoft-prod.deb
    verify_sha256 /tmp/packages-microsoft-prod.deb "$MS_PROD_DEB_SHA256" --ms-deb-sha256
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
if rapid_needs_install; then
  rm -rf "$TMP"
  mkdir -p "$TMP/pkg"
  curl -fL "$RAPID_URL" -o "$TMP/rapidscada.zip"
  verify_sha256 "$TMP/rapidscada.zip" "$RAPID_ZIP_SHA256" --rapid-sha256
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

echo "[3/15] Baixando ProjetoGerador..."
if existing_installation; then
  # Inalcançável (recusado no início); defesa extra: nunca atualiza, apaga nem clona por cima.
  echo "ERRO: instalação existente em $BASE; nada será apagado nem clonado." >&2
  exit 4
else
  # Destino ausente ou vazio (garantido pela recusa): o clone nunca apaga nada.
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
  # FAB-0109 M10: o env é lido com `source` como root (deploy, preflight, status) e pelo systemd.
  # Antes o valor ia cru: espaço abortava install/deploy, `|`/`&` quebravam o sed e `$(...)`
  # executaria no próximo source. Agora: KEY='valor' (literal no bash e no systemd), troca
  # feita por awk com ENVIRON (sem interpretar o valor), arquivo regravado atomicamente com o
  # mesmo dono/modo. Aspa simples ou quebra de linha no valor: recusado.
  local key="$1" value="$2" tmp
  [[ "$key" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]] || { echo "ERRO: nome de variável inválido: $key" >&2; exit 1; }
  case "$value" in
    *"'"*|*$'\n'*|*$'\r'*) echo "ERRO: $key contém aspa simples ou quebra de linha; não gravado" >&2; exit 1 ;;
  esac
  tmp="$(mktemp "${ENV_FILE}.XXXXXX")"
  SET_ENV_KEY="$key" SET_ENV_LINE="${key}='${value}'" awk '
    BEGIN { prefix = ENVIRON["SET_ENV_KEY"] "="; line = ENVIRON["SET_ENV_LINE"] }
    index($0, prefix) == 1 { if (!done) print line; done = 1; next }
    { print }
    END { if (!done) print line }
  ' "$ENV_FILE" >"$tmp" || { rm -f "$tmp"; exit 1; }
  chmod --reference="$ENV_FILE" "$tmp" && chown --reference="$ENV_FILE" "$tmp" \
    || { rm -f "$tmp"; echo "ERRO: não foi possível preservar dono/modo de $ENV_FILE" >&2; exit 1; }
  mv -f "$tmp" "$ENV_FILE"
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
