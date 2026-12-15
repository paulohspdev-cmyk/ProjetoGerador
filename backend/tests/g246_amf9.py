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
        ("fuel_level_l", 1040, 259, 259),
        ("run_hours", 1265, 4077, 407.7),
        ("number_starts", 1267, 248, 248),
    ]:
        assert registers[key]["address"] == address
        assert round(registers[key]["scale"] * raw, 2) == expected


if __name__ == "__main__":
    test_amf9()
