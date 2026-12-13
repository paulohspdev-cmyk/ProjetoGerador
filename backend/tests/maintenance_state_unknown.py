"""RCG-08 F06-02: plano de manutenção só é "ok" quando TODOS os critérios estão comprovados.

Antes: plano com horas + dias, horímetro desconhecido e prazo em dias folgado -> "ok".
O critério de horas não comprovado era ignorado (desconhecido virava sucesso).
Regra: due > warning > unknown (algum critério não comprovado) > ok.
"""
import os
import tempfile
import time
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-maint-unknown-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "maint-unknown.db")
os.environ["RC_ENABLE_IG200_CONTROL"] = "0"

from app import config, db, industrial_store  # noqa: E402

assert Path(config.DB_FILE).resolve().is_relative_to(Path(tmp.name).resolve()), config.DB_FILE
db.init_db()
industrial_store.init_industrial_db()
gen = db.create_generator(
    {"tag": "GEN901", "name": "Teste", "customer": "", "site": "S", "controller_type": "COMAP",
     "controller_model": "InteliGen 200", "transport": "reverse_tcp", "host": "",
     "listen_port": 15901, "modbus_unit": 2, "rapid_device_num": 901, "enabled": True},
    actor="test",
)


def state(live_patch, **plan_fields):
    plan = industrial_store.create_maintenance_plan(
        {"generator_id": gen["id"], "name": f"p{len(plan_fields)}{id(plan_fields)}", **plan_fields},
        "admin@test",
    )
    live = [{**gen, "status": "online", "availableMetrics": [], "runHours": None, **live_patch}]
    return next(r for r in industrial_store.maintenance_status(live) if r["id"] == plan["id"])["state"]


# 1. horas desconhecidas + dias folgados -> unknown (antes: ok)
assert state({}, interval_hours=250, last_service_hours=1000, interval_days=365) == "unknown"
print("1) horímetro não comprovado + dias folgados = unknown: OK")
# 2. horas desconhecidas + dias vencidos -> due (o comprovado ruim prevalece)
assert state({}, interval_hours=250, last_service_hours=1000, interval_days=1,
             last_service_at=int(time.time()) - 10 * 86400) == "due"
print("2) dias vencidos prevalecem sobre horas desconhecidas = due: OK")
# 3. horas comprovadas folgadas + dias folgados -> ok
assert state({"availableMetrics": ["run_hours"], "runHours": 1010},
             interval_hours=250, last_service_hours=1000, interval_days=365) == "ok"
print("3) todos os critérios comprovados e folgados = ok: OK")
# 4. só horas, desconhecidas -> unknown (comportamento anterior preservado)
assert state({}, interval_hours=250, last_service_hours=1000) == "unknown"
# 5. só horas, sem last_service_hours -> unknown
assert state({"availableMetrics": ["run_hours"], "runHours": 1010}, interval_hours=250) == "unknown"
print("4-5) só horas sem prova = unknown: OK")
print("RCG-08 F06-02 manutenção: desconhecido ≠ ok: OK")
