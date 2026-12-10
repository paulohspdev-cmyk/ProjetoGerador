"""Regressão do incidente FAB-0071 (parte rotas): GET de alarmes não compõe overlay nem grava.

Antes: cada GET /api/industrial/alarms rodava overlay_generators (reader .NET) e
refresh_observed_alarms (escrita SQLite) no próprio worker; com reader lento as requisições
empilhavam. Agora o GET agenda uma atualização de fundo single-flight com throttle e só lê.
Também verifica o faulthandler em SIGUSR1 (POSIX) para despejar as pilhas das threads.
"""

import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-alarms-guard-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "alarms-guard.db")
os.environ["RC_ENABLE_IG200_CONTROL"] = "0"
os.environ["RC_RAPID_LOCAL_OFFSET"] = "10000"

from app import industrial_routes, industrial_store  # noqa: E402

calls = {"overlay": 0, "refresh_threads": set()}


def slow_overlay(generators):
    calls["overlay"] += 1
    time.sleep(2.0)  # reader .NET lento
    return list(generators)


def recording_refresh(generators):
    calls["refresh_threads"].add(threading.current_thread().name)
    return 0


industrial_routes.overlay_generators = slow_overlay
industrial_routes.db.list_generators = lambda: []
industrial_store.refresh_observed_alarms = recording_refresh
industrial_store.list_alarms = lambda active_only=True: []
user = {"email": "test@local", "role": "administrador", "name": "test"}

n = 30
durations = [0.0] * n
barrier = threading.Barrier(n)


def worker(i):
    barrier.wait()
    started = time.monotonic()
    assert industrial_routes.alarms(True, user=user) == []
    durations[i] = time.monotonic() - started


threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
for thread in threads:
    thread.start()
for thread in threads:
    thread.join(30)
assert max(durations) < 0.3, f"GET de alarmes esperou overlay/escrita: {max(durations):.2f}s"
deadline = time.monotonic() + 5
while industrial_routes._alarms_refresh_state["running"] and time.monotonic() < deadline:
    time.sleep(0.05)
assert calls["overlay"] == 1, f"overlay deveria rodar 1x (single-flight): {calls['overlay']}"
assert calls["refresh_threads"] == {"rc-alarms-refresh"}, "escrita só na thread de fundo"
print(f"Alarmes: 30 GETs concorrentes em {max(durations) * 1000:.0f} ms; 1 refresh em fundo: OK")

# Throttle: dentro do intervalo mínimo não agenda de novo; depois agenda.
industrial_routes.ALARMS_REFRESH_MIN_SECONDS = 0.5
industrial_routes.overlay_generators = lambda generators: list(generators)
assert industrial_routes.schedule_alarms_refresh() is False
time.sleep(0.6)
assert industrial_routes.schedule_alarms_refresh() is True
print("Alarmes: throttle do refresh de fundo: OK")

# faulthandler em SIGUSR1 (POSIX): lifespan registra; o sinal despeja as pilhas no stderr.
if hasattr(signal, "SIGUSR1"):
    probe = subprocess.run(
        [
            sys.executable,
            "-c",
            "import os, signal, time\n"
            "from fastapi.testclient import TestClient\n"
            "from app.main import app\n"
            "with TestClient(app):\n"
            "    os.kill(os.getpid(), signal.SIGUSR1)\n"
            "    time.sleep(0.5)\n"
            "print('vivo apos SIGUSR1')\n",
        ],
        cwd=Path(__file__).resolve().parents[1],
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert probe.returncode == 0, probe.stdout + probe.stderr
    assert "vivo apos SIGUSR1" in probe.stdout, probe.stdout
    assert "Thread 0x" in probe.stderr or "Current thread" in probe.stderr, probe.stderr[-2000:]
    print("faulthandler: SIGUSR1 despeja pilhas e o processo segue vivo: OK")
else:
    print("faulthandler: SIGUSR1 indisponível nesta plataforma (verificado no CI Linux)")

print("RC Geradores GET de alarmes sem convoy (FAB-0071): OK")
