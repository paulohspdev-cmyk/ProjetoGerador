#!/usr/bin/env bash
# FAB-0109 M14: install.sh confere o SHA-256 de tudo que baixa e executa/instala como root
# (setup da NodeSource, packages-microsoft-prod.deb, zip do Rapid). Antes: curl|bash e dpkg -i
# sem hash. Sem hash válido para um download necessário, recusa (5) antes de alterar a VM.
set -Eeuo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
INSTALL="${ROOT}/ops/install.sh"
W="$(mktemp -d)"; trap 'rm -rf "${W}"' EXIT
fail() { echo "FALHA: $*" >&2; exit 1; }
line_of() { grep -n -F -- "$1" "${INSTALL}" | head -n1 | cut -d: -f1 || true; }
before() { local a b; a="$(line_of "$1")"; b="$(line_of "$2")"
  [[ -n "$a" && -n "$b" && "$a" -lt "$b" ]] || fail "'$1' (linha ${a:-?}) deveria vir antes de '$2' (linha ${b:-?})"; }

# 1) Ordem: baixar -> conferir -> executar/instalar; recusa antes do 1º apt-get.
before 'curl -fsSL https://deb.nodesource.com/setup_22.x' 'verify_sha256 /tmp/nodesource_setup.sh'
before 'verify_sha256 /tmp/nodesource_setup.sh' 'bash /tmp/nodesource_setup.sh'
before '-o /tmp/packages-microsoft-prod.deb' 'verify_sha256 /tmp/packages-microsoft-prod.deb'
before 'verify_sha256 /tmp/packages-microsoft-prod.deb' 'dpkg -i /tmp/packages-microsoft-prod.deb'
before 'curl -fL "$RAPID_URL"' 'verify_sha256 "$TMP/rapidscada.zip"'
before 'verify_sha256 "$TMP/rapidscada.zip"' 'unzip -tq "$TMP/rapidscada.zip"'
before 'o Rapid SCADA será baixado; informe --rapid-sha256' 'echo "[1/15] Dependências do sistema..."'
before 'informe --nodesource-sha256. Nada foi alterado' 'echo "[1/15] Dependências do sistema..."'
before 'informe --ms-deb-sha256 (ou rode apt-get update' 'echo "[1/15] Dependências do sistema..."'
before 'DOTNET8_SDK=0' 'echo "[1/15] Dependências do sistema..."'
echo "Cada download é conferido antes de executar/instalar; recusa antes do 1º apt-get: OK"

# 2) Bloco real de conferência/recusa, com node falso e sem Rapid instalado.
BLOCK="$(awk '/^# FAB-0109 M14: nada baixado/{on=1} on{print} /^# FIM da pré-checagem M14/{exit}' "${INSTALL}")"
grep -q '^# FIM da pré-checagem M14' <<<"${BLOCK}" || fail "bloco de recusa não encontrado"
! grep -qE '^(apt-get|curl|dpkg|bash /tmp)' <<<"${BLOCK}" || fail "pré-checagem contém comando mutável"
mkdir -p "${W}/bin"
run_block() {  # $1 node, $2 rapid hash, $3 nodesource hash, $4 dotnet (ok|none), $5 candidato apt, $6 hash MS
  ( set -Eeuo pipefail
    if [[ -n "$1" ]]; then printf '#!/usr/bin/env bash\necho %s\n' "$1" >"${W}/bin/node"; chmod +x "${W}/bin/node"
    else rm -f "${W}/bin/node"; fi
    PATH="${W}/bin:/usr/bin:/bin"
    node() { [[ -x "${W}/bin/node" ]] && "${W}/bin/node" "$@"; }
    rapid_needs_install() { true; }
    if [[ "${4:-ok}" == ok ]]; then
      printf '#!/usr/bin/env bash\n[[ "$1" == --list-sdks ]] && echo "8.0.100 [/usr/lib/dotnet/sdk]" || echo "Microsoft.NETCore.App 8.0.0 [/x]"\n' >"${W}/bin/dotnet"
      chmod +x "${W}/bin/dotnet"
    else rm -f "${W}/bin/dotnet"; fi
    printf '#!/usr/bin/env bash\necho "dotnet-sdk-8.0:"\necho "  Installed: (none)"\necho "  Candidate: %s"\n' "${5:-(none)}" >"${W}/bin/apt-cache"
    chmod +x "${W}/bin/apt-cache"
    command() { if [[ "$1" == -v && "$2" == dotnet ]]; then [[ -x "${W}/bin/dotnet" ]]; else builtin command "$@"; fi; }
    dotnet() { "${W}/bin/dotnet" "$@"; }
    apt-cache() { "${W}/bin/apt-cache" "$@"; }
    MS_PROD_DEB_SHA256="${6:-}"
    RAPID_VERSION=6.4.7 RAPID_ZIP_SHA256="$2" NODESOURCE_SETUP_SHA256="$3"
    eval "$(grep -v '^rapid_needs_install()' <<<"${BLOCK}")"
    echo SEGUIU ) >"${W}/out" 2>&1
}
H="$(printf 'abc' | sha256sum | awk '{print $1}')"
! run_block 22 "" "" || fail "sem hash do Rapid: seguiu"
grep -q "informe --rapid-sha256" "${W}/out" && ! grep -q SEGUIU "${W}/out" || fail "$(cat "${W}/out")"
! run_block 22 "zz" "" || fail "hash do Rapid malformado: seguiu"
! run_block 18 "$H" "" || fail "Node 18 sem hash da NodeSource: seguiu"
grep -q "informe --nodesource-sha256" "${W}/out" || fail "$(cat "${W}/out")"
run_block 22 "$H" "" || fail "Node 22 + hash do Rapid deveria seguir: $(cat "${W}/out")"
run_block 18 "${H^^}" "$H" || fail "hashes válidos (maiúsculas aceitas) deveriam seguir: $(cat "${W}/out")"
echo "Recusa (5) sem hash do Rapid ou da NodeSource quando o download é necessário; segue com hashes: OK"

# Q01 rev 73: .NET decidido antes do 1º apt mutável.
! run_block 22 "$H" "" none "" "" || fail "sem .NET, sem candidato apt e sem hash MS: seguiu"
grep -q "informe --ms-deb-sha256" "${W}/out" && grep -q "Nada foi alterado" "${W}/out" && ! grep -q SEGUIU "${W}/out" || fail "$(cat "${W}/out")"
run_block 22 "$H" "" none "8.0.110-0ubuntu1" "" || fail "sem .NET com candidato apt deveria seguir: $(cat "${W}/out")"
run_block 22 "$H" "" none "" "$H" || fail "sem .NET com hash MS deveria seguir: $(cat "${W}/out")"
run_block 22 "$H" "" ok "" "" || fail ".NET 8 presente deveria seguir sem hash MS: $(cat "${W}/out")"
echo "Pré-checagem .NET: sem .NET, sem candidato apt e sem hash MS -> 5 antes de qualquer apt; demais seguem: OK"

# 3) verify_sha256 com arquivo real.
FUNCS="$(awk '/^valid_sha256\(\)/{on=1} on{print} on && /^}$/{exit}' "${INSTALL}")"
printf 'abc' >"${W}/f.zip"
( eval "${FUNCS}"; verify_sha256 "${W}/f.zip" "$H" --x ) || fail "hash correto recusado"
! ( eval "${FUNCS}"; verify_sha256 "${W}/f.zip" "${H/a/b}" --x ) 2>"${W}/err" || fail "hash errado aceito"
grep -q "não confere" "${W}/err" || fail "$(cat "${W}/err")"
! ( eval "${FUNCS}"; verify_sha256 "${W}/f.zip" "" --ms-deb-sha256 ) 2>"${W}/err" || fail "hash ausente aceito"
grep -q "informe --ms-deb-sha256" "${W}/err" || fail "$(cat "${W}/err")"
echo "verify_sha256: confere, recusa hash errado ou ausente (5): OK"
echo "FAB-0109 M14 downloads do install.sh com SHA-256: OK"
