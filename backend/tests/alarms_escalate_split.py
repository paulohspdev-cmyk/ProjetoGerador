"""RCG-06 FAB-0071 Q01 R5: escalonamento sem escrita de alarmes.

O worker operacional chamava process_escalations(), que gravava alarmes via
refresh_observed_alarms() SEM geração de escritor e fora da preservação de pendentes.
escalate_active_alarms() só lê os alarmes já gravados (pelo worker guardado pela barreira)
e grava escalation_runs/notificações.
"""

import os
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-alarms-escalate-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "alarms-escalate.db")
os.environ["RC_ENABLE_IG200_CONTROL"] = "0"

from app import db, industrial_store, platform_store  # noqa: E402

db.init_db()
platform_store.init_platform_db()
industrial_store.init_industrial_db()
generator = db.create_generator(
    {"tag": "GEN001", "name": "G1", "customer": "", "site": "S", "controller_type": "COMAP",
     "controller_model": "InteliGen 200", "transport": "reverse_tcp", "host": "",
     "listen_port": 15001, "modbus_unit": 2, "rapid_device_num": 200, "enabled": True},
    actor="test",
)
offline = [{**generator, "status": "offline", "lastError": "sem sessão TCP", "availableMetrics": [],
            "alarms": 0, "runHours": 0}]
generation = industrial_store.claim_alarm_writer()
industrial_store.refresh_observed_alarms(offline, writer_generation=generation)
industrial_store.create_escalation_policy(
    {"name": "Falha imediata", "severity": "fault", "after_seconds": 0, "channel": "panel", "max_repeats": 1},
    "admin@test",
)


def alarm_rows():
    with db.connect() as conn:
        return [tuple(row) for row in conn.execute("SELECT * FROM industrial_alarms ORDER BY alarm_key")]


before = alarm_rows()
original_refresh = industrial_store.refresh_observed_alarms


def forbidden(*_args, **_kwargs):
    raise AssertionError("escalate_active_alarms não pode escrever alarmes")


industrial_store.refresh_observed_alarms = forbidden
try:
    assert industrial_store.escalate_active_alarms() == 1
    assert industrial_store.escalate_active_alarms() == 0  # max_repeats=1
finally:
    industrial_store.refresh_observed_alarms = original_refresh
assert alarm_rows() == before, "tabela industrial_alarms alterada pelo escalonamento"
notifications = platform_store.list_notifications(10)
assert notifications[0]["event_type"] == "industrial.alarm.escalation"
print("escalate_active_alarms: escala o alarme gravado sob a barreira, sem escrever em alarms: OK")

# Compatibilidade: process_escalations mantém o contrato (refresh + escalonamento).
online = [{**offline[0], "status": "online", "lastError": ""}]
assert industrial_store.process_escalations(online) == 0
assert industrial_store.list_alarms(True) == []
print("process_escalations legado inalterado: OK")
print("RC Geradores escalonamento separado da escrita de alarmes (FAB-0071 R5): OK")
