import subprocess
import sys
import os
import tempfile
from pathlib import Path

# Isola o banco antes de importar app.config/db.
tmp = tempfile.TemporaryDirectory(prefix="rc-industrial-v3-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "industrial-v3.db")
os.environ["RC_ENABLE_IG200_CONTROL"] = "0"

from app import db, industrial_store, platform_store, traffic_store  # noqa: E402


db.init_db()
platform_store.init_platform_db()
industrial_store.init_industrial_db()
traffic_store.init_traffic_db()

generator = db.create_generator(
    {
        "tag": "GEN001",
        "name": "Gerador 01",
        "customer": "",
        "site": "Site A",
        "controller_type": "COMAP",
        "controller_model": "InteliGen 200",
        "transport": "reverse_tcp",
        "host": "",
        "listen_port": 15001,
        "modbus_unit": 2,
        "rapid_device_num": 200,
        "enabled": True,
    },
    actor="test",
)

live = [{
    **generator,
    "status": "offline",
    "lastError": "sem sessão TCP",
    "availableMetrics": [],
    "alarms": 0,
    "runHours": 0,
}]
assert industrial_store.refresh_observed_alarms(live) == 1
alarms = industrial_store.list_alarms(True)
assert len(alarms) == 1
assert alarms[0]["code"] == "COMM_LOSS"
assert alarms[0]["severity"] == "fault"
acked = industrial_store.acknowledge_alarm(alarms[0]["alarm_key"], "admin@test")
assert acked and acked["acked_by"] == "admin@test"

live[0]["status"] = "online"
assert industrial_store.refresh_observed_alarms(live) == 1
assert industrial_store.list_alarms(True) == []
events = industrial_store.list_process_events(20, generator["id"])
assert {event["event_type"] for event in events} >= {"alarm_raised", "alarm_ack", "alarm_cleared"}

plan = industrial_store.create_maintenance_plan(
    {
        "generator_id": generator["id"],
        "name": "Troca de óleo",
        "interval_hours": 250,
        "warning_hours": 25,
        "last_service_hours": 1000,
    },
    "admin@test",
)
live[0]["availableMetrics"] = ["run_hours"]
live[0]["runHours"] = 1230
status = industrial_store.maintenance_status(live)
row = next(item for item in status if item["id"] == plan["id"])
assert row["state"] == "warning"
assert round(row["hour_remaining"], 1) == 20.0

# RCG-08 F06-02: manutenção desconhecida nunca vira "ok".
_unknown = subprocess.run(
    [sys.executable, str(Path(__file__).resolve().parent / "maintenance_state_unknown.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    text=True, timeout=180, check=False,
)
assert _unknown.returncode == 0, _unknown.stdout
completed = industrial_store.complete_maintenance(plan["id"], "admin@test", 1230, "Executada")
assert completed and completed["last_service_hours"] == 1230
assert industrial_store.list_maintenance_history(plan["id"])[0]["serviced_hours"] == 1230

# Escalonamento só enfileira notificação; nunca comando industrial.
live[0]["status"] = "offline"
industrial_store.refresh_observed_alarms(live)
policy = industrial_store.create_escalation_policy(
    {
        "name": "Falha imediata",
        "severity": "fault",
        "after_seconds": 0,
        "channel": "panel",
        "max_repeats": 1,
    },
    "admin@test",
)
assert policy["enabled"] is True
assert industrial_store.process_escalations(live) == 1
notifications = platform_store.list_notifications(10)
assert notifications[0]["event_type"] == "industrial.alarm.escalation"
assert notifications[0]["channel"] == "panel"
assert industrial_store.process_escalations(live) == 0

# ACK impede novo escalonamento; clear mantém a trilha de processo.
active = industrial_store.list_alarms(True)[0]
industrial_store.acknowledge_alarm(active["alarm_key"], "admin@test")
assert industrial_store.process_escalations(live) == 0
live[0]["status"] = "online"
industrial_store.refresh_observed_alarms(live)
assert industrial_store.list_alarms(True) == []
assert any(event["event_type"] == "alarm_cleared" for event in industrial_store.list_process_events(50, generator["id"]))

# Consumo de dados: soma deltas reais e continua correto após reinício/reset do contador da bridge.
base_time = 1_700_000_000
summary = traffic_store.record_bridge_traffic(
    [{"remotePort": 15001, "bytesRx": 1000, "bytesTx": 500}],
    base_time,
)
assert summary["todayBytes"] == 1500
assert summary["monthBytes"] == 1500

summary = traffic_store.record_bridge_traffic(
    [{"remotePort": 15001, "bytesRx": 1600, "bytesTx": 700}],
    base_time + 30,
)
assert summary["todayBytes"] == 2300

# Se o processo reiniciar, contadores menores representam bytes novos, não consumo negativo.
summary = traffic_store.record_bridge_traffic(
    [{"remotePort": 15001, "bytesRx": 100, "bytesTx": 50}],
    base_time + 60,
)
assert summary["todayBytes"] == 2450

summary = traffic_store.record_bridge_traffic(
    [
        {"remotePort": 15001, "bytesRx": 100, "bytesTx": 50},
        {"remotePort": 15002, "bytesRx": 200, "bytesTx": 100},
    ],
    base_time + 90,
)
assert summary["todayBytes"] == 2750
by_port = {item["remotePort"]: item for item in summary["ports"]}
assert by_port[15001]["todayBytes"] == 2450
assert by_port[15002]["todayBytes"] == 300

print("RC Geradores industrial v3 smoke: OK")
tmp.cleanup()

# RCG-06 A04: API espera contrato + margem e responde "em andamento" em vez de "falhou".
command_timeout = subprocess.run(
    [sys.executable, str(Path(__file__).resolve().parent / "command_timeout.py")],
    cwd=Path(__file__).resolve().parents[1],
    env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    text=True,
    timeout=120,
    check=False,
)
assert command_timeout.returncode == 0, command_timeout.stdout
print("Prazo de comando API x bridge (RCG-06 A04): OK")

# FAB-0106 A1 (auditoria FAB-0105): comando BaseBox não congela o event loop da API.
basebox_suspend = subprocess.run(
    [sys.executable, str(Path(__file__).resolve().parent / "basebox_suspend_nonblocking.py")],
    cwd=Path(__file__).resolve().parents[1],
    env={**os.environ},
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    text=True,
    timeout=180,
    check=False,
)
assert basebox_suspend.returncode == 0, basebox_suspend.stdout
print("Comando BaseBox sem bloquear o loop (FAB-0106 A1): OK")

# FAB-0139: DEIF AGC 150 somente leitura, nenhum comando por nenhuma allowlist (processo separado).
agc150 = subprocess.run(
    [sys.executable, str(Path(__file__).resolve().parent / "fab0139_deif_agc150_read_only.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    text=True, timeout=180, check=False,
)
assert agc150.returncode == 0, agc150.stdout
print("DEIF AGC 150 somente leitura (FAB-0139): OK")
