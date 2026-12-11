#!/usr/bin/env bash
# FAB-0109 M10: set_env (install.sh, configure_https.sh) grava valores que o `source` como root
# e o systemd leem literalmente. Antes: valor cru; espaço abortava o source, `|`/`&` quebravam o
# sed e `$(...)` executava no próximo source.
set -Eeuo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
W="$(mktemp -d)"; trap 'rm -rf "${W}"' EXIT
fail() { echo "FALHA: $*" >&2; exit 1; }

for script in install.sh configure_https.sh; do
  FUNC="$(awk '/^set_env\(\) \{$/{on=1} on{print} on && /^\}$/{exit}' "${ROOT}/ops/${script}")"
  [[ -n "${FUNC}" ]] || fail "${script}: set_env não encontrado"
  ENV_FILE="${W}/${script}.env"
  printf '# cabeçalho\nRC_ADMIN_NAME=antigo\nRC_OUTRA=1\nRC_ADMIN_NAME=duplicada\n' >"${ENV_FILE}"
  chmod 0640 "${ENV_FILE}"
  NAME='Operação Usina | Norte & Sul'
  EVIL='x$(touch '"${W}"'/pwned)`touch '"${W}"'/pwned2`\n'
  ( eval "${FUNC}"
    set_env RC_ADMIN_NAME "${NAME}"
    set_env RC_PUBLIC_BASE_URL "https://rc.example.test/a?b=1&c=2"
    set_env RC_EVIL "${EVIL}"
    set_env RC_ADMIN_PASSWORD "" ) || fail "${script}: set_env falhou"
  [[ "$(grep -c '^RC_ADMIN_NAME=' "${ENV_FILE}")" == 1 ]] || fail "${script}: chave duplicada"
  grep -q '^# cabeçalho$' "${ENV_FILE}" && grep -q '^RC_OUTRA=1$' "${ENV_FILE}" || fail "${script}: resto do arquivo alterado"
  # Lido como deploy/preflight leem: set -a; source.
  OUT="$(env -i PATH="${PATH}" bash -c 'set -euo pipefail; set -a; source "$1"; set +a
    printf "%s\n%s\n%s\n[%s]\n" "$RC_ADMIN_NAME" "$RC_PUBLIC_BASE_URL" "$RC_EVIL" "$RC_ADMIN_PASSWORD"' _ "${ENV_FILE}")" \
    || fail "${script}: source do env falhou"
  [[ "${OUT}" == "${NAME}"$'\n''https://rc.example.test/a?b=1&c=2'$'\n'"${EVIL}"$'\n''[]' ]] \
    || fail "${script}: valores lidos diferentes: ${OUT}"
  [[ ! -e "${W}/pwned" && ! -e "${W}/pwned2" ]] || fail "${script}: comando do valor executado no source"
  # Aspa simples e quebra de linha: recusados, arquivo intacto.
  cp "${ENV_FILE}" "${W}/before"
  ! ( eval "${FUNC}"; set_env RC_ADMIN_NAME "O'Brien" ) 2>/dev/null || fail "${script}: aceitou aspa simples"
  ! ( eval "${FUNC}"; set_env RC_ADMIN_NAME $'a\nRC_INJ=1' ) 2>/dev/null || fail "${script}: aceitou quebra de linha"
  cmp -s "${W}/before" "${ENV_FILE}" || fail "${script}: arquivo alterado na recusa"
  echo "${script}: espaço, | & ?, \$(...) e crase gravados literais; source ok; nada executado; ' e \\n recusados: OK"
done
echo "FAB-0109 M10 set_env com aspas: OK"
