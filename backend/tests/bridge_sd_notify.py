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
messages = []


def record(message):
    events.append(("notify", message.split("\n")[0], time.monotonic()))
    messages.append(message)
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
generators = []  # configuração simulada (sem portas: parque vazio fica pronto)
runtime.db.list_generators = lambda: list(generators)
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

# 2b) Decisão M01 (Q01 rev.17): READY condicionado à 1ª reconciliação e aos listeners.
def gen(port):
    return {"id": f"g{port}", "enabled": 1, "transport": "reverse_tcp", "listen_port": port}


def run_main(first_pass, later_pass=None, passes=3):
    """Roda o main com uma 1ª passada simulada; encerra após ``passes`` reconciliações."""
    events.clear()
    messages.clear()
    reconciles.clear()
    bridge.bridges.clear()
    runtime.sd_notify_stats.update(ready=False, readyBlocked=None, degradedPorts=[], degradedAlerts=0)

    async def scripted():
        reconciles.append(time.monotonic())
        if len(reconciles) == 1:
            first_pass()
        elif later_pass is not None:
            later_pass()
        if len(reconciles) == passes:
            raise asyncio.CancelledError()

    runtime.reconcile_once = scripted
    try:
        asyncio.run(runtime.main())
    except asyncio.CancelledError:
        pass
    bridge.bridges.clear()
    return [m.split("\n")[0] for m in messages]


class FakeListener:
    async def stop(self):
        return None


def open_ports(*ports):
    def action():
        for port in ports:
            bridge.bridges[port] = FakeListener()
    return action


def failing_pass():
    raise RuntimeError("banco indisponível")


bridge.RECONCILE_SECONDS = 0.3
generators[:] = [gen(15001), gen(15002), gen(15003)]

# (a) 1ª reconciliação falhou: sem READY e sem WATCHDOG, mesmo que a 2ª passada abra tudo.
sent = run_main(failing_pass, open_ports(15001, 15002, 15003))
assert "READY=1" not in sent and "WATCHDOG=1" not in sent, sent
assert runtime.sd_notify_stats["readyBlocked"] == "reconciliação inicial falhou", runtime.sd_notify_stats
assert any(m.startswith("STATUS=não pronta: reconciliação inicial falhou") for m in messages), messages
assert sent[-1] == "STOPPING=1", sent
print("(a) 1ª reconciliação falhou: sem READY e sem WATCHDOG (systemd reinicia por TimeoutStartSec): OK")

# (b) 3 portas configuradas e 0 listeners: sem READY.
sent = run_main(open_ports())
assert "READY=1" not in sent and "WATCHDOG=1" not in sent, sent
assert "0 listeners ativos" in runtime.sd_notify_stats["readyBlocked"], runtime.sd_notify_stats
print("(b) portas configuradas > 0 e 0 listeners ativos: sem READY e sem WATCHDOG: OK")

# (c) 15002 falhou no bind e as outras abriram: READY + STATUS=degraded:15002 + alerta/métrica;
# quando a porta volta, o STATUS é atualizado.
sent = run_main(open_ports(15001, 15003), open_ports(15002))
ready_msg = next(m for m in messages if m.startswith("READY=1"))
assert ready_msg == "READY=1\nSTATUS=degraded:15002", ready_msg
assert "WATCHDOG=1" in sent, sent
assert runtime.sd_notify_stats["degradedAlerts"] == 1, runtime.sd_notify_stats
assert "STATUS=bridge pronta: 3 porta(s)" in messages, messages  # recuperou na passada seguinte
assert runtime.sd_notify_stats["degradedPorts"] == [], runtime.sd_notify_stats
print("(c) parte das portas sem listener: READY + STATUS=degraded:15002 + alerta/métrica; "
      "STATUS atualizado quando a porta volta: OK")

# Todas abertas: READY sem degradação.
sent = run_main(open_ports(15001, 15002, 15003))
assert "READY=1\nSTATUS=bridge pronta: 3 porta(s)" in messages and runtime.sd_notify_stats["degradedAlerts"] == 0
print("Todas as portas com listener: READY=1 limpo: OK")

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
