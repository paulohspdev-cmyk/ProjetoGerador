"""Regressão do incidente FAB-0071: convoy no caminho GET de /api/generators e alarms.

Antes: rapid.read_channels segurava _cache_lock durante o subprocess .NET; com cache
expirado, todas as requisições concorrentes esperavam o reader lento em fila (futex). A
overlay também gravava no SQLite (save_telemetry_snapshot) dentro do GET.
Agora: um único líder consulta FORA do lock e quem chega recebe o cache anterior; o GET
só enfileira o snapshot para um gravador de fundo (coalescido e com throttle por gerador).
"""

import ast
import json
import os
import subprocess
import tempfile
import threading
import time
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-rapid-convoy-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "convoy.db")
os.environ["RC_TELEMETRY_SNAPSHOT_MIN_SECONDS"] = "1"

from app import db, rapid  # noqa: E402

READER_SECONDS = 1.5
launches = {"reader": 0, "systemctl": 0}
original_run = subprocess.run


def fake_run(cmd, *args, **kwargs):
    if cmd and cmd[0] == "dotnet":
        launches["reader"] += 1
        time.sleep(READER_SECONDS)  # reader .NET lento
        nums = [int(n) for n in cmd[4:]]
        payload = {"channels": [{"cnl": n, "val": launches["reader"], "stat": 1, "defined": True} for n in nums]}
        return subprocess.CompletedProcess(cmd, 0, json.dumps(payload), "")
    if cmd and cmd[0] == "systemctl":
        launches["systemctl"] += 1
        time.sleep(0.8)  # systemctl lento
        return subprocess.CompletedProcess(cmd, 0, "active\n", "")
    return original_run(cmd, *args, **kwargs)


rapid.subprocess.run = fake_run
rapid._reader_ready = lambda: ""


def concurrent(fn, n=30):
    results, durations = [None] * n, [0.0] * n
    barrier = threading.Barrier(n)

    def worker(i):
        barrier.wait()
        started = time.monotonic()
        results[i] = fn()
        durations[i] = time.monotonic() - started

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(n)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert not any(thread.is_alive() for thread in threads), "requisições presas"
    return results, durations


# 1) Cold start: 30 GETs simultâneos -> 1 único reader; todos recebem o mesmo dado.
results, durations = concurrent(lambda: rapid.read_channels([1001, 1002]))
assert launches["reader"] == 1, launches
assert all(r[0][1001]["val"] == 1 for r in results), results[:2]
assert max(durations) < READER_SECONDS + 1.0, max(durations)
print(f"Convoy cold start: 30 GETs, 1 reader, máx {max(durations):.2f}s: OK")

# 2) Cache expirado + reader lento: só o líder espera; os demais recebem o cache anterior já.
rapid._cache["at"] = time.monotonic() - rapid.RAPID_CACHE_TTL - 1
results, durations = concurrent(lambda: rapid.read_channels([1001, 1002]))
assert launches["reader"] == 2, launches
followers = sorted(durations)[:-1]
assert max(followers) < 0.3, f"seguidores esperaram o reader: {max(followers):.2f}s (convoy)"
assert sum(1 for r in results if r[0][1001]["val"] == 1) == 29, "seguidores servem o cache anterior"
assert rapid.read_channels([1001])[0][1001]["val"] == 2, "cache atualizado pelo líder"
print(f"Convoy cache expirado: 29 de 30 GETs servidos do cache em {max(followers) * 1000:.0f} ms: OK")

# 3) _collector_error: systemctl lento não enfileira os GETs.
rapid.production_mode = lambda: True
rapid._collector_cache.update(at=0.0, error="")
_, durations = concurrent(rapid._collector_error, n=20)
assert launches["systemctl"] == 1, launches
assert sorted(durations)[-2] < 0.3, f"GETs esperaram o systemctl: {sorted(durations)[-2]:.2f}s"
rapid.production_mode = lambda: False
print("Convoy _collector_error: 1 systemctl, demais GETs sem espera: OK")

# 4) GET não grava: banco travado (escrita lenta) não segura quem enfileira snapshot.
writes = []
original_save = db.save_telemetry_snapshot


SAVE_SECONDS = {"value": 2.0}


def slow_save(generator_id, values, defined=None, **kwargs):
    time.sleep(SAVE_SECONDS["value"])  # SQLite ocupado por outro escritor
    writes.append((generator_id, dict(values), time.monotonic()))


db.save_telemetry_snapshot = slow_save
started = time.monotonic()
for i in range(100):
    rapid.queue_telemetry_snapshot(f"gen-{i % 3}", {"rpm": i, "fuel_level": 50}, ["rpm", "fuel_level"])
elapsed = time.monotonic() - started
assert elapsed < 0.2, f"enfileirar 100 snapshots levou {elapsed:.2f}s"
snap = rapid.latest_telemetry_snapshot("gen-0")
assert snap["values"]["rpm"] == 99, "last-known imediato em memória"
latest = {"gen-0": 99, "gen-1": 97, "gen-2": 98}


def persisted():
    last = {}
    for gid, values, _at in writes:
        last[gid] = values["rpm"]
    return last


deadline = time.monotonic() + 20
while persisted() != latest and time.monotonic() < deadline:
    time.sleep(0.05)
assert persisted() == latest, (persisted(), writes)
per_gen = {gid: sum(1 for w in writes if w[0] == gid) for gid in latest}
assert all(count <= 2 for count in per_gen.values()), f"não coalesceu: {per_gen}"
# Throttle: duas leituras seguidas do mesmo gerador -> 2ª escrita >= intervalo mínimo (1 s).
SAVE_SECONDS["value"] = 0.0
writes.clear()
rapid.queue_telemetry_snapshot("gen-9", {"rpm": 1}, ["rpm"])
time.sleep(0.2)
rapid.queue_telemetry_snapshot("gen-9", {"rpm": 2}, ["rpm"])
deadline = time.monotonic() + 5
while len(writes) < 2 and time.monotonic() < deadline:
    time.sleep(0.02)
assert [w[1]["rpm"] for w in writes] == [1, 2], writes
assert writes[1][2] - writes[0][2] >= 0.9, f"throttle por gerador: {writes[1][2] - writes[0][2]:.2f}s"
db.save_telemetry_snapshot = original_save
print(f"GET não grava: 100 snapshots enfileirados em {elapsed * 1000:.0f} ms com banco lento; "
      f"persistido = mais recente, escritas por gerador {per_gen}, throttle: OK")

# 5) Estático: a única chamada a db.save_telemetry_snapshot em rapid.py é o gravador de fundo.
tree = ast.parse(Path(rapid.__file__).read_text(encoding="utf-8"))
callers = set()
for node in ast.walk(tree):
    if isinstance(node, ast.FunctionDef):
        for sub in ast.walk(node):
            if (
                isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and sub.func.attr == "save_telemetry_snapshot"
            ):
                callers.add(node.name)
assert callers == {"_snapshot_writer"}, callers
print("Estático: overlay não chama db.save_telemetry_snapshot (só o gravador de fundo): OK")

print("RC Geradores convoy do caminho GET (FAB-0071): OK")
