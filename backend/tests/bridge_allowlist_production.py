"""FAB-0109 M1: em produção a allowlist de peer é obrigatória no runtime (falha fechada).

Defeito (FAB-0105 M1): RC_RAPID_REQUIRE_ALLOWLIST tinha padrão "0" e só o preflight_vm.sh a
exigia. Uma bridge de produção sem allowlist (preflight pulado, env editado à mão) aceitava peer
de qualquer IP da internet na porta de admissão e na porta do gerador.

Cada caso roda num processo filho (o módulo lê o ambiente no import):
  1) produção, RC_RAPID_REQUIRE_ALLOWLIST ausente ou "0", sem CIDR: exigência ativa; peer
     recusado; porta de admissão NÃO abre (bloqueada e logada); import não derruba o processo;
  2) produção com CIDR: só o peer da rede listada é aceito; a porta de admissão abre;
  3) desenvolvimento sem CIDR: comportamento antigo (aberto), para os testes locais.
"""

import json
import os
import socket
import subprocess
import sys
import tempfile
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
CHILD = r"""
import asyncio, ipaddress, json, sys
from types import SimpleNamespace
from app import bridge, bridge_runtime as rt, db
db.init_db()
logs = []
bridge.log = lambda msg: logs.append(str(msg))
fake = SimpleNamespace(allowed_networks=[])
allowed_any = rt.ModemAdmissionPort._allowed(fake, ipaddress.ip_address("203.0.113.9"))
port = int(sys.argv[1])
nets, _src = rt._networks_for_port(port)
inside = rt.ModemAdmissionPort._allowed(SimpleNamespace(allowed_networks=nets), ipaddress.ip_address("10.8.0.5"))
outside = rt.ModemAdmissionPort._allowed(SimpleNamespace(allowed_networks=nets), ipaddress.ip_address("203.0.113.9"))
async def go():
    await rt.reconcile_once()
    opened = sorted(rt.admission_ports)
    for item in list(rt.admission_ports.values()):
        await item.stop()
    rt.admission_ports.clear()
    return opened
opened = asyncio.run(go())
print("RESULT=" + json.dumps({
    "require": rt.REQUIRE_ALLOWLIST, "allowedAnyNoList": allowed_any,
    "inside": inside, "outside": outside, "opened": opened,
    "blockedLog": any("admissão bloqueada" in m and str(port) in m for m in logs),
}))
"""


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def run_case(environment: str, require: str | None, cidrs: str | None) -> dict:
    with tempfile.TemporaryDirectory(prefix="rc-m1-", ignore_cleanup_errors=True) as tmp:
        env = {k: v for k, v in os.environ.items()
               if not k.startswith("RC_RAPID_REMOTE_ALLOWED_CIDRS") and k != "RC_RAPID_REQUIRE_ALLOWLIST"}
        port = free_port()
        env.update({
            "RC_ENVIRONMENT": environment, "RC_DATA_DIR": tmp,
            "RC_DB_FILE": str(Path(tmp) / "m1.db"),
            "RC_BRIDGE_STATUS_FILE": str(Path(tmp) / "status.json"),
            "RC_MODEM_ADMISSION_PORTS": str(port), "PYTHONPATH": str(BACKEND),
        })
        if require is not None:
            env["RC_RAPID_REQUIRE_ALLOWLIST"] = require
        if cidrs is not None:
            env["RC_RAPID_REMOTE_ALLOWED_CIDRS"] = cidrs
        proc = subprocess.run([sys.executable, "-c", CHILD, str(port)], cwd=BACKEND, env=env,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                              timeout=120, check=False)
        assert proc.returncode == 0, proc.stdout
        line = [x for x in proc.stdout.splitlines() if x.startswith("RESULT=")][-1]
        return {**json.loads(line[len("RESULT="):]), "port": port}


for require in (None, "0"):
    r = run_case("production", require, None)
    assert r["require"] is True, r
    assert r["allowedAnyNoList"] is False and r["outside"] is False, r
    assert r["opened"] == [] and r["blockedLog"] is True, r
print("Produção sem allowlist (REQUIRE ausente e =0): peer recusado, admissão bloqueada: OK")

r = run_case("production", None, "10.8.0.0/16")
assert r["require"] is True and r["inside"] is True and r["outside"] is False, r
assert r["opened"] == [r["port"]], r
print("Produção com CIDR: só a rede listada entra; admissão abre: OK")

r = run_case("development", None, None)
assert r["require"] is False and r["allowedAnyNoList"] is True and r["opened"] == [r["port"]], r
print("Desenvolvimento sem CIDR: comportamento anterior (aberto): OK")
print("RC Geradores allowlist obrigatória em produção (FAB-0109 M1): OK")
