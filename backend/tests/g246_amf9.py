"""Regression checks for G-246. No network or controller access required."""
import hashlib
import json
from pathlib import Path
from xml.etree import ElementTree

import jsonschema

ROOT = Path(__file__).resolve().parents[2]
PACK = ROOT / "controllers/production/comap/intelilite4-amf9"


def test_amf9():
    pack = json.loads((PACK / "manifest.json").read_text())
    schema = json.loads((ROOT / "controllers/schema/controller-pack-v4.schema.json").read_text())
    jsonschema.validate(pack, schema)
    mapping = pack["mapping"]
    assert hashlib.sha256((PACK / mapping["sourceFile"]).read_bytes()).hexdigest() == mapping["sourceSha256"]
    assert mapping["readOnly"] and pack["commands"] == {}
    assert {k for k, v in pack["capabilities"].items() if v} == {"telemetry"}
    xml = ElementTree.parse(ROOT / pack["rapid"]["template"])
    assert not xml.findall(".//Cmd") and xml.findtext("Options/ZeroAddr") == "true"
    channels = {c["tagCode"]: c for c in pack["rapid"]["channels"]}
    registers = mapping["registers"]
    assert len(channels) == len(registers) == len(xml.findall(".//Elem"))
    for group in xml.findall(".//ElemGroup"):
        addr = int(group.attrib["address"])
        fc = {"HoldingRegisters": 3, "DiscreteInputs": 2}[group.attrib["dataBlock"]]
        for elem in group:
            assert elem.attrib["readOnly"] == "true"
            c = channels.pop(elem.attrib["tagCode"])
            r = registers[c["key"]]
            assert (r["address"], r["scale"], r["readFunctions"]) == (addr, c["scale"], [fc])
            assert r["count"] == (2 if elem.attrib["type"] == "int" else 1)
            addr += r["count"]
    assert not channels
    for key, address, raw, expected in [
        ("battery_voltage", 1036, 123, 12.3),
        ("oil_pressure", 1038, 1, 0.1),
        ("coolant_temperature", 1039, 377, 37.7),
        ("fuel_level", 1040, 259, 259),
        ("run_hours", 1265, 4077, 407.7),
        ("number_starts", 1267, 248, 248),
    ]:
        assert registers[key]["address"] == address
        assert round(registers[key]["scale"] * raw, 2) == expected


def test_mains_telemetry_contract():
    """Rede da concessionária: endereços confirmados no anexo modbus Amf 09-.txt."""
    pack = json.loads((PACK / "manifest.json").read_text())
    regs = pack["mapping"]["registers"]
    assert regs["mcb_closed"]["address"] == 1 and regs["mcb_closed"]["readFunctions"] == [2]
    assert (regs["mains_frequency"]["address"], regs["mains_frequency"]["scale"]) == (1029, 0.1)
    expected = {"mains_voltage_l1": 1030, "mains_voltage_l2": 1031, "mains_voltage_l3": 1032,
                "mains_voltage_l1_l2": 1033, "mains_voltage_l2_l3": 1034, "mains_voltage_l3_l1": 1035}
    for key, address in expected.items():
        assert (regs[key]["address"], regs[key]["scale"], regs[key]["readFunctions"]) == (address, 1, [3])
    # Rede OK (bit 44) intencionalmente fora desta etapa: falta chave canônica aprovada.
    assert "mains_ok" not in regs and 44 not in [r["address"] for r in regs.values()]
    # Canais existentes preservados
    assert regs["frequency"]["address"] == 1017 and regs["gcb_closed"]["address"] == 0
    # Mapa de origem contém as linhas usadas
    mapa = (PACK / pack["mapping"]["sourceFile"]).read_text(encoding="utf-8")
    for line in ("00001 Value 8235", "01029 8211 Frequência da Rede", "01035 9633 Tensão L3-L1 da Rede"):
        assert line in mapa, line
    # Escala de frequência aplicada uma única vez: canal e registrador iguais, sem escala no XML
    chan = {c["key"]: c for c in pack["rapid"]["channels"]}
    assert chan["mains_frequency"]["scale"] == regs["mains_frequency"]["scale"] == 0.1
    xml = ElementTree.parse(ROOT / pack["rapid"]["template"])
    assert all("scale" not in e.attrib for e in xml.iter("Elem"))
    assert pack["commands"] == {} and not any(v for k, v in pack["capabilities"].items() if k != "telemetry")


if __name__ == "__main__":
    test_amf9()
    test_mains_telemetry_contract()
