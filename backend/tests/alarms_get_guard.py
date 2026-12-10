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

os.environ["RC_ALARMS_REFRESH_SECONDS"] = "1"

from app import industrial_routes, industrial_store  # noqa: E402

calls = {"overlay": 0, "refresh": [], "mode": "slow"}


def fake_overlay(generators):
    calls["overlay"] += 1
    if calls["mode"] == "slow":
        time.sleep(2.0)  # reader .NET lento
    elif calls["mode"] == "boom":
        raise RuntimeError("overlay sintética falhou")
    elif calls["mode"] == "hang":
        time.sleep(3600)  # ciclo travado
    return list(generators)


def recording_refresh(generators):
    calls["refresh"].append((threading.current_thread().name, time.monotonic()))
    return 0


def wait_for(cond, seconds):
    deadline = time.monotonic() + seconds
    while not cond() and time.monotonic() < deadline:
        time.sleep(0.05)
    return cond()


industrial_routes.overlay_generators = fake_overlay
industrial_routes.db.list_generators = lambda: []
industrial_store.refresh_observed_alarms = recording_refresh
industrial_store.list_alarms = lambda active_only=True: []
user = {"email": "test@local", "role": "administrador", "name": "test"}

# 0) Garantia de <= 30 s: o intervalo é limitado a 30 s mesmo se configurado acima.
assert industrial_routes.ALARMS_REFRESH_SECONDS == 1.0
assert subprocess.run(
    [sys.executable, "-c", "import os; os.environ['RC_ALARMS_REFRESH_SECONDS']='600'\n"
     "from app import industrial_routes as r; print(r.ALARMS_REFRESH_SECONDS)"],
    cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, check=True,
).stdout.strip() == "30.0"

# 1) Sem NENHUM GET: o worker iniciado no startup atualiza sozinho, em intervalo fixo.
calls["mode"] = "fast"
started = time.monotonic()
industrial_routes.start_alarms_worker()
industrial_routes.start_alarms_worker()  # idempotente
assert wait_for(lambda: len(calls["refresh"]) >= 3, 10), calls["refresh"]
first = calls["refresh"][0][1] - started
gaps = [b[1] - a[1] for a, b in zip(calls["refresh"], calls["refresh"][1:])]
assert first < 1.0 and all(0.8 <= g <= 2.5 for g in gaps[:2]), (first, gaps)
assert all(name.startswith("rc-alarms-refresh-") for name, _ in calls["refresh"])
print(f"Alarmes sem GET: 1º refresh em {first:.2f}s, intervalos {[round(g, 2) for g in gaps[:2]]}: OK")

# 2) GET só lê: 30 GETs concorrentes com overlay lenta não esperam o refresh.
calls["mode"] = "slow"
n = 30
durations = [0.0] * n
barrier = threading.Barrier(n)


def worker(i):
    barrier.wait()
    t0 = time.monotonic()
    assert industrial_routes.alarms(True, user=user) == []
    durations[i] = time.monotonic() - t0


threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
for thread in threads:
    thread.start()
for thread in threads:
    thread.join(30)
assert max(durations) < 0.3, f"GET de alarmes esperou overlay/escrita: {max(durations):.2f}s"
print(f"Alarmes: 30 GETs concorrentes em {max(durations) * 1000:.0f} ms (overlay lenta em fundo): OK")

# 3) Erro no ciclo: 'running' volta a False (finally) e o worker continua.
calls["mode"] = "boom"
errors_before = industrial_routes.alarms_worker_status()["errors"]
assert wait_for(lambda: industrial_routes.alarms_worker_status()["errors"] >= errors_before + 2, 10)
calls["mode"] = "fast"
n_before = len(calls["refresh"])
assert wait_for(lambda: len(calls["refresh"]) > n_before, 5), "worker seguiu após erro"
status = industrial_routes.alarms_worker_status()
assert wait_for(lambda: not industrial_routes.alarms_worker_status()["running"], 3)
print(f"Alarmes: erro no ciclo não prende 'running' nem para o worker ({status['errors']} erros): OK")

# 4) Watchdog: thread morta é recriada sem nenhum GET.
gen_before = industrial_routes.alarms_worker_status()["generation"]
old_worker = industrial_routes._alarms_threads["worker"]
with industrial_routes._alarms_lock:
    industrial_routes._alarms_state["generation"] += 1  # faz o worker atual sair do laço
assert wait_for(lambda: not old_worker.is_alive(), 5), "worker antigo não saiu"
n_before = len(calls["refresh"])
assert wait_for(lambda: len(calls["refresh"]) > n_before, 5), "watchdog não recriou o worker"
status = industrial_routes.alarms_worker_status()
assert status["restarts"] >= 1 and status["generation"] > gen_before + 1, status
print(f"Alarmes: watchdog recriou worker parado (restarts={status['restarts']}): OK")

# 5) Watchdog: ciclo travado (heartbeat velho) -> novo worker segue atualizando.
industrial_routes.ALARMS_REFRESH_SECONDS = 0.2  # limiar de travamento = max(30 s, 3x)
calls["mode"] = "hang"
assert wait_for(lambda: industrial_routes.alarms_worker_status()["running"], 5)
calls["mode"] = "fast"
with industrial_routes._alarms_lock:
    industrial_routes._alarms_state["heartbeat"] -= 31  # simula 31 s sem progresso
restarts_before = industrial_routes.alarms_worker_status()["restarts"]
n_before = len(calls["refresh"])
assert wait_for(lambda: len(calls["refresh"]) > n_before, 5), "travamento não foi contornado"
assert industrial_routes.alarms_worker_status()["restarts"] > restarts_before
print("Alarmes: watchdog contornou ciclo travado: OK")
industrial_routes.stop_alarms_worker()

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
