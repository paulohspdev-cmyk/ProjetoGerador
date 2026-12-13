"""RCG-08 F06-03 (decisão M01): sem canal de alarme, a API envia alarms=None, nunca 0.

Antes: rapid._frontend_generator enviava alarms=0 quando não havia alarm_count nem
alarm_active (ausência virava zero). Agora:
- alarm_count lido -> a contagem (0 é prova de ausência de alarme);
- só alarm_active (DSE, derivado do bitfield) -> 1/0;
- nenhum dos dois -> None (N/D na UI).
"""
import os
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-alarms-null-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "alarms-null.db")
os.environ["RC_IBCOM_WEB_STATUS_FILE"] = str(Path(tmp.name) / "ibcom.json")

from app import config, rapid  # noqa: E402

assert Path(config.DB_FILE).resolve().is_relative_to(Path(tmp.name).resolve()), config.DB_FILE

GEN = {"id": "gen-900", "tag": "G-900", "enabled": 1, "controller_type": "COMAP",
       "controller_model": "InteliGen 200", "listen_port": 15900}


def card(values, status="online"):
    return rapid._frontend_generator(
        GEN, dict(values), status, defined=sorted(values), configured_metrics=sorted(values),
        binding_present=True,
        health={"transport": "connected", "controller": "responding", "telemetry": "fresh"},
        telemetry_at=1, telemetry_stale=False,
    )


base = {"rpm": 1800, "battery_voltage": 24.1}
assert card(base)["alarms"] is None, card(base)["alarms"]
assert card({}, "offline")["alarms"] is None
print("1) sem alarm_count nem alarm_active = None (N/D), nunca 0: OK")
assert card({**base, "alarm_count": 0})["alarms"] == 0
assert card({**base, "alarm_count": 3})["alarms"] == 3
print("2) alarm_count lido = contagem; 0 é prova de ausência de alarme: OK")
assert card({**base, "alarm_active": 0})["alarms"] == 0
assert card({**base, "alarm_active": 1})["alarms"] == 1
print("3) só alarm_active (derivado) = 1/0: OK")
print("RCG-08 F06-03 alarms ausente = None: OK")
