#!/usr/bin/env bash
# FAB-0109 M13: backup de deploy (lido como root pelo rollback) fica num diretório só do root.
# Antes ficava em /var/lib/rc-geradores/backups (dono rcgeradores): o usuário de serviço podia
# trocar env/units do backup e escalar a root no próximo rollback.
set -Eeuo pipefail
ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
DEPLOY="${ROOT}/ops/deploy_release_v2.sh"
fail() { echo "FALHA: $*" >&2; exit 1; }

# 1) Estático: BACKUP sob DEPLOY_BACKUP_ROOT (padrão fora de /var/lib/rc-geradores), 0700 root.
grep -q '^DEPLOY_BACKUP_ROOT="${RC_DEPLOY_BACKUP_ROOT:-/var/backups/rc-geradores-deploy}"$' "${DEPLOY}" \
  || fail "DEPLOY_BACKUP_ROOT padrão ausente"
grep -q '^BACKUP="${DEPLOY_BACKUP_ROOT}/deploy-${STAMP}"$' "${DEPLOY}" || fail "BACKUP ainda fora do diretório root-only"
! grep -qF '"${BACKUP_ROOT}/deploy-' "${DEPLOY}" || fail "BACKUP ainda sob BACKUP_ROOT (dono rcgeradores)"
! grep -q -- '-g rcgeradores "${BACKUP}"' "${DEPLOY}" || fail "BACKUP ainda com grupo rcgeradores"
grep -q 'install -d -m 0700 -o root -g root "${BACKUP}"' "${DEPLOY}" || fail "BACKUP não é 0700 root"
echo "Backup de deploy em diretório root:root 0700 fora de /var/lib/rc-geradores: OK"

# 2) Funcional: o bloco de preparação do diretório, com install/stat falsos.
BLOCK="$(awk '/^case "\$\{DEPLOY_BACKUP_ROOT\}\/" in$/{on=1} on{print} /^install -d -m 0700 -o root -g root "\$\{BACKUP\}"$/{exit}' "${DEPLOY}")"
[[ "$(wc -l <<<"${BLOCK}")" -ge 8 ]] || fail "bloco de preparação não encontrado"
W="$(mktemp -d)"; trap 'rm -rf "${W}"' EXIT
run_block() {  # $1 = DEPLOY_BACKUP_ROOT, $2 = saída do stat do diretório, $3 = dono do pai
  ( set -Eeuo pipefail
    fail() { echo "ERRO: $*" >&2; exit 1; }
    install() { echo "install $*" >>"${W}/calls"; }
    stat() { if [[ "$2" == "%U" ]]; then echo "${PARENT_OWNER}"; else echo "${DIR_STAT}"; fi; }
    DEPLOY_BACKUP_ROOT="$1" BACKUP="$1/deploy-20261211-000000" DIR_STAT="$2" PARENT_OWNER="$3"
    eval "${BLOCK}" ) >/dev/null 2>"${W}/err"
}
: >"${W}/calls"
run_block /var/backups/rc-geradores-deploy root:root:700 root || fail "padrão recusado: $(cat "${W}/err")"
grep -q 'install -d -m 0700 -o root -g root /var/backups/rc-geradores-deploy/deploy-' "${W}/calls" || fail "$(cat "${W}/calls")"
echo "Padrão: diretório e backup criados 0700 root: OK"
! run_block /var/lib/rc-geradores/deploy-bk root:root:700 root || fail "aceitou raiz sob /var/lib/rc-geradores"
grep -q "não pode ficar sob /var/lib/rc-geradores" "${W}/err" || fail "$(cat "${W}/err")"
! run_block /var/backups/rc-geradores-deploy rcgeradores:rcgeradores:750 root || fail "aceitou dono rcgeradores"
! run_block /var/backups/rc-geradores-deploy root:root:700 rcgeradores || fail "aceitou pai de rcgeradores"
ln -s "${W}" "${W}/link" 2>/dev/null && [[ -L "${W}/link" ]] && { ! run_block "${W}/link" root:root:700 root || fail "aceitou link"; }
echo "Recusa: raiz sob /var/lib/rc-geradores, dono/modo errado, pai não-root, link simbólico: OK"
echo "FAB-0109 M13 backup de deploy só do root: OK"
