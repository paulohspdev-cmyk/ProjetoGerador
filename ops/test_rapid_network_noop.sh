#!/usr/bin/env bash
# FAB-0109 M12: configure_rapid_network.sh --apply não reinicia o Rapid quando nada mudou.
# Antes, todo deploy (inclusive só de UI) reiniciava scadaserver6/agent/web.
# systemctl falso; drop-ins num diretório descartável (RC_SYSTEMD_DIR), sem root.
set -Eeuo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
W="$(mktemp -d)"
trap 'rm -rf "${W}"' EXIT
fail() { echo "FALHA: $*" >&2; exit 1; }
mkdir -p "${W}/bin" "${W}/systemd"
cat >"${W}/bin/systemctl" <<'SH'
#!/usr/bin/env bash
echo "$*" >>"${FAKE_DIR}/calls"
case "$1" in
  is-active) [[ -f "${FAKE_DIR}/verified" ]] && exit 3; exit 0 ;;
  show) touch "${FAKE_DIR}/verified"
        echo "IPAddressAllow=127.0.0.0/8 ::1/128 ${FAKE_CIDR}"
        echo "IPAddressDeny=0.0.0.0/0 ::/0" ;;
esac
exit 0
SH
chmod +x "${W}/bin/systemctl"
if [[ -n "${RC_TEST_PYTHON:-}" ]]; then
  # Só estação Windows sem python3 real (no CI é o do sistema): o Python nativo não executa o
  # systemctl falso (script bash); o shim o chama pelo bash ATUAL, por caminho absoluto.
  BASH_WIN="$(cygpath -w "${BASH}")"
  cat >"${W}/bin/python3" <<SH
#!/usr/bin/env bash
[[ "\$1" == "-" ]] || exec "${RC_TEST_PYTHON}" "\$@"
shift
exec "${RC_TEST_PYTHON}" -c 'import os, subprocess, sys
real = subprocess.run
def run(cmd, *a, **k):
    if cmd and cmd[0] == "systemctl":
        cmd = [r"${BASH_WIN}", os.environ["FAKE_DIR"] + "/bin/systemctl", *cmd[1:]]
    return real(cmd, *a, **k)
subprocess.run = run
sys.argv = ["-"] + sys.argv[1:]
exec(compile(sys.stdin.read(), "<stdin>", "exec"))' "\$@"
SH
  chmod +x "${W}/bin/python3"
fi
export FAKE_DIR="${W}" PATH="${W}/bin:${PATH}" RC_SYSTEMD_DIR="${W}/systemd" RC_ENV_FILE="${W}/env"

apply() {  # $1 = CIDR administrativo
  echo "RC_RAPID_ADMIN_ALLOWED_CIDRS=$1" >"${W}/env"
  export FAKE_CIDR="$1"
  rm -f "${W}/calls" "${W}/verified"
  bash "${ROOT}/ops/configure_rapid_network.sh" --apply >"${W}/out" 2>&1 || { cat "${W}/out"; fail "--apply falhou"; }
}
restarts() { grep -c '^restart ' "${W}/calls" || true; }
reloads() { grep -c '^daemon-reload' "${W}/calls" || true; }

apply 10.20.0.0/24
[[ "$(restarts)" == 3 && "$(reloads)" == 1 ]] || fail "1ª aplicação: $(cat "${W}/calls")"
echo "1ª aplicação: drop-ins gravados, daemon-reload e 3 restarts: OK"

apply 10.20.0.0/24
[[ "$(restarts)" == 0 && "$(reloads)" == 0 ]] || fail "sem mudança ainda reinicia: $(cat "${W}/calls")"
grep -q "já aplicada; nenhum serviço reiniciado" "${W}/out" || fail "sem aviso de no-op"
echo "Mesma política: nenhum daemon-reload, nenhum restart (Rapid Server não cai): OK"

echo "# editado à mão" >>"${W}/systemd/scadaweb6.service.d/50-rc-geradores-network.conf"
apply 10.20.0.0/24
[[ "$(restarts)" == 1 && "$(reloads)" == 1 ]] && grep -q '^restart scadaweb6.service' "${W}/calls" \
  || fail "só o scadaweb6 deveria reiniciar: $(cat "${W}/calls")"
echo "Só um drop-in divergente: só esse serviço reiniciado: OK"

apply 10.30.0.0/24
[[ "$(restarts)" == 3 && "$(reloads)" == 1 ]] || fail "CIDR novo: $(cat "${W}/calls")"
echo "CIDR novo: os 3 reaplicados e reiniciados: OK"
echo "FAB-0109 M12 política de rede do Rapid idempotente: OK"
