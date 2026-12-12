"""RCG-08 F05-02 (Q01 rev 101): sentinela documentada do InteliGen 200 = N/D, nunca número.

Fonte: controllers/production/comap/inteligen-200/MODBUS_EXPORT.md ("0x8000 em 16 bits e
0x80000000 em 32 bits são tratados como N/D") e manifest.json ("notes").
Antes: rpm/V/Hz/A não estavam em _COMAP_SENTINEL_KEYS, então 0x8000 virava 32768 V/A/RPM
ou 3276,8 Hz (escala 0,1).
"""
import json
import os
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-ig200-sentinel-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "ig200.db")
os.environ["RC_IBCOM_WEB_STATUS_FILE"] = str(Path(tmp.name) / "ibcom.json")

from app import rapid  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
PACK = ROOT / "controllers/production/comap/inteligen-200"
manifest = json.loads((PACK / "manifest.json").read_text(encoding="utf-8"))
assert "0x8000/0x80000000 são N/D" in manifest["notes"]
assert "`0x8000` em 16 bits e `0x80000000` em 32 bits são tratados como **N/D**" in (
    PACK / "MODBUS_EXPORT.md").read_text(encoding="utf-8")
registers = manifest["modbusMapping"]["registers"]

# 1. guarda de deriva: todo canal de medição do pack fica coberto (lista IG200 ou lista ComAp geral)
expected = {k for k in registers if not k.endswith("_raw")} - rapid._COMAP_SENTINEL_KEYS
assert rapid._IG200_SENTINEL_KEYS == expected, sorted(rapid._IG200_SENTINEL_KEYS ^ expected)
print("1) todo canal de medição do manifest IG200 coberto pela regra de sentinela: OK")

IG200 = {"controller_type": "COMAP", "controller_model": "InteliGen 200"}
for key, reg in registers.items():
    if key.endswith("_raw"):
        continue
    sentinel = 0x80000000 if reg["type"] in {"uint", "int"} else (0x8000 if reg["type"] == "ushort" else -0x8000)
    assert rapid._is_undefined_raw(IG200, key, sentinel), (key, sentinel)
    assert not rapid._is_undefined_raw(IG200, key, 0), (key, "zero físico")
    assert not rapid._is_undefined_raw(IG200, key, 1), key
print("2) IG200: sentinela por métrica = N/D; zero físico e valor comum preservados: OK")

for alias in ("IG200", "ig 200", "ComAp InteliGen 200", "  InteliGen   200 "):
    assert rapid._is_undefined_raw({"controller_type": "COMAP", "controller_model": alias}, "rpm", 0x8000), alias
assert not rapid._is_undefined_raw(IG200, "rpm", 32767)
assert not rapid._is_undefined_raw(IG200, "engine_state_raw", 0x8000)  # palavra de estado fora
print("3) aliases do pack reconhecidos; 32767 e *_raw não filtrados: OK")

# 4. sem generalizar: outro ComAp sem documentação mantém o comportamento anterior
for model in ("InteliLite 4 AMF 25", "InteliCompact NT", "IG-NT"):
    g = {"controller_type": "COMAP", "controller_model": model}
    for key in ("rpm", "frequency", "voltage_l1", "current_l1"):
        assert not rapid._is_undefined_raw(g, key, 0x8000), (model, key)
    assert rapid._is_undefined_raw(g, "fuel_level", 0x8000)  # regra antiga preservada
print("4) outros ComAp: comportamento anterior preservado (sem generalizar): OK")
print("RCG-08 F05-02 IG200 sentinela = N/D: OK")
