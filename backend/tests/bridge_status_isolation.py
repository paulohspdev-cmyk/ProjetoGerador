"""RCG-07 Setor 4 (6) / L02-N15: erro de um gerador não congela o status.

Achado L02/N15 (FAB-0085): um pack inválido fazia write_status lançar e o status de TODAS as
portas parava de ser publicado (diagnóstico do parque congelado). Aqui, com portas saudáveis
ativas: (1) gerador com pack de framing inválido e gerador com listen_port torto -> status
publicado, as portas boas presentes, o gerador ruim visível com statusError; (2) snapshot de uma
porta lançando -> só aquela porta marcada; (3) a reconciliação inteira falhando (banco) -> o
status continua sendo publicado com planErrors/lastPlanError (degradação visível em <= 10 s).
"""

import asyncio
import json
import os
import tempfile
import time
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-status-iso-", ignore_cleanup_errors=True)
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "status.db")
os.environ["RC_BRIDGE_STATUS_FILE"] = str(Path(tmp.name) / "bridge-status.json")
os.environ["RC_RAPID_REQUIRE_ALLOWLIST"] = "0"
os.environ["RC_RAPID_LOCAL_OFFSET"] = "10000"  # ambiente próprio: quem encadeia pode usar 1
os.environ["RC_RAPID_REMOTE_BIND"] = "127.0.0.1"
os.environ["RC_RAPID_LOCAL_BIND"] = "127.0.0.1"
for _name in [k for k in os.environ if k.startswith("RC_RAPID_REMOTE_ALLOWED_CIDRS")]:
    os.environ.pop(_name)

from app import bridge, bridge_runtime as rt, db  # noqa: E402

db.init_db()
STATUS = Path(os.environ["RC_BRIDGE_STATUS_FILE"])

GOOD = [
    {"id": "g1", "tag": "GER-1", "enabled": 1, "transport": "reverse_tcp", "listen_port": 17311,
     "modbus_unit": 1, "controller_model": "OK-MODEL"},
    {"id": "g2", "tag": "GER-2", "enabled": 1, "transport": "reverse_tcp", "listen_port": 17312,
     "modbus_unit": 1, "controller_model": "OK-MODEL"},
]
BAD_PACK = {"id": "g3", "tag": "GER-PACK-RUIM", "enabled": 1, "transport": "reverse_tcp",
            "listen_port": 17313, "modbus_unit": 1, "controller_model": "BAD-MODEL"}
BAD_PORT = {"id": "g4", "tag": "GER-PORTA-TORTA", "enabled": 1, "transport": "reverse_tcp",
            "listen_port": "abc", "modbus_unit": 1, "controller_model": "OK-MODEL"}

fleet = {"rows": GOOD + [BAD_PACK, BAD_PORT], "fail": False}


def list_generators():
    if fleet["fail"]:
        raise RuntimeError("database disk image is malformed")
    return [dict(r) for r in fleet["rows"]]


rt.db.list_generators = list_generators
rt.pack_for_model = lambda model: (
    {"reverseTcpFraming": "framing-inexistente"} if model == "BAD-MODEL" else {}
)


def read_status():
    return json.loads(STATUS.read_text(encoding="utf-8"))


async def main():
    # (1) pack inválido e porta torta: status publicado, portas boas ativas, erro na linha.
    await rt.reconcile_once()
    st = read_status()
    ports = {p["remotePort"]: p for p in st["ports"]}
    assert {17311, 17312} <= set(ports) and 17313 not in ports, sorted(ports)
    assert ports[17311]["generators"][0]["remoteFraming"] == "modbus_tcp"
    bad = [g for g in st["unlistenedGenerators"] if g["generatorId"] == "g3"]
    assert bad and "framing-inexistente" in bad[0]["statusError"], st["unlistenedGenerators"]
    assert st["statusPublisher"]["generatorErrors"] >= 1
    # Q01 rev.38 (1): listen_port inválido NÃO some do status: aparece com o motivo.
    torto = [g for g in st["unlistenedGenerators"] if g["generatorId"] == "g4"]
    assert torto and "listen_port inválido" in torto[0]["statusError"], st["unlistenedGenerators"]
    assert torto[0]["configuredListenPort"] == "abc", torto
    print("Pack inválido + listen_port torto: status publicado, portas boas ativas, gerador ruim "
          "visível com statusError: OK")

    # (2) snapshot de UMA porta lançando: só ela marcada; a outra completa.
    real_snapshot = bridge.bridges[17312].snapshot

    def broken():
        raise KeyError("metrica-quebrada")

    bridge.bridges[17312].snapshot = broken
    await rt.reconcile_once()
    st = read_status()
    ports = {p["remotePort"]: p for p in st["ports"]}
    assert "statusError" in ports[17312] and ports[17312]["generators"], ports[17312]
    assert "statusError" not in ports[17311] and "remoteFraming" in ports[17311]["generators"][0]
    assert st["statusPublisher"]["portErrors"] >= 1
    bridge.bridges[17312].snapshot = real_snapshot
    print("Snapshot de uma porta lançando: só ela marcada, a outra completa: OK")

    # Q01 rev.38 (2): snapshot quebrado de UMA porta de admissão também fica isolado.
    class AdmissionOk:
        def snapshot(self):
            return {"port": 17321, "waiting": 0}

    class AdmissionBroken:
        def snapshot(self):
            raise RuntimeError("admissão quebrada")

    rt.admission_ports[17321] = AdmissionOk()
    rt.admission_ports[17322] = AdmissionBroken()
    errors_before = rt.status_stats["errors"]
    await rt.publish_status(rt._last_status_generators)
    rt.admission_ports.pop(17321)
    rt.admission_ports.pop(17322)
    assert rt.status_stats["errors"] == errors_before, rt.status_stats["lastError"]
    st = read_status()
    adm = {a["port"]: a for a in st["admissionPorts"]}
    assert adm[17321] == {"port": 17321, "waiting": 0} and "admissão quebrada" in adm[17322]["statusError"], adm
    assert {17311, 17312} <= {p["remotePort"] for p in st["ports"]}
    print("Snapshot de uma porta de admissão lançando: só ela marcada, status publicado: OK")

    # (3) reconciliação inteira falhando: o status não congela.
    bridge.RECONCILE_SECONDS = 0.2
    fleet["fail"] = True
    before = read_status()["updatedAt"]
    await asyncio.sleep(1.1)  # updatedAt tem resolução de 1 s
    loop_task = asyncio.create_task(rt.reconcile_reverse_tcp())
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        await asyncio.sleep(0.2)
        st = read_status()
        if st["updatedAt"] > before and st["statusPublisher"]["planErrors"] >= 1:
            break
    else:
        raise AssertionError("status congelou com a reconciliação falhando")
    assert "malformed" in st["statusPublisher"]["lastPlanError"]
    assert {17311, 17312} <= {p["remotePort"] for p in st["ports"]}
    assert st["ports"][0]["generators"], "última lista de geradores conhecida mantida"
    fleet["fail"] = False
    loop_task.cancel()
    await asyncio.gather(loop_task, return_exceptions=True)
    print(f"Reconciliação falhando: status republicado em < 10 s com planErrors="
          f"{st['statusPublisher']['planErrors']} e lastPlanError visível: OK")

    for port in list(bridge.bridges):
        await rt._stop_isolated(bridge.bridges.pop(port), f"porta {port}")


asyncio.run(main())
print("RC Geradores status isolado por gerador/porta (RCG-07 Setor 4.6 / L02): OK")
