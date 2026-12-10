"""RCG-07 FAB-0091(d): sd_notify da bridge (contrato com a unit do E02: Type=notify, WatchdogSec=30).

READY=1 só depois de abertos o socket de controle, o socket IG4 LAB e os listeners da 1ª
reconciliação; WATCHDOG=1 vindo de uma task do PRÓPRIO event loop a cada min(WATCHDOG_USEC/3, 10 s)
(loop congelado = sem pings); STOPPING=1 no encerramento; sem NOTIFY_SOCKET nada é enviado.
"""

import asyncio
import os
import socket
import tempfile
import time
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-sd-notify-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "sd.db")
for name in ("NOTIFY_SOCKET", "WATCHDOG_USEC", "WATCHDOG_PID"):
    os.environ.pop(name, None)

from app import bridge, bridge_runtime as runtime  # noqa: E402

# 1) Endereço e intervalo.
assert runtime._sd_notify_address(None) is None and runtime._sd_notify_address("rel/path") is None
assert runtime._sd_notify_address("/run/systemd/notify") == "/run/systemd/notify"
assert runtime._sd_notify_address("@abstract") == "\0abstract"
assert runtime.sd_notify("READY=1") is False  # sem NOTIFY_SOCKET: nada
assert runtime.sd_watchdog_interval() is None
os.environ["NOTIFY_SOCKET"] = "/run/systemd/notify"
os.environ["WATCHDOG_USEC"] = "30000000"
assert runtime.sd_watchdog_interval() == 10.0  # WatchdogSec=30 -> 10 s
os.environ["WATCHDOG_USEC"] = "9000000"
assert runtime.sd_watchdog_interval() == 3.0
os.environ["WATCHDOG_USEC"] = "lixo"
assert runtime.sd_watchdog_interval() == 10.0
os.environ["WATCHDOG_USEC"] = "30000000"
os.environ["WATCHDOG_PID"] = str(os.getpid() + 1)
assert runtime.sd_watchdog_interval() is None  # watchdog de outro processo
os.environ["WATCHDOG_PID"] = str(os.getpid())
assert runtime.sd_watchdog_interval() == 10.0
print("Endereço NOTIFY_SOCKET (caminho/@abstrato) e intervalo min(WATCHDOG_USEC/3, 10 s): OK")

# 2) Sequência do main: control.sock + IG4 LAB + 1ª reconciliação -> READY -> pings -> STOPPING.
events = []


def record(message):
    events.append(("notify", message.split("\n")[0], time.monotonic()))
    return True


async def fake_control():
    events.append(("control.sock", None, time.monotonic()))


async def fake_lab():
    events.append(("ig4-lab.sock", None, time.monotonic()))


reconciles = []


async def fake_reconcile_once():
    reconciles.append(time.monotonic())
    events.append(("reconcile", len(reconciles), time.monotonic()))
    if len(reconciles) == 3:
        raise asyncio.CancelledError()  # encerra o loop de reconciliação (simula parada)


runtime.sd_notify = record
runtime.validate_production_runtime = lambda: None
runtime.db.init_db = lambda: None
bridge.start_control_server = fake_control
bridge.stop_control_server = fake_control_stop = (lambda: asyncio.sleep(0))
runtime.start_ig4_lab_control_server = fake_lab
runtime.stop_ig4_lab_control_server = lambda: asyncio.sleep(0)
runtime.reconcile_once = fake_reconcile_once
bridge.RECONCILE_SECONDS = 0.6
os.environ["WATCHDOG_USEC"] = "600000"  # intervalo 0,2 s para o teste
try:
    asyncio.run(runtime.main())
except asyncio.CancelledError:
    pass
names = [name if name != "notify" else detail for name, detail, _at in events]
ready_at = names.index("READY=1")
assert names[:3] == ["control.sock", "ig4-lab.sock", "reconcile"] and ready_at == 3, names
assert names[-1] == "STOPPING=1", names
pings = [at for name, detail, at in events if detail == "WATCHDOG=1"]
assert len(pings) >= 3, names
assert all(b - a < 0.6 for a, b in zip(pings, pings[1:])), pings
assert len(reconciles) == 3 and reconciles[1] - reconciles[0] >= 0.55, reconciles  # sem 2ª passada imediata
print(f"main: control.sock, IG4 LAB e 1ª reconciliação antes de READY=1; {len(pings)} WATCHDOG=1; "
      "STOPPING=1 no encerramento: OK")

# 3) Os pings vêm do event loop: loop bloqueado = nenhum ping no período.
events.clear()


async def frozen_loop():
    task = asyncio.create_task(runtime.sd_watchdog_loop(0.1))
    await asyncio.sleep(0.25)
    before = sum(1 for _n, detail, _a in events if detail == "WATCHDOG=1")
    started = time.monotonic()
    time.sleep(0.8)  # congela o loop
    during = [a for _n, detail, a in events if detail == "WATCHDOG=1" and started < a < started + 0.8]
    await asyncio.sleep(0.25)
    after = sum(1 for _n, detail, _a in events if detail == "WATCHDOG=1")
    task.cancel()
    return before, during, after


before, during, after = asyncio.run(frozen_loop())
assert before >= 2 and during == [] and after > before, (before, during, after)
print("WATCHDOG=1 sai do próprio event loop: loop congelado 0,8 s = 0 pings; volta ao liberar: OK")

# 4) Datagrama real em NOTIFY_SOCKET (só onde há AF_UNIX: Linux/CI).
from importlib import reload  # noqa: E402

if hasattr(socket, "AF_UNIX"):
    runtime_real = reload(runtime)
    path = str(Path(tmp.name) / "notify.sock")
    receiver = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    receiver.bind(path)
    receiver.settimeout(2)
    os.environ["NOTIFY_SOCKET"] = path
    assert runtime_real.sd_notify("READY=1\nSTATUS=teste") is True
    assert receiver.recv(256) == b"READY=1\nSTATUS=teste"
    receiver.close()
    os.environ["NOTIFY_SOCKET"] = str(Path(tmp.name) / "inexistente.sock")
    assert runtime_real.sd_notify("WATCHDOG=1") is False and runtime_real.sd_notify_stats["errors"] >= 1
    print("Datagrama AF_UNIX real entregue em NOTIFY_SOCKET; socket ausente não derruba: OK")
else:
    print("SKIP: datagrama AF_UNIX real (plataforma sem AF_UNIX; executa no CI Linux)")
print("RC Geradores sd_notify READY/WATCHDOG/STOPPING da bridge (FAB-0091 d): OK")
