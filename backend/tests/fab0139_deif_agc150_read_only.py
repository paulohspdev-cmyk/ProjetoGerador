"""FAB-0139: pack DEIF AGC 150 (controlador GEN) é estritamente somente leitura.

  1) mapa: os 15 registradores FC04 da planilha DEIF 4189341212, coluna GEN, iguais no manifesto,
     no template Rapid e nos canais; template sem nenhum comando e sem elemento de escrita;
  2) comandos: TODAS as ações recusadas, mesmo com o id do gerador em todas as allowlists, todos os
     executores ligados e janela de validação em campo aberta (o G-1001 reusa o id de um InteliLite 4
     que está em RC_IL4_AMF25_CONTROL_ALLOWLIST);
  3) adulterar o pack (capability e contrato do InteliLite 4) não abre comando: o pack deixa de ser
     de produção e continua recusado.
"""

import copy
import os
import tempfile
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-agc150-", ignore_cleanup_errors=True)
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "agc.db")

GID = "gen-agc150-ensaio"
for name in ("IL4_AMF25", "IGNT_BASEBOX", "ICNT"):
    os.environ[f"RC_ENABLE_{name}_CONTROL"] = "1"
    os.environ[f"RC_{name}_CONTROL_ALLOWLIST"] = GID
for name in ("IG4_PROD", "IG4_LAB", "DSE_LAB"):
    os.environ[f"RC_ENABLE_{name}_CONTROL"] = "1"
    os.environ[f"RC_{name}_ALLOWLIST"] = GID
os.environ["RC_FIELD_VALIDATION_WINDOWS"] = (
    f"{GID}@{(datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}")

from app import control, controller_library as library, rapid  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
MODELS = ("AGC 150", "DEIF AGC 150", "AGC150GEN")
EXPECTED = {
    "voltage_l1_l2": (501, 1, "V"), "voltage_l2_l3": (502, 1, "V"), "voltage_l3_l1": (503, 1, "V"),
    "voltage_l1": (504, 1, "V"), "voltage_l2": (505, 1, "V"), "voltage_l3": (506, 1, "V"),
    "frequency": (507, 0.01, "Hz"),
    "current_l1": (513, 1, "A"), "current_l2": (514, 1, "A"), "current_l3": (515, 1, "A"),
    "power_kw": (519, 1, "kW"), "battery_voltage": (567, 0.1, "V"), "rpm": (576, 1, "rpm"),
    "run_hours": (554, 1, "h"), "alarm_count": (558, 1, None),
}
INT32 = {"run_hours"}  # INT32s ABCD: palavra alta primeiro, o padrão do driver sem byteOrder

# 1) mapa
pack = library.pack_for_model("AGC 150")
assert pack and pack["packId"] == "deif/agc150-gen" and pack["lifecycle"] == "production", pack
assert library.pack_is_production_ready(pack) and pack["validation"]["field"] is False
assert all(library.pack_for_model(m)["packId"] == pack["packId"] for m in MODELS)
registers = pack["mapping"]["registers"]
assert {k: (v["address"], v["scale"], v.get("unit")) for k, v in registers.items()} == EXPECTED
assert all((v["type"], v["count"]) == (("int32", 2) if k in INT32 else ("int16", 1)) for k, v in registers.items())
assert "homologad" not in pack["validation"]["promotionDecision"].lower() and pack["validation"]["pending"]
assert pack["mapping"]["readFunctions"] == [4] and pack["mapping"]["readOnly"] is True
assert {c["key"]: c["scale"] for c in pack["rapid"]["channels"]} == {k: v[1] for k, v in EXPECTED.items()}
assert all(c["tagCode"] == c["key"] for c in pack["rapid"]["channels"])
template = ET.parse(ROOT / pack["rapid"]["template"]).getroot()
assert template.findtext("Options/ZeroAddr") == "true" and template.findtext("Options/DecAddr") == "true"
found = {}
for group in template.findall("ElemGroups/ElemGroup"):
    element, = group.findall("Elem")
    assert (group.get("dataBlock"), element.get("type"), element.get("readOnly")) == (
        "InputRegisters", "int" if element.get("tagCode") in INT32 else "short", "true"), group.attrib
    assert element.get("byteOrder") is None
    found[element.get("tagCode")] = int(group.get("address"))
assert found == {k: v[0] for k, v in EXPECTED.items()}, found
assert not template.findall(".//Cmd") and len(template.find("Cmds")) == 0, "template com comando"
print("1) mapa FC04 GEN igual no manifesto, template e canais; sem comando no template: OK")

# 2) comandos
generator = {
    "id": GID, "tag": "G-AGC", "enabled": 1, "controller_type": "GENERIC", "controller_model": "AGC 150",
    "transport": "modbus_tcp_direct", "host": "192.0.2.12", "listen_port": 502, "modbus_unit": 1,
    "rapid_device_num": 900,
}
assert set(library.COMMAND_CAPABILITIES) <= set(control.COMMAND_ACTIONS) | {"paralleling"}


def assert_blocked(label):
    for model in MODELS:
        for ctype in ("GENERIC", "DEIF", "COMAP", "DSE"):
            target = {**generator, "controller_model": model, "controller_type": ctype}
            effective = rapid._effective_capabilities(target, "online", True)
            for action in sorted(set(library.COMMAND_CAPABILITIES) | set(control.COMMAND_ACTIONS)):
                assert effective.get(action, False) is False, (label, model, ctype, action)
                try:
                    control.command_contract(target, action)
                except ValueError:
                    continue
                raise AssertionError(f"{label}: {action} liberado para {model}/{ctype}")


assert pack["commands"] == {} and not pack.get("homologationCandidates")
assert all(pack["capabilities"][action] is False for action in library.COMMAND_CAPABILITIES)
assert rapid._effective_capabilities(generator, "online", True)["telemetry"] is True
assert_blocked("pack publicado")
print("2) todas as ações recusadas com allowlists, executores e janela de campo abertos: OK")

# 3) pack adulterado
il4 = library.pack_for_model("InteliLite 4 AMF 25")
forged = {k: v for k, v in copy.deepcopy(pack).items() if k != "lifecycle"}
for action in ("start", "stop"):
    forged["capabilities"][action] = True
    forged["commands"][action] = copy.deepcopy(il4["commands"][action])
forged["homologationCandidates"] = copy.deepcopy(il4["homologationCandidates"])
forged["validation"].update(lab=True, commandSafety=il4["validation"].get("commandSafety", ""))
assert not library._documented_read_only_production_contract(forged)
assert not library._documented_allowlisted_first_command_contract(forged)
forged["lifecycle"] = "invalid_production"  # o que _read_manifest atribui quando nenhum contrato vale
control.pack_for_model = rapid.pack_for_model = lambda model: forged
assert_blocked("pack adulterado")
print("3) pack adulterado com START/STOP do InteliLite 4 perde a produção e segue recusado: OK")
print("RC Geradores DEIF AGC 150 somente leitura (FAB-0139): OK")
