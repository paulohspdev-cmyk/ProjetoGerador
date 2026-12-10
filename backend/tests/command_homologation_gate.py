"""RCG-07 FAB-0089 (Q01 B5 / E01 N21): START/STOP só com homologação declarada no próprio pack.

Antes: com RC_ENABLE_IG4_PROD_CONTROL=1 e o gerador na RC_IG4_PROD_ALLOWLIST, o ramo
ig4_prod aceitava START/STOP do IG4 200 (G-202/G-203) só porque
homologationCandidates.documented=true, ignorando capabilities.start/stop=false,
commands {} e fieldState pendente. Agora todo ramo exige capability ligada, contrato em
commands e fieldState de validação em campo registrado; o gate de ambiente sozinho não libera.
"""

import asyncio
import os
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-command-gate-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "command-gate.db")
os.environ["RC_ENABLE_IG200_CONTROL"] = "0"
os.environ["RC_ENABLE_IG4_PROD_CONTROL"] = "1"
os.environ["RC_IG4_PROD_ALLOWLIST"] = "gen-933f3fc0da8a,gen-cf7f82dd398a"

from app import control  # noqa: E402
from app.controller_library import list_controller_packs, pack_for_model  # noqa: E402

# Binding e inventário são validados por outros testes; aqui só isolamos o gate do pack.
control._validated_binding = lambda generator: {"status": "field_validated"}
control._validated_controller_firmware = lambda generator, pack: "fw"

G202 = {
    "id": "gen-933f3fc0da8a", "tag": "G-202", "enabled": True, "controller_type": "COMAP",
    "controller_model": "InteliGen4 200", "transport": "reverse_tcp", "listen_port": 15003,
    "modbus_unit": 4, "rapid_device_num": 205,
}
G203 = {**G202, "id": "gen-cf7f82dd398a", "tag": "G-203", "modbus_unit": 3, "rapid_device_num": 206}

# 1) Cenário real da VM (gate ligado + allowlist com G-202/G-203): START e STOP BLOQUEADOS.
for generator in (G202, G203):
    for action in ("start", "stop"):
        try:
            control.command_contract(generator, action)
            raise AssertionError(f"{generator['tag']} {action} não pode ser aceito")
        except ValueError as exc:
            assert "capability" in str(exc) and "desligada" in str(exc), exc
print("IG4 200 (G-202/G-203) com gate de ambiente e allowlist: START/STOP bloqueados pelo pack: OK")

# 2) Nada chega ao socket da bridge.
sent = []


async def fake_send(payload, wait_seconds):
    sent.append(payload)
    return {"ok": True}


control._send_or_pending = fake_send
for action in ("start", "stop"):
    try:
        asyncio.run(control.send_homologated_command(G202, action))
        raise AssertionError("send_homologated_command deveria bloquear")
    except ValueError:
        pass
assert sent == [], sent
print("IG4 200: nenhum comando enviado ao socket de controle: OK")

# 3) Regra por pack, sobre TODOS os packs de produção do repositório (tabela de política).
verdicts = {}
for pack in list_controller_packs():
    if pack.get("lifecycle") != "production":
        continue
    for action in ("start", "stop"):
        try:
            control.require_pack_command_homologation(pack, action)
            verdicts[(pack["model"], action)] = "liberado"
        except ValueError:
            verdicts[(pack["model"], action)] = "bloqueado"
expected_open = {"InteliGen 200", "InteliGen NT BaseBox", "InteliLite 4 AMF 25", "InteliCompact NT"}
for (model, action), verdict in sorted(verdicts.items()):
    capabilities = pack_for_model(model)["capabilities"]
    should_open = any(model.casefold() == item.casefold() for item in expected_open)
    assert (verdict == "liberado") == should_open, (model, action, verdict, capabilities)
    assert verdict == "bloqueado" or capabilities.get(action) is True
print("Política por pack: liberado só IG200, BaseBox, IL4 AMF25 e ICNT (capability + commands + "
      f"fieldState); {sum(v == 'bloqueado' for v in verdicts.values())} combinações bloqueadas: OK")

# 4) Cada condição isolada bloqueia sozinha (pack sintético).
base = {
    "capabilities": {"start": True},
    "commands": {"start": {"executor": "comap_privileged", "transport": "reverse_tcp"}},
    "homologationCandidates": {"start": {"documented": True, "fieldState": "field_validated"}},
}
control.require_pack_command_homologation(base, "start")
cases = {
    "capability desligada": {**base, "capabilities": {"start": False}},
    "capability ausente": {**base, "capabilities": {}},
    "commands vazio": {**base, "commands": {}},
    "fieldState pendente": {**base, "homologationCandidates": {"start": {"documented": True, "fieldState": "pending"}}},
    "fieldState lab": {**base, "homologationCandidates": {"start": {"documented": True, "fieldState": "lab_path_prepared_field_validation_pending"}}},
    "fieldState ausente": {**base, "homologationCandidates": {}},
    "capability string": {**base, "capabilities": {"start": "true"}},
}
for label, pack in cases.items():
    try:
        control.require_pack_command_homologation(pack, "start")
        raise AssertionError(f"{label} deveria bloquear")
    except ValueError:
        pass
print(f"Cada condição faltante bloqueia sozinha ({len(cases)} casos); pack completo libera: OK")

# 5) Ramo normal (IG200 field_validated) continua com contrato válido.
ig200 = {
    "id": "gen-ig200", "tag": "GEN200", "enabled": True, "controller_type": "COMAP",
    "controller_model": "InteliGen 200", "transport": "reverse_tcp", "listen_port": 15001,
    "modbus_unit": 1, "rapid_device_num": 200,
}
_pack, contract = control.command_contract(ig200, "start")
assert contract["executor"] == "ig200_privileged", contract
print("IG200 homologado em campo: contrato START mantido: OK")
print("RC Geradores gate de homologação de comando no pack (FAB-0089 Q01 B5/N21): OK")
