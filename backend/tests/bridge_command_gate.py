"""RCG-07 FAB-0089 (Q01 B5 / E01 N21): o socket de controle da bridge revalida a homologação.

O socket é 0660; um processo do grupo pode chamá-lo sem passar pela API. Antes, com
RC_ENABLE_IG4_PROD_CONTROL=1 e o IG4 na allowlist, a bridge executaria START/STOP do IG4 200
mesmo com capabilities.start/stop=false, commands {} e fieldState pendente no pack.
"""

import asyncio
import json
import os
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-bridge-gate-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "bridge-gate.db")
os.environ["RC_ENABLE_IG4_PROD_CONTROL"] = "1"
os.environ["RC_IG4_PROD_ALLOWLIST"] = "gen-933f3fc0da8a"
os.environ["RC_ENABLE_IG200_CONTROL"] = "1"

from app import bridge, db  # noqa: E402
from app.controller_library import list_controller_packs  # noqa: E402

bridge.ENABLE_IG4_PROD_CONTROL = True
bridge.ENABLE_IG200_CONTROL = True
db.init_db()

G202 = {
    "id": "gen-933f3fc0da8a", "tag": "G-202", "enabled": True, "controller_type": "COMAP",
    "controller_model": "InteliGen4 200", "transport": "reverse_tcp", "listen_port": 15003,
    "modbus_unit": 4, "rapid_device_num": 205,
}
IG200 = {**G202, "id": "gen-ig200", "tag": "GEN200", "controller_model": "InteliGen 200",
         "listen_port": 15001, "modbus_unit": 1, "rapid_device_num": 200}

# Resolvers aprovam tudo (cadastro, binding, firmware, framing): só o gate do pack decide.
bridge.resolve_ig4_prod = lambda generator_id, device: (G202, 15003, 4)
bridge.resolve_ig200 = lambda device: (IG200, 15001, 1)
executed = []


class FakePort:
    remote_writer = object()

    async def execute_privileged_command(self, executor, unit, action, password=None):
        executed.append((executor, unit, action))
        return {"ok": True, "accepted": True, "feedback_confirmed": True, "reason": "fake", "return_value": "0x1"}


bridge.bridges[15003] = FakePort()
bridge.bridges[15001] = FakePort()
bridge.db.add_event = lambda *args, **kwargs: None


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


async def call(request: dict) -> dict:
    reader = asyncio.StreamReader()
    reader.feed_data((json.dumps(request) + "\n").encode())
    reader.feed_eof()
    writer = Writer()
    await bridge.handle_control(reader, writer)
    return json.loads(writer.data.decode())


async def main():
    for action in ("start", "stop"):
        response = await call({"confirm": "REMOTE_CONTROL_CONFIRMED", "action": action,
                               "executor": "comap_privileged", "generator_id": G202["id"], "device": 205})
        assert response["ok"] is False and "capability de comando" in response["error"], response
    assert executed == [], executed
    print("Socket da bridge: START/STOP IG4 200 (G-202) recusados pelo pack com gate e allowlist "
          "ligados; nada executado: OK")

    response = await call({"confirm": "REMOTE_CONTROL_CONFIRMED", "action": "start",
                           "executor": "ig200_privileged", "device": 200})
    assert response.get("accepted") is True and executed == [("ig200_privileged", 1, "start")], (response, executed)
    print("Socket da bridge: IG200 homologado em campo segue executando: OK")


asyncio.run(main())

verdicts = {}
for pack in list_controller_packs():
    if pack.get("lifecycle") != "production":
        continue
    for action in ("start", "stop"):
        try:
            bridge.require_pack_command_homologation(pack, action)
            verdicts[(pack["model"], action)] = True
        except PermissionError:
            verdicts[(pack["model"], action)] = False
opened = {model for (model, _action), ok in verdicts.items() if ok}
assert opened == {"InteliGen 200", "InteliGen NT BaseBox", "InteliLite 4 AMF 25", "InteliCompact NT"}, opened
assert not verdicts[("IG4 200", "start")] and not verdicts[("IG4 200", "stop")]
print("Política na bridge (mesma da API): liberado só IG200, BaseBox, IL4 AMF 25, ICNT: OK")

base = {
    "capabilities": {"start": True},
    "commands": {"start": {}},
    "homologationCandidates": {"start": {"fieldState": "field_validated"}},
}
bridge.require_pack_command_homologation(base, "start")
for label, pack in {
    "pack ausente": None,
    "capability off": {**base, "capabilities": {"start": False}},
    "commands vazio": {**base, "commands": {}},
    "fieldState pending": {**base, "homologationCandidates": {"start": {"fieldState": "pending"}}},
    "fieldState ausente": {**base, "homologationCandidates": {}},
}.items():
    try:
        bridge.require_pack_command_homologation(pack, "start")
        raise AssertionError(label)
    except PermissionError:
        pass
print("Cada condição faltante bloqueia sozinha na bridge: OK")
print("RC Geradores gate de homologação no socket da bridge (FAB-0089 B5/N21): OK")
