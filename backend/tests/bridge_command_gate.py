"""RCG-07 FAB-0089 (Q01 B5 / E01 N21): o socket de controle da bridge revalida a homologação.

O socket é 0660; um processo do grupo pode chamá-lo sem passar pela API. Antes, com
RC_ENABLE_IG4_PROD_CONTROL=1 e o IG4 na allowlist, a bridge executaria START/STOP do IG4 200
mesmo com capabilities.start/stop=false, commands {} e fieldState pendente no pack.
"""

import asyncio
import json
import os
import tempfile
import time
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-bridge-gate-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "bridge-gate.db")
os.environ["RC_ENABLE_IG4_PROD_CONTROL"] = "1"
os.environ["RC_IG4_PROD_ALLOWLIST"] = "gen-933f3fc0da8a"
os.environ["RC_ENABLE_IG200_CONTROL"] = "1"
os.environ.pop("RC_FIELD_VALIDATION_WINDOWS", None)

from app import bridge, db  # noqa: E402
from app.controller_library import list_controller_packs, pack_for_model  # noqa: E402

bridge.ENABLE_IG4_PROD_CONTROL = True
bridge.ENABLE_IG200_CONTROL = True
db.init_db()
bridge.init_command_journal(confirm=True)  # diário: ato explícito do instalador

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
        bridge.authorize_command_write()  # como os executores reais, antes da 1ª escrita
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
assert opened == {"InteliGen 200"}, opened
assert not verdicts[("IG4 200", "start")] and not verdicts[("IG4 200", "stop")]
print("Política na bridge em operação normal (mesma da API): liberado só IG200; BaseBox/IL4/ICNT "
      "pendentes bloqueados (H05): OK")

# Modo de validação em campo pelo socket: BaseBox só executa com janela do próprio gerador, e
# cada uso é auditado antes da escrita; falha de auditoria = nada executado.
from datetime import datetime, timezone  # noqa: E402

BASEBOX = {"id": "gen-basebox", "tag": "G-BB", "controller_model": "InteliGen NT BaseBox",
           "listen_port": 502, "modbus_unit": 1}
bridge.ENABLE_IGNT_BASEBOX_CONTROL = True
bridge.resolve_ignt_basebox_control = lambda generator_id, device: BASEBOX
direct = []
executor_delay = {"seconds": 0.0}


async def fake_direct(generator, command, action):
    await asyncio.sleep(executor_delay["seconds"])  # espera pela exclusão / intertravamentos
    bridge.authorize_command_write()  # como os executores reais, antes da 1ª escrita de efeito
    direct.append((generator["id"], action))
    return {"ok": True, "accepted": True, "feedback_confirmed": True, "reason": "fake"}


bridge.run_exclusive_direct_command = fake_direct
audits = []
bridge.db.add_audit = lambda *args: audits.append(args)
request = {"confirm": "REMOTE_CONTROL_CONFIRMED", "action": "start",
           "executor": "ignt_basebox_privileged", "generator_id": "gen-basebox", "device": 300}
os.environ.pop("RC_FIELD_VALIDATION_WINDOWS", None)
response = asyncio.run(call(request))
assert response["ok"] is False and "modo de validação em campo" in response["error"] and direct == [], response
expiry = datetime.fromtimestamp(time.time() + 3600, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
os.environ["RC_FIELD_VALIDATION_WINDOWS"] = f"gen-outro@{expiry}"
response = asyncio.run(call(request))
assert response["ok"] is False and direct == [], response
os.environ["RC_FIELD_VALIDATION_WINDOWS"] = f"gen-basebox@{expiry}"
response = asyncio.run(call(request))
assert response.get("accepted") is True and direct == [("gen-basebox", "start")], (response, direct)
assert len(audits) == 1 and audits[0][1] == "command_start_field_validation_mode", audits


def broken_audit(*args):
    raise RuntimeError("database is locked")


bridge.db.add_audit = broken_audit
response = asyncio.run(call(request))
assert response["ok"] is False and "auditoria" in response["error"] and len(direct) == 1, response
os.environ.pop("RC_FIELD_VALIDATION_WINDOWS")
print("Socket da bridge: BaseBox pendente só executa com janela do próprio gerador; uso auditado "
      "antes da escrita; falha de auditoria = nada executado: OK")

# Revisão Q01 05: janela que vence ENQUANTO o executor espera não pode permitir a escrita.
bridge.db.add_audit = lambda *args: audits.append(args)
audits.clear()
short = datetime.fromtimestamp(int(time.time()) + 1, timezone.utc)
os.environ["RC_FIELD_VALIDATION_WINDOWS"] = f"gen-basebox@{short.strftime('%Y-%m-%dT%H:%M:%SZ')}"
executor_delay["seconds"] = max(0.0, short.timestamp() - time.time()) + 0.3
before = list(direct)
response = asyncio.run(call(request))
assert response["ok"] is False and "modo de validação em campo" in response["error"], response
assert direct == before and audits == [], (direct, audits)
executor_delay["seconds"] = 0.0
os.environ.pop("RC_FIELD_VALIDATION_WINDOWS")
print("Janela que vence durante a espera do executor: escrita recusada no ponto da escrita, sem "
      "efeito e sem auditoria de uso: OK")

# Escrita fora de uma intenção autorizada pelo socket é recusada (fail-closed).
try:
    bridge.authorize_command_write()
    raise AssertionError("escrita sem escopo deveria ser recusada")
except PermissionError as exc:
    assert "intenção autorizada" in str(exc), exc
print("Escrita de comando sem escopo de autorização do socket: recusada: OK")

# Cada executor real chama o checkpoint antes da 1ª escrita (IG200: senha FC06 opcional; demais:
# FC16 do argumento de comando), sem await entre o checkpoint e essa escrita.
import inspect  # noqa: E402

for function, first_write in (
    (bridge.BridgePort.ig200_command, "write_single_pdu(IG200_PASSWORD_ADDRESS"),
    (bridge.BridgePort.ig4_command, "write_multiple_u32_pdu(IG4_COMMAND_ARGUMENT_ADDRESS"),
    (bridge.BridgePort.icnt_command, "write_multiple_u32_pdu(ICNT_COMMAND_ARGUMENT_ADDRESS"),
    (bridge.il4_amf25_command, "write_multiple_u32_pdu(IL4_AMF25_COMMAND_ARGUMENT_ADDRESS"),
    (bridge.ignt_basebox_command, "write_multiple_u32_pdu(IGNT_BB_COMMAND_ARGUMENT_ADDRESS"),
):
    source = inspect.getsource(function)
    write_at = source.index(first_write)
    first_any_write = min(i for i in (source.find("write_single_pdu("), source.find("write_multiple_u32_pdu("))
                          if i != -1)
    if function is not bridge.ignt_basebox_command:  # BaseBox: AccessCode é autenticação (_ignt_access_pdu)
        assert first_any_write == write_at, (function.__name__, "há escrita antes do checkpoint")
    check_at = source.rfind("await authorize_command_write_async()", 0, write_at)  # FAB-0109 M2
    assert check_at != -1, function.__name__
    between = source[check_at + len("await authorize_command_write_async()"):write_at]
    assert "await" not in between.replace("await _ignt_tcp_request(", "").replace(
        "await self.request_locked(", "").replace("await self._icnt_request_locked(", ""), (
        function.__name__, between)
print("Os 5 executores chamam authorize_command_write imediatamente antes da 1ª escrita: OK")

# Revisão Q01 09 (contraprova): auditoria mais lenta que a janela restante -> nada autorizado.
import time as _time  # noqa: E402

expiry_epoch = int(_time.time()) + 1
os.environ["RC_FIELD_VALIDATION_WINDOWS"] = (
    f"gen-basebox@{datetime.fromtimestamp(expiry_epoch, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}"
)
slow_audits = []


def slow_audit(*args):
    _time.sleep(max(0.0, expiry_epoch - _time.time()) + 0.1)  # grava DEPOIS de a janela vencer
    slow_audits.append(args)


bridge.db.add_audit = slow_audit
with bridge.command_authorization_scope(pack_for_model("InteliGen NT BaseBox"), "start", BASEBOX):
    try:
        bridge.authorize_command_write()
        raise AssertionError("janela vencida durante a auditoria não pode autorizar")
    except PermissionError as exc:
        assert "venceu durante a autorização" in str(exc), exc
assert len(slow_audits) == 1
os.environ.pop("RC_FIELD_VALIDATION_WINDOWS")
print("Janela que vence durante a auditoria: reavaliada depois dela, nada autorizado: OK")

# Revisão Q01 09: IG200 com senha — nenhuma escrita (nem a senha FC06) sem autorização.
from types import SimpleNamespace  # noqa: E402

pdus = []


async def record_request(unit, pdu):
    pdus.append(bytes(pdu))
    return bytes([3, 2, 0, 0])  # leitura de RPM = 0


fake_ig200 = SimpleNamespace(remote_lock=asyncio.Lock(), request_locked=record_request)
try:
    asyncio.run(bridge.BridgePort.ig200_command(fake_ig200, 1, "start", password=1234))
    raise AssertionError("IG200 sem escopo não pode escrever")
except PermissionError:
    pass
assert [pdu[0] for pdu in pdus] == [3], pdus  # só a leitura de RPM; nenhuma FC06/FC16
print("IG200 com senha: checkpoint antes da senha FC06; sem autorização nada é escrito: OK")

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

# Auditoria de comando fora do event loop (FAB-0109 M2): teste encadeado (processo separado, returncode checado).
import subprocess as _fab0109_subprocess  # noqa: E402
import sys as _fab0109_sys  # noqa: E402

_fab0109 = _fab0109_subprocess.run(
    [_fab0109_sys.executable, str(Path(__file__).resolve().parent / "bridge_audit_off_loop.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_fab0109_subprocess.PIPE,
    stderr=_fab0109_subprocess.STDOUT, text=True, timeout=300, check=False,
)
assert _fab0109.returncode == 0, _fab0109.stdout
print("Auditoria de comando fora do event loop (FAB-0109 M2): OK")
