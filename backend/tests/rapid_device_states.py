"""FAB-0126 (14): a tela Motor de telemetria lista linhas/devices Rapid parados.

Caso FAB-0125b: linha 118 / device 223 (G-127) parada desde 29/10 com ILLEGAL DATA ADDRESS, e a
tela dizia tudo "OK". Lê só os deviceNNN.txt do ScadaComm (nenhuma escrita).
"""
import os
import tempfile
import time
from datetime import datetime
from pathlib import Path

# Portabilidade só para rodar fora do Linux (CI é Linux): sem efeito lá.
if not hasattr(os, "getloadavg"):
    os.getloadavg = lambda: (0.0, 0.0, 0.0)
tmp = tempfile.TemporaryDirectory(prefix="rc-rapid-lines-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "lines.db")

from app import db, diagnostics, domain_store, industrial_store, ops_store, platform_store  # noqa: E402
from app import traffic_store, transport_store  # noqa: E402

db.init_db()
for init in (domain_store.init_domain_db, platform_store.init_platform_db, ops_store.init_ops_db,
             industrial_store.init_industrial_db, transport_store.init_transport_db,
             traffic_store.init_traffic_db):
    init()
log = Path(tmp.name) / "Log"
log.mkdir()
now = time.time()


def device_file(num, status, at):
    stamp = datetime.fromtimestamp(at).strftime("%d/%m/%Y %H:%M:%S")
    (log / f"device{num:03d}.txt").write_text(
        f"Device [{num}]\nStatus    : {status}\nSession time : {stamp}\n", encoding="utf-8"
    )


device_file(209, "Normal", now - 9)  # G-191 lendo
device_file(223, "Error", datetime(2026, 10, 29, 19, 43, 57).timestamp())  # G-127 parado desde 29/10
device_file(230, "Normal", now - 3600)  # Normal mas sem sessão há 1 h
bindings = [
    {"generator_id": "g191", "rapid_line_num": 116, "rapid_device_num": 209},
    {"generator_id": "g127", "rapid_line_num": 118, "rapid_device_num": 223},
    {"generator_id": "g300", "rapid_line_num": 120, "rapid_device_num": 230},
    {"generator_id": "g400", "rapid_line_num": 121, "rapid_device_num": 240},  # sem arquivo
    {"generator_id": "g500", "rapid_device_num": 0},  # sem device: ignorado
]
rows = diagnostics._rapid_device_states(bindings, now=now, log_dir=log)
by_device = {row["device"]: row for row in rows}
assert set(by_device) == {209, 223, 230, 240}
assert by_device[209]["status"] == "running"
assert by_device[223]["status"] == "stopped" and by_device[223]["line"] == 118
assert by_device[223]["rapidStatus"] == "Error" and "Error" in by_device[223]["detail"]
assert by_device[223]["sessionAt"] == int(datetime(2026, 10, 29, 19, 43, 57).timestamp())
assert by_device[230]["status"] == "stopped" and "recente" in by_device[230]["detail"]
assert by_device[240]["status"] == "stopped" and "sem arquivo" in by_device[240]["detail"]
assert [row["status"] for row in rows][-1] == "running", "parados primeiro"
print("1) linha 118/device 223 em Error desde 29/10 = parada (com a data); Normal sem sessão recente "
      "e device sem arquivo também; lendo = running; parados listados primeiro: OK")

diag = diagnostics.system_diagnostics()
assert "devices" in diag["rapid"] and "stoppedDevices" in diag["rapid"]
print("2) /api/system/diagnostics expõe rapid.devices e rapid.stoppedDevices: OK")
print("FAB-0126 linhas/devices Rapid parados: OK")
