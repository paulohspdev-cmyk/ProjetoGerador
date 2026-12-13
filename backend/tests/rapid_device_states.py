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
device_file(280, "Error", now - 5)  # Error com sessão fresca: parada comprovada
(log / "device250.txt").write_text("Device [250]\nSession time : 99/99/9999\n", encoding="utf-8")
(log / "device260.txt").write_text("Device [260]\nSession time : x\n", encoding="utf-8")
bindings = [
    {"generator_id": "g191", "rapid_line_num": 116, "rapid_device_num": 209},
    {"generator_id": "g127", "rapid_line_num": 118, "rapid_device_num": 223},
    {"generator_id": "g300", "rapid_line_num": 120, "rapid_device_num": 230},
    {"generator_id": "g400", "rapid_line_num": 121, "rapid_device_num": 240},  # sem arquivo
    {"generator_id": "g450", "rapid_line_num": 122, "rapid_device_num": 250},  # sem Status, data inválida
    {"generator_id": "g460", "rapid_line_num": 123, "rapid_device_num": 260},  # sem Status
    {"generator_id": "g280", "rapid_line_num": 125, "rapid_device_num": 280},
    {"generator_id": "g500", "rapid_device_num": 0},  # sem device: ignorado
]
rows = diagnostics._rapid_device_states(bindings, now=now, log_dir=log)
by_device = {row["device"]: row for row in rows}
assert set(by_device) == {209, 223, 230, 240, 250, 260, 280}
assert by_device[209]["status"] == "running"
# "stopped" só com Status explícito do Rapid E sessão fresca
assert by_device[280]["status"] == "stopped" and "Error" in by_device[280]["detail"], by_device[280]
# R98 (Q01 rev 98): sessão expirada prevalece sobre qualquer Status -> unknown (sem prova atual).
# Linha 118/device 223: último Status=Error em 29/10; hoje não há sessão que comprove a parada.
assert by_device[223]["status"] == "unknown" and by_device[223]["line"] == 118, by_device[223]
assert by_device[223]["rapidStatus"] == "Error" and "Error" in by_device[223]["detail"], by_device[223]
assert "expirad" in by_device[223]["detail"] or "recente" in by_device[223]["detail"], by_device[223]
assert by_device[223]["sessionAt"] == int(datetime(2026, 10, 29, 19, 43, 57).timestamp())
print("1) Error com sessão fresca = parada; Error com sessão de 29/10 (expirada) = unknown com último Status e data; lendo = running: OK")

# R94-B2 (Q01 rev 94): ausente/stale/não interpretável = desconhecido, nunca "stopped"/"running"
assert by_device[230]["status"] == "unknown" and "recente" in by_device[230]["detail"], by_device[230]
assert by_device[240]["status"] == "unknown" and "sem arquivo" in by_device[240]["detail"], by_device[240]
assert by_device[250]["status"] == "unknown" and "não comprovado" in by_device[250]["detail"], by_device[250]
assert by_device[260]["status"] == "unknown", by_device[260]
print("2) Normal sem sessão recente, device sem arquivo e arquivo sem Status = 'unknown' com motivo: OK")

# ordem: parados, depois desconhecidos, depois lendo
order = [row["status"] for row in rows]
assert order == sorted(order, key={"stopped": 0, "unknown": 1, "running": 2}.__getitem__), order
print("3) parados primeiro, depois desconhecidos, lendo por último: OK")

# max_age sempre finito e dentro de [5, 3600] s (mesma regra do caminho da telemetria)
device_file(270, "Normal", now - 7200)
b270 = [{"generator_id": "g270", "rapid_line_num": 124, "rapid_device_num": 270}]
for raw in ("inf", "1e400", "nan", "abc", "-5", "999999"):
    os.environ["RC_RAPID_DEVICE_STALE_SECONDS"] = raw
    got = diagnostics._rapid_device_states(b270, now=now, log_dir=log)[0]["status"]
    assert got == "unknown", (raw, got)
os.environ["RC_RAPID_DEVICE_STALE_SECONDS"] = "-5"  # vira o mínimo (5 s): sessão de 9 s não é recente
assert diagnostics._rapid_device_states(bindings[:1], now=now, log_dir=log)[0]["status"] == "unknown"
os.environ.pop("RC_RAPID_DEVICE_STALE_SECONDS")
print("4) RC_RAPID_DEVICE_STALE_SECONDS inf/nan/inválido/negativo/enorme nunca dá 'running' com sessão de 2 h: OK")

import inspect  # noqa: E402

src = inspect.getsource(diagnostics._rapid_device_states)
assert "except Exception" not in src and "BLE001" not in src, "except genérico mascara erro real"
print("5) sem except genérico em _rapid_device_states: OK")

diag = diagnostics.system_diagnostics()
assert "devices" in diag["rapid"] and "stoppedDevices" in diag["rapid"]
assert "unknownDevices" in diag["rapid"]
print("6) /api/system/diagnostics expõe rapid.devices, stoppedDevices e unknownDevices: OK")
print("FAB-0126/R94-B2 linhas/devices Rapid: OK")
