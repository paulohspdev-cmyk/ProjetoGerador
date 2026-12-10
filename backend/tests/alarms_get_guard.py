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

calls = {"overlay": 0, "refresh": [], "starts": [], "mode": "fast", "work": 0.0}
release = threading.Event()


def fake_overlay(generators):
    calls["overlay"] += 1
    calls["starts"].append(time.monotonic())
    mode = calls["mode"]
    if mode == "slow":
        time.sleep(2.0)  # reader .NET lento
    elif mode == "work":
        time.sleep(calls["work"])
    elif mode == "boom":
        raise RuntimeError("overlay sintética falhou")
    elif mode == "die":
        calls["mode"] = "fast"
        raise SystemExit("thread do worker morre")
    elif mode == "hang":
        release.wait(60)  # ciclo travado até o teste liberar
    elif mode == "pending":
        return [{"id": "g", "telemetryPending": True}]
    return list(generators)


def recording_refresh(generators):
    calls["refresh"].append((threading.current_thread().name, time.monotonic()))
    return 0


def wait_for(cond, seconds):
    deadline = time.monotonic() + seconds
    while not cond() and time.monotonic() < deadline:
        time.sleep(0.02)
    return cond()


def alive_workers():
    return [t for t in threading.enumerate() if t.name.startswith("rc-alarms-refresh-") and t.is_alive()]


industrial_routes.overlay_generators = fake_overlay
industrial_routes.db.list_generators = lambda: []
industrial_store.refresh_observed_alarms = recording_refresh
industrial_store.list_alarms = lambda active_only=True: []
user = {"email": "test@local", "role": "administrador", "name": "test"}
status = industrial_routes.alarms_worker_status

# 0) Prazo: período (trabalho + espera) limitado a 30 s mesmo se configurado acima.
assert industrial_routes.ALARMS_REFRESH_SECONDS == 1.0
assert subprocess.run(
    [sys.executable, "-c", "import os; os.environ['RC_ALARMS_REFRESH_SECONDS']='600'\n"
     "from app import industrial_routes as r; print(r.ALARMS_REFRESH_SECONDS)"],
    cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, check=True,
).stdout.strip() == "30.0"

# 1) Sem NENHUM GET, período fixo medido: com 0,4 s de trabalho e período de 1 s, os inícios
#    ficam a ~1 s (trabalho + espera), não a 1,4 s.
calls["mode"], calls["work"] = "work", 0.4
t0 = time.monotonic()
industrial_routes.start_alarms_worker()
industrial_routes.start_alarms_worker()  # idempotente
assert wait_for(lambda: len(calls["refresh"]) >= 4, 10), calls["refresh"]
starts = calls["starts"][:4]
gaps = [b - a for a, b in zip(starts, starts[1:])]
assert starts[0] - t0 < 0.5 and all(0.85 <= g <= 1.2 for g in gaps), (starts[0] - t0, gaps)
assert 0.35 <= status()["lastCycleSeconds"] <= 0.8 and status()["overruns"] == 0, status()
assert len(alive_workers()) == 1
print(f"Alarmes sem GET: período medido {[round(g, 2) for g in gaps]} s com 0,4 s de trabalho "
      f"(trabalho + espera = período <= 30 s): OK")

# 1b) Estouro: trabalho de 1,3 s > período -> próximo ciclo começa já (sem somar espera).
calls["work"] = 1.3
n0 = len(calls["starts"])
assert wait_for(lambda: len(calls["starts"]) >= n0 + 3, 10)
gaps = [b - a for a, b in zip(calls["starts"][n0:n0 + 3], calls["starts"][n0 + 1:n0 + 3])]
assert all(1.25 <= g <= 1.6 for g in gaps) and status()["overruns"] >= 1, (gaps, status())
calls["mode"] = "fast"
print(f"Alarmes: ciclo que estoura o período não acumula espera ({[round(g, 2) for g in gaps]} s): OK")

# 2) GET só lê: 30 GETs concorrentes não esperam o ciclo.
calls["mode"] = "slow"
n = 30
durations = [0.0] * n
barrier = threading.Barrier(n)


def worker(i):
    barrier.wait()
    t1 = time.monotonic()
    assert industrial_routes.alarms(True, user=user) == []
    durations[i] = time.monotonic() - t1


threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
for thread in threads:
    thread.start()
for thread in threads:
    thread.join(30)
assert max(durations) < 0.3, f"GET de alarmes esperou overlay/escrita: {max(durations):.2f}s"
assert len(alive_workers()) == 1, "GET não pode criar worker extra"
print(f"Alarmes: 30 GETs concorrentes em {max(durations) * 1000:.0f} ms, 1 worker: OK")

# 3) Erro no ciclo: 'running' volta a False e o mesmo worker continua.
calls["mode"] = "boom"
e0 = status()["errors"]
assert wait_for(lambda: status()["errors"] >= e0 + 2, 10)
calls["mode"] = "fast"
n0 = len(calls["refresh"])
assert wait_for(lambda: len(calls["refresh"]) > n0, 5) and wait_for(lambda: not status()["running"], 3)
print("Alarmes: erro no ciclo não prende 'running' nem para o worker: OK")

# 4) Thread morta (SystemExit) -> watchdog recria; nunca 2 vivas.
r0, old = status()["restarts"], alive_workers()[0]
calls["mode"] = "die"
assert wait_for(lambda: not old.is_alive(), 5)
n0 = len(calls["refresh"])
assert wait_for(lambda: len(calls["refresh"]) > n0, 5), "watchdog não recriou o worker morto"
assert status()["restarts"] == r0 + 1 and len(alive_workers()) == 1, (status(), alive_workers())
print("Alarmes: watchdog recria worker morto (1 thread viva): OK")

# 5) Ciclo travado (2 vezes seguidas): watchdog NÃO cria outro worker; ao destravar, o mesmo
#    worker grava e segue. Threads não crescem.
industrial_routes.ALARMS_CYCLE_LIMIT_SECONDS = 0.5  # só para o aviso aparecer no teste
for round_ in (1, 2):
    release.clear()
    r0, w0 = status()["restarts"], alive_workers()[0]
    calls["mode"] = "hang"
    assert wait_for(lambda: status()["running"] and calls["mode"] == "hang", 5)
    time.sleep(3.2)  # > 3 períodos do watchdog
    assert alive_workers() == [w0] and status()["restarts"] == r0, (alive_workers(), status())
    calls["mode"] = "fast"
    n0 = len(calls["refresh"])
    release.set()
    assert wait_for(lambda: len(calls["refresh"]) > n0, 5)
    assert calls["refresh"][-1][0] == w0.name and alive_workers() == [w0]
print("Alarmes: 2 travamentos seguidos sem worker extra; o próprio worker retoma: OK")

# 6) Retorno tardio com token mudado (shutdown/restart durante o travamento): NÃO grava.
release.clear()
calls["mode"] = "hang"
assert wait_for(lambda: status()["running"], 5)
hung = alive_workers()[0]
industrial_routes.stop_alarms_worker()  # token muda; a thread travada segue viva
calls["mode"] = "fast"
industrial_routes.start_alarms_worker()  # novo worker (geração nova)
assert wait_for(lambda: len(alive_workers()) == 2, 5)  # o travado + o novo
new = [t for t in alive_workers() if t is not hung][0]
d0, n0 = status()["staleDiscarded"], len(calls["refresh"])
release.set()
assert wait_for(lambda: status()["staleDiscarded"] == d0 + 1, 5), status()
assert wait_for(lambda: not hung.is_alive(), 5), "worker antigo não saiu"
assert all(name == new.name for name, _ in calls["refresh"][n0:]), calls["refresh"][n0:]
print("Alarmes: worker antigo destravado com token mudado descarta a observação e sai: OK")

# 7) Gerador pendente (sem amostra): ciclo não grava (preserva o último estado comprovado).
calls["mode"] = "pending"
p0, n0 = status()["skippedPending"], len(calls["refresh"])
assert wait_for(lambda: status()["skippedPending"] >= p0 + 2, 5)
assert len(calls["refresh"]) == n0
calls["mode"] = "fast"
print("Alarmes: ciclo com gerador pendente não grava: OK")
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
