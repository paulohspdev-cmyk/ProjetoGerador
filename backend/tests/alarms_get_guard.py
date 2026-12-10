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

calls = {"starts": [], "mode": "fast", "work": 0.0, "store": "fast", "pending": set()}
commits, rejected, store_calls, escalations = [], [], [], []
release = threading.Event()
store_release = threading.Event()


class AlarmCommitRejected(RuntimeError):
    pass


def fake_overlay(generators):
    calls["starts"].append(time.monotonic())
    mode = calls["mode"]
    if mode == "work":
        time.sleep(calls["work"])
    elif mode == "slow":
        time.sleep(2.0)
    elif mode == "boom":
        raise RuntimeError("overlay sintética falhou")
    elif mode == "die":
        calls["mode"] = "fast"
        raise SystemExit("thread do worker morre")
    elif mode == "hang":
        release.wait(60)  # ciclo travado até o teste liberar
    return [{"id": gid, "telemetryPending": gid in calls["pending"]} for gid in ("g1", "g2")]


sqlite_write_lock = threading.Lock()  # o lock de escrita do SQLite (BEGIN IMMEDIATE..COMMIT)
fence = {"generation": 0}


def fake_claim():
    """Mesmo contrato do #300: invalidação é escrita, serializada com a transação."""
    with sqlite_write_lock:
        fence["generation"] += 1
        return fence["generation"]


def fenced_store(generators, *, preserve_generator_ids=(), writer_generation=None):
    """Mesmo contrato do #300: UPDATE condicional da geração dentro da transação."""
    name = threading.current_thread().name
    with sqlite_write_lock:
        if writer_generation is not None and writer_generation != fence["generation"]:
            rejected.append(name)
            raise AlarmCommitRejected("geração antiga")
        store_calls.append((name, [g["id"] for g in generators], list(preserve_generator_ids)))
        if calls["store"] == "hold":
            store_release.wait(60)  # gravação já admitida, transação aberta
        if calls["store"] == "fail":
            raise RuntimeError("database is locked (sintético)")  # rollback, sem COMMIT
        commits.append((name, time.monotonic()))
    return 0


def fake_escalate():
    """Contrato do PR de banco: só lê alarmes já gravados; nunca grava alarmes."""
    escalations.append((threading.current_thread().name, time.monotonic()))
    return 0


def plain_store(generators):
    """Store antigo (sem preserve/barreira de geração): modo seguro."""
    store_calls.append((threading.current_thread().name, [g["id"] for g in generators], None))
    commits.append((threading.current_thread().name, time.monotonic()))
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
industrial_store.refresh_observed_alarms = fenced_store
industrial_store.claim_alarm_writer = fake_claim
industrial_store.escalate_active_alarms = fake_escalate
industrial_store.list_alarms = lambda active_only=True: []
user = {"email": "test@local", "role": "administrador", "name": "test"}
status = industrial_routes.alarms_worker_status

# 0) Limites de produção: período <= 10 s; heartbeat travado após 30 - 10 - 1 = 19 s; a troca
#    ocorre até 20 s e o novo ciclo (trabalho <= período) grava antes de 30 s.
assert subprocess.run(
    [sys.executable, "-c", "import os; os.environ['RC_ALARMS_REFRESH_SECONDS']='600'\n"
     "from app import industrial_routes as r; print(r.ALARMS_REFRESH_SECONDS, r._stuck_after(), "
     "r.ALARMS_DEADLINE_SECONDS, r.ALARMS_WATCHDOG_SECONDS)"],
    cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, check=True,
).stdout.split() == ["10.0", "19.0", "30.0", "1.0"]
assert industrial_routes._store_supports_fence()

# R5: TODA escrita de alarmes passa pela barreira. Varredura do código de produção: fora do
# store, refresh_observed_alarms só é chamado com writer_generation, e process_escalations
# (refresh SEM geração) não tem chamador; o worker.py operacional não grava alarmes.
import ast  # noqa: E402

app_dir = Path(__file__).resolve().parents[1] / "app"
for source in sorted(app_dir.glob("*.py")):
    if source.name == "industrial_store.py":
        continue
    for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, "attr", getattr(node.func, "id", ""))
        assert name != "process_escalations", f"{source.name}:{node.lineno} grava alarmes sem geração"
        if name == "refresh_observed_alarms":
            kwargs = {k.arg for k in node.keywords}
            assert "writer_generation" in kwargs, f"{source.name}:{node.lineno} refresh sem geração"
worker_source = (app_dir / "worker.py").read_text(encoding="utf-8")
assert "process_escalations" not in worker_source and "refresh_observed_alarms" not in worker_source
print("Alarmes: toda escrita de alarmes em produção passa pela barreira de geração "
      "(worker.py não grava alarmes; process_escalations sem chamador): OK")

# 1) Sem NENHUM GET, período fixo medido (0,4 s de trabalho, período 1 s).
calls["mode"], calls["work"] = "work", 0.4
t0 = time.monotonic()
industrial_routes.start_alarms_worker()
industrial_routes.start_alarms_worker()  # idempotente
assert wait_for(lambda: len(commits) >= 4, 10), commits
starts = calls["starts"][:4]
gaps = [b - a for a, b in zip(starts, starts[1:])]
assert starts[0] - t0 < 0.5 and all(0.85 <= g <= 1.2 for g in gaps), (starts[0] - t0, gaps)
assert 0.35 <= status()["lastCycleSeconds"] <= 0.8 and len(alive_workers()) == 1
print(f"Alarmes sem GET: período medido {[round(g, 2) for g in gaps]} s com 0,4 s de trabalho: OK")

# 1b) Trabalho maior que o período: sem acúmulo e com descanso mínimo (0,5 s) entre ciclos.
calls["work"] = 1.3
n0 = len(calls["starts"])
assert wait_for(lambda: len(calls["starts"]) >= n0 + 3, 10)
gaps = [b - a for a, b in zip(calls["starts"][n0:n0 + 3], calls["starts"][n0 + 1:n0 + 3])]
assert all(1.7 <= g <= 2.1 for g in gaps) and status()["overruns"] >= 1, (gaps, status())
calls["mode"] = "fast"
print(f"Alarmes: trabalho lento repetido mantém descanso mínimo ({[round(g, 2) for g in gaps]} s): OK")

# 2) GET só lê, não chama o watchdog e não espera o ciclo.
calls["mode"] = "slow"
n = 30
durations = [0.0] * n
barrier = threading.Barrier(n)


def get_alarms(i):
    barrier.wait()
    t1 = time.monotonic()
    assert industrial_routes.alarms(True, user=user) == []
    durations[i] = time.monotonic() - t1


threads = [threading.Thread(target=get_alarms, args=(i,)) for i in range(n)]
for thread in threads:
    thread.start()
for thread in threads:
    thread.join(30)
assert max(durations) < 0.3, f"GET de alarmes esperou: {max(durations):.2f}s"
assert "_check_worker" not in industrial_routes.alarms.__code__.co_names
calls["mode"] = "fast"
print(f"Alarmes: 30 GETs concorrentes em {max(durations) * 1000:.0f} ms, GET não aciona watchdog: OK")

# 3) Erro no ciclo: 'running' volta a False e o mesmo worker continua.
calls["mode"] = "boom"
e0 = status()["errors"]
assert wait_for(lambda: status()["errors"] >= e0 + 2, 10)
calls["mode"] = "fast"
n0 = len(commits)
assert wait_for(lambda: len(commits) > n0, 5) and wait_for(lambda: not status()["running"], 3)
print("Alarmes: erro no ciclo não prende 'running' nem para o worker: OK")

# 4) Thread morta (SystemExit) -> recriada; 1 viva.
r0, old = status()["restarts"], alive_workers()[0]
calls["mode"] = "die"
assert wait_for(lambda: not old.is_alive(), 5)
n0 = len(commits)
assert wait_for(lambda: len(commits) > n0, 5) and status()["restarts"] == r0 + 1
assert len(alive_workers()) == 1
print("Alarmes: watchdog recria worker morto (1 thread viva): OK")

# 5) Gerador pendente: preservado, os demais aplicados no MESMO ciclo (não congela o parque).
calls["pending"] = {"g1"}
n0 = len(store_calls)
assert wait_for(lambda: len(store_calls) > n0 + 1, 5)
_name, ids, preserved = store_calls[-1]
assert ids == ["g1", "g2"] and preserved == ["g1"], store_calls[-1]
calls["pending"] = set()
print("Alarmes: gerador pendente preservado, os demais gravados no mesmo ciclo: OK")

# 5b) Escalonamento só depois de COMMIT guardado, pelo worker com geração atual.
n0 = len(commits)
assert wait_for(lambda: len(commits) > n0 + 1, 5)
assert escalations, "escalonamento não rodou"
for esc_name, esc_at in escalations:
    assert any(c[0] == esc_name and c[1] <= esc_at for c in commits), (esc_name, esc_at)
print("Alarmes: escalonamento roda no worker guardado logo após cada COMMIT: OK")

# 6) Worker travado: troca por heartbeat dentro do prazo (escala: prazo 3 s, período 0,5 s,
#    watchdog 0,2 s -> travado após 2,3 s). O antigo destrava depois e NÃO grava.
industrial_routes.ALARMS_DEADLINE_SECONDS = 3.0
industrial_routes.ALARMS_REFRESH_SECONDS = 0.5
industrial_routes.ALARMS_WATCHDOG_SECONDS = 0.2
assert wait_for(lambda: len(commits) >= 2 and commits[-1][1] > time.monotonic() - 0.8, 5)
release.clear()
hung = alive_workers()[0]
calls["mode"] = "hang"
assert wait_for(lambda: status()["running"], 3)
last_commit_before = commits[-1][1]
calls["mode"] = "fast"  # o novo worker não trava
assert wait_for(lambda: any(c[0] != hung.name and c[1] > last_commit_before for c in commits), 6)
first_after = next(c[1] for c in commits if c[0] != hung.name and c[1] > last_commit_before)
gap = first_after - last_commit_before
assert gap <= industrial_routes.ALARMS_DEADLINE_SECONDS, f"alarmes sem gravar por {gap:.2f}s"
assert hung.is_alive() and status()["stuck"] >= 1 and len(alive_workers()) == 2
release.set()
assert wait_for(lambda: hung.name in rejected, 5), (rejected, store_calls[-3:])
assert wait_for(lambda: not hung.is_alive(), 5), "worker antigo não saiu"
assert not any(c[0] == hung.name and c[1] > last_commit_before for c in commits)
print(f"Alarmes: worker travado trocado; maior intervalo sem gravar {gap:.2f}s <= prazo "
      f"{industrial_routes.ALARMS_DEADLINE_SECONDS:.0f}s (escala de 30 s); o antigo destravou e "
      "teve a gravação recusada: OK")

def app_main_health_ok():
    from app import db as app_db, main as app_main  # noqa: PLC0415
    app_db.init_db()
    health = app_main.health()
    return health["degraded"] == [] and health["alarmsWorker"]["lastCommitAgeSeconds"] < 1.0


# 6b) Heartbeat só avança com COMMIT bem-sucedido: ciclos que terminam com erro (rollback) não
#     contam. A saúde degrada após o prazo sem COMMIT e o watchdog troca o worker.
c_runs, r0 = status()["runs"], status()["restarts"]
e_before = len(escalations)
calls["store"] = "fail"
assert wait_for(lambda: status()["lastCommitAgeSeconds"] is not None
                and status()["lastCommitAgeSeconds"] > industrial_routes.ALARMS_DEADLINE_SECONDS, 10), status()
assert status()["runs"] > c_runs + 2, "ciclos deveriam continuar rodando (sem COMMIT)"
assert status()["degraded"] and status()["restarts"] > r0, status()
from app import db as _db6, main as _main6  # noqa: E402
_db6.init_db()
assert _main6.health()["degraded"] == ["alarms_worker"]
time.sleep(0.6)
assert len(escalations) == e_before, "escalou sem COMMIT"
calls["store"] = "fast"
assert wait_for(lambda: not status()["degraded"] and status()["lastCommitAgeSeconds"] < 1.0, 10), status()
assert app_main_health_ok()
assert wait_for(lambda: status()["abandonedAlive"] == 0 and len(alive_workers()) == 1, 10), status()
print("Alarmes: ciclos com rollback não avançam o heartbeat; sem COMMIT por > prazo -> degraded e "
      "worker trocado; volta ao normal com o próximo COMMIT: OK")

# 7) Teto de threads abandonadas atingido: MODO SEGURO explícito (log, sem novo worker,
#    health degradado); quando as abandonadas terminam, volta ao normal e grava.
release.clear()
calls["mode"] = "hang"
assert wait_for(lambda: status()["mode"] == "seguro", 25), status()
assert status()["abandonedAlive"] == industrial_routes.ALARMS_MAX_ABANDONED
time.sleep(2.0)
assert len(alive_workers()) == industrial_routes.ALARMS_MAX_ABANDONED + 1, len(alive_workers())
assert wait_for(lambda: status()["degraded"], 5), status()
from app import db as app_db, main as app_main  # noqa: E402
app_db.init_db()
health = app_main.health()
assert health["ok"] is True and health["degraded"] == ["alarms_worker"], health
assert health["alarmsWorker"]["mode"] == "seguro"
calls["mode"] = "fast"
release.set()
assert wait_for(lambda: status()["mode"] == "normal" and not status()["degraded"], 10), status()
assert wait_for(lambda: len(alive_workers()) == 1, 10), alive_workers()
n0 = len(commits)
assert wait_for(lambda: len(commits) > n0, 6)
assert app_main.health()["degraded"] == []
print(f"Alarmes: teto de {industrial_routes.ALARMS_MAX_ABANDONED} threads abandonadas -> modo seguro "
      "(sem novo worker, /api/health degraded=['alarms_worker']); recupera e grava ao destravar: OK")

# 8) Shutdown com gravação JÁ ADMITIDA (transação aberta): a invalidação espera o COMMIT
#    (lock de escrita) e, depois que stop retorna, nenhuma gravação confirma.
calls["store"] = "hold"
store_release.clear()
assert wait_for(lambda: calls["store"] == "hold" and sqlite_write_lock.locked(), 5)
stopped = {}
stopper = threading.Thread(target=lambda: (industrial_routes.stop_alarms_worker(), stopped.setdefault("at", time.monotonic())))
stopper.start()
time.sleep(0.5)
assert "at" not in stopped, "invalidação passou por cima da transação aberta"
calls["store"] = "fast"
store_release.set()
stopper.join(10)
held_commit = commits[-1][1]
assert held_commit <= stopped["at"], "commit admitido terminou depois da invalidação"
time.sleep(1.5)
assert all(c[1] <= stopped["at"] for c in commits), "gravação confirmada após o shutdown"
print("Alarmes: shutdown durante gravação admitida espera o COMMIT; depois dele nada confirma: OK")

# 9) Store antigo (sem barreira de geração/escalonamento): NENHUMA escrita de alarmes (R5),
#    modo seguro explícito desde o startup e saúde degradada; worker travado não é substituído.
industrial_store.refresh_observed_alarms = plain_store
del industrial_store.claim_alarm_writer
assert not industrial_routes._store_supports_fence()
n_store = len(store_calls)
industrial_routes.start_alarms_worker()
assert status()["mode"] == "seguro"
s0 = status()["skippedNoFence"]
assert wait_for(lambda: status()["skippedNoFence"] > s0 + 2, 5)
assert len(store_calls) == n_store, "store sem barreira recebeu escrita de alarmes"
assert wait_for(lambda: status()["degraded"], 6), status()
release.clear()
calls["mode"] = "hang"
assert wait_for(lambda: status()["running"], 3)
r0 = status()["restarts"]
time.sleep(3.5)  # > prazo em escala
assert status()["restarts"] == r0 and len(alive_workers()) == 1
assert status()["mode"] == "seguro" and status()["degraded"]
calls["mode"] = "fast"
release.set()
industrial_routes.stop_alarms_worker()
assert len(store_calls) == n_store
print("Alarmes: store sem barreira de geração = modo seguro sem nenhuma escrita de alarmes, "
      "degradado e sem substituir travado: OK")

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
