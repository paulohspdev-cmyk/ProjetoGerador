"""RCG-07 Setor 4 (7) / Q01 rev.41: IG4 LAB no MESMO diário de comandos.

Q01 rev.41: na parada, o socket IG4 LAB respondia indeterminate com resendBlocked=false e não havia
diário impedindo novo START. Agora o IG4 LAB usa a mesma trava por gerador, a mesma identidade
física do IG4 (comap_privileged) e reserva "sent" antes da 1ª escrita. Cobertura:
(1) parada com START já escrito -> indeterminate + resendBlocked=true + novo START bloqueado;
(2) eco inválido depois da escrita -> indeterminate, bloqueio efetivo no IG4 LAB E no caminho de
    produção do mesmo IG4 (socket principal usado pela API: comap_privileged);
(3) recusa antes da escrita (intertravamento) -> rejected, sem bloqueio; confirmado -> diário limpo.
O IG4 LAB não tem rota na API e é recusado em produção (production_guard); a API chega à bridge
pelo socket principal, coberto em (2).
"""

import asyncio
import json
import os
import struct
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-ig4lab-journal-", ignore_cleanup_errors=True)
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "ig4lab.db")
os.environ["RC_BRIDGE_CONTROL_STOP_TIMEOUT"] = "2"

from app import bridge, bridge_runtime as rt, db  # noqa: E402

db.init_db()
bridge.init_command_journal(confirm=True)
GEN = db.create_generator({
    "tag": "IG4LAB", "name": "IG4 LAB", "site": "LAB", "enabled": True,
    "controller_type": "COMAP", "controller_model": "InteliGen 4", "transport": "reverse_tcp",
    "listen_port": 15996, "modbus_unit": 4, "rapid_device_num": 404,
})
rt.ig4_lab.enabled = lambda: True
rt.resolve_ig4_lab_bound_device = lambda generator_id, device: (GEN, 15996, 4)

READY = {"mode": 1, "engine": 1, "breaker": 1, "timer": 0, "rpm": 0, "battery_raw": 249, "log_bout_1": 0}
RUNNING = {**READY, "engine": 7, "rpm": 1500}
ctl = {"writes": [], "fc6_echo_ok": True, "after_write_delay": 0.0, "state": "ready", "rpm": 0}


class Modem:
    def is_closing(self):
        return False


port = rt.HardenedRtuBridgePort(15996)
port.remote_writer = Modem()


async def fake_snapshot(_unit):
    if ctl["state"] == "notready":
        return {**READY, "engine": 2}
    return dict(RUNNING) if len(ctl["writes"]) >= 2 else dict(READY)


async def fake_request(_unit, pdu):
    ctl["writes"].append(pdu[0])
    if pdu[0] == 16:
        return struct.pack(">BHH", 16, rt.IG4_COMMAND_ARGUMENT_ADDRESS, 2)
    if ctl["after_write_delay"]:
        await asyncio.sleep(ctl["after_write_delay"])
    if not ctl["fc6_echo_ok"]:
        return struct.pack(">BHH", 6, rt.IG4_COMMAND_CODE_ADDRESS, 0)  # eco inválido
    return struct.pack(">BHH", 6, rt.IG4_COMMAND_CODE_ADDRESS, 1)


async def fake_read(_unit, address, count=1):
    return [0, 0x01FF]


async def fake_rpm(unit, address, count):
    return [ctl["rpm"]]


port._ig4_lab_snapshot_locked = fake_snapshot
port._ig4_lab_request_locked = fake_request
port._ig4_lab_read_locked = fake_read
port.read_registers_privileged = fake_rpm
bridge.bridges[15996] = port
LAB_REQ = (json.dumps({"confirm": rt.ig4_lab.CONFIRMATION, "action": "start",
                       "generator_id": GEN["id"], "device": 404}) + "\n").encode()


class Writer:
    def __init__(self):
        self.data = b""

    def write(self, data):
        self.data += data

    async def drain(self):
        pass

    def close(self):
        pass

    async def wait_closed(self):
        pass


async def lab_call():
    reader = asyncio.StreamReader()
    reader.feed_data(LAB_REQ)
    reader.feed_eof()
    writer = Writer()
    await rt.handle_ig4_lab_control(reader, writer)
    return json.loads(writer.data.decode())


def reset():
    bridge.COMMAND_STATE_FILE.write_text("{}", encoding="utf-8")
    bridge._command_outcomes.clear()
    ctl.update(writes=[], fc6_echo_ok=True, after_write_delay=0.0, state="ready", rpm=0)


async def main():
    # (3a) Confirmado: diário limpo, sem bloqueio.
    reset()
    r = await lab_call()
    assert r["state"] == "confirmed" and r["resendBlocked"] is False and r["written"] is True, r
    assert GEN["id"] not in bridge._load_command_outcomes()
    print("IG4 LAB confirmado: state=confirmed, diário limpo: OK")

    # (3b) Intertravamento antes da escrita: rejected sem escrita e sem bloqueio.
    reset()
    ctl["state"] = "notready"
    r = await lab_call()
    assert r["state"] == "rejected" and r["written"] is False and r["resendBlocked"] is False, r
    assert ctl["writes"] == [] and GEN["id"] not in bridge._load_command_outcomes()
    print("IG4 LAB recusado antes da escrita: rejected, 0 escritas, sem bloqueio: OK")

    # (2) Eco inválido depois da escrita: indeterminate + bloqueio no LAB e na produção (API).
    reset()
    ctl["fc6_echo_ok"] = False
    r = await lab_call()
    assert r["state"] == "indeterminate" and r["resendBlocked"] is True and r["written"] is True, r
    assert bridge._load_command_outcomes()[GEN["id"]]["state"] == "indeterminate"
    writes_before = list(ctl["writes"])
    r2 = await lab_call()
    assert r2["resendBlocked"] is True and ctl["writes"] == writes_before, r2
    prod_identity = bridge.command_identity("comap_privileged", GEN, 15996, 4)
    blocked = await bridge.resolve_resend_block(GEN["id"], prod_identity, "comap_privileged", GEN, port, 4)
    assert blocked is not None, "produção (API -> socket principal) deveria ver o bloqueio"
    print("IG4 LAB escrita + eco inválido: indeterminate, novo START LAB bloqueado (0 escritas) e "
          "caminho de produção do mesmo IG4 bloqueado: OK")

    # (1) Parada com START já escrito (feedback chegando depois da folga).
    reset()
    ctl["after_write_delay"] = 4.0
    server = await asyncio.start_server(
        bridge.tracked_control_handler("ig4-lab", rt.handle_ig4_lab_control), "127.0.0.1", 0
    )
    reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
    writer.write(LAB_REQ)
    await writer.drain()
    await asyncio.sleep(0.6)  # validações (0,15 s) e 1ª escrita feitas
    result = await bridge.stop_control_listener(server, "ig4-lab")
    line = await asyncio.wait_for(reader.readline(), 2)
    writer.close()
    r = json.loads(line)
    assert r["state"] == "indeterminate" and r["resendBlocked"] is True and r["reason"] == "shutdown", r
    assert result.get("indeterminate") == 1, result
    assert bridge._load_command_outcomes()[GEN["id"]]["state"] == "sent"
    lab_identity = bridge.command_identity(rt.IG4_LAB_JOURNAL_EXECUTOR, GEN, 15996, 4)
    pending = await bridge.resolve_resend_block(GEN["id"], lab_identity, "comap_privileged", GEN, port, 4)
    assert pending is not None and pending["stateRead"] is None, pending  # bloqueio efetivo
    lock = bridge._generator_command_locks[GEN["id"]]
    while lock.locked():  # executor termina: o diário recebe o desfecho real (confirmado)
        await asyncio.sleep(0.1)
    assert ctl["writes"] == [16, 6], ctl["writes"]
    print(f"Parada com START LAB já escrito: indeterminate + resendBlocked=true; diário 'sent' "
          f"bloqueia novo START (parada {result['elapsedMs']:.0f} ms): OK")


asyncio.run(main())
print("RC Geradores IG4 LAB no diário de comandos (RCG-07 Setor 4.7 / Q01 rev.41): OK")
