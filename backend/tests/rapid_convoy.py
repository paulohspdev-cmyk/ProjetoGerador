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

db.init_db()
# FAB-0097 R2: só o produtor persiste; este processo de teste assume o papel.
os.environ["RC_TELEMETRY_SNAPSHOT_PRODUCER"] = "1"


def _batch_via_single(items):
    """O gravador grava em lote (db.save_telemetry_snapshots); aqui o lote delega à função
    unitária para os cenários abaixo poderem trocá-la (registro, lenta, falha)."""
    count = 0
    for gid, values, defined, kwargs in items:
        db.save_telemetry_snapshot(gid, values, defined, **kwargs)
        count += 1
    return count


db.save_telemetry_snapshots = _batch_via_single
original_save_db = db.save_telemetry_snapshot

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


# 1) Cold start: 30 GETs simultâneos -> 1 único reader; sem cache, os seguidores NÃO esperam:
#    recebem ({}, "sem dado ainda") na hora e não ocupam worker.
before = time.time()
results, durations = concurrent(lambda: rapid.read_channels([1001, 1002]))
assert launches["reader"] == 1, launches
leaders = [r for r in results if r[0]]
busy = [r for r in results if not r[0]]
assert len(leaders) == 1 and len(busy) == 29, (len(leaders), len(busy))
assert all(r[1] == rapid.READER_BUSY_ERROR for r in busy), busy[:2]
followers = sorted(durations)[:-1]
assert max(followers) < 0.3, f"seguidores sem cache esperaram o reader: {max(followers):.2f}s"
first_at = leaders[0][0][1001]["at"]
assert before + READER_SECONDS - 0.2 <= first_at <= time.time(), "carimbo = fim real da amostra"
print(f"Convoy cold start: 1 reader; 29 GETs sem cache respondem 'sem dado ainda' em "
      f"{max(followers) * 1000:.0f} ms: OK")

# 2) Cache expirado + reader lento: só o líder espera; os demais recebem o cache anterior já,
#    com o carimbo ORIGINAL da amostra (servir cache não renova o frescor).
rapid._cache["at"] = time.monotonic() - rapid.RAPID_CACHE_TTL - 1
results, durations = concurrent(lambda: rapid.read_channels([1001, 1002]))
assert launches["reader"] == 2, launches
followers = sorted(durations)[:-1]
assert max(followers) < 0.3, f"seguidores esperaram o reader: {max(followers):.2f}s (convoy)"
stale = [r for r in results if r[0][1001]["val"] == 1]
assert len(stale) == 29, "seguidores servem o cache anterior"
assert all(r[0][1001]["at"] == first_at for r in stale), "cache servido manteve o carimbo da amostra"
fresh = rapid.read_channels([1001])[0][1001]
assert fresh["val"] == 2 and fresh["at"] > first_at, "cache atualizado pelo líder"
# Cache parcial: canal fora da consulta anterior não vira valor atual.
rapid._cache["at"] = time.monotonic() - rapid.RAPID_CACHE_TTL - 1
rapid._reader_inflight.set()
try:
    partial, _err = rapid.read_channels([1001, 1009])
finally:
    rapid._reader_inflight.clear()
assert 1009 not in partial and partial[1001]["at"] == fresh["at"], partial
print(f"Convoy cache expirado: 29 de 30 GETs servidos do cache em {max(followers) * 1000:.0f} ms, "
      "carimbo original preservado, parcial sem inventar canal: OK")

# 2b) Overlay: frescor calculado pelo carimbo real da amostra, nunca pelo instante do GET.
generator = {
    "id": "gen-fresh", "tag": "GENF", "name": "G", "customer": "", "site": "S",
    "controller_type": "COMAP", "controller_model": "InteliGen 200", "transport": "reverse_tcp",
    "host": "", "listen_port": 15001, "modbus_unit": 1, "rapid_device_num": 200,
    "nominal_power_kw": 500.0, "fuel_capacity_l": 550.0, "enabled": True,
}
binding = {**{k: generator[k] for k in ("tag", "controller_type", "controller_model",
                                         "transport", "listen_port", "modbus_unit",
                                         "rapid_device_num")},
           "generator_id": generator["id"],
           "channels": {"rpm": {"cnl": 1001, "scale": 1}, "frequency": {"cnl": 1002, "scale": 1}}}
rapid.load_bindings = lambda: [binding]
rapid._load_bridge_status = lambda: {"updatedAt": 9999999999, "ports": [
    {"remotePort": 15001, "connected": True, "lastRxAt": 9999999999, "lastTxAt": 9999999999,
     "timeouts": 0, "errors": 0}]}
real_read = rapid.read_channels
overlay_saves = []
db.save_telemetry_snapshot = lambda gid, values, defined=None, **kw: overlay_saves.append((gid, kw))
sample = time.time() - 3
rapid.read_channels = lambda _n: ({1001: {"val": 1500, "stat": 1, "defined": True, "at": sample},
                                   1002: {"val": 60.0, "stat": 1, "defined": True, "at": sample}}, "")
row = rapid.overlay_generators([generator])[0]
assert row["telemetryStale"] is False and row["status"] == "online", row["status"]
assert row["lastTelemetryAt"] == int(sample), (row["lastTelemetryAt"], int(sample))
assert row["dataAgeSeconds"] >= 3, "idade vem da amostra, não do instante do GET"
old = time.time() - rapid.RAPID_SAMPLE_MAX_AGE - 5
rapid.read_channels = lambda _n: ({1001: {"val": 1500, "stat": 1, "defined": True, "at": old},
                                   1002: {"val": 60.0, "stat": 1, "defined": True, "at": old}}, "")
row = rapid.overlay_generators([generator])[0]
assert row["telemetryStale"] is True and row["status"] != "online", (row["status"], row["telemetryStale"])
assert "Amostra do motor de telemetria expirada" in row["lastError"], row["lastError"]
rapid.read_channels = lambda _n: ({}, rapid.READER_BUSY_ERROR)
row = rapid.overlay_generators([generator])[0]
assert row["status"] != "online" and row["definedMetrics"] == []
assert row["telemetryPending"] is True and row["telemetryStale"] is False, "sem amostra != stale"
rapid.read_channels = real_read
# Isola os próximos casos: espera o gravador drenar o que a overlay enfileirou.
deadline = time.monotonic() + 5
while (rapid.snapshot_writer_stats()["pending"] or not overlay_saves) and time.monotonic() < deadline:
    time.sleep(0.05)
time.sleep(0.2)
assert rapid.snapshot_writer_stats()["pending"] == 0
assert overlay_saves[0][0] == "gen-fresh", overlay_saves
assert overlay_saves[0][1]["updated_at"] == int(sample), overlay_saves
assert overlay_saves[0][1]["metric_at"] == {"rpm": int(sample), "frequency": int(sample)}, overlay_saves
db.save_telemetry_snapshot = original_save_db
print("Overlay: amostra recente = online; amostra velha = stale; 'sem dado ainda' = pendente: OK")

# 2c) Q01 R2: líder filtrado por gerador + consulta ampla não gera COMM_LOSS falso.
#     O reader lê SEMPRE os canais de todos os bindings; amostra por canal com carimbo próprio;
#     gerador ainda sem amostra fica "pendente" (não stale); frescor só pela idade da amostra.
from app import industrial_store  # noqa: E402

db.save_telemetry_snapshot = lambda gid, values, defined=None, **kw: None
g1 = {**generator, "id": "gen-a", "tag": "GA", "listen_port": 15001}
g2 = {**generator, "id": "gen-b", "tag": "GB", "listen_port": 15002}
b1 = {**binding, "generator_id": "gen-a", "tag": "GA", "listen_port": 15001,
      "channels": {"rpm": {"cnl": 1001, "scale": 1}, "frequency": {"cnl": 1002, "scale": 1}}}
b2 = {**binding, "generator_id": "gen-b", "tag": "GB", "listen_port": 15002,
      "channels": {"rpm": {"cnl": 2001, "scale": 1}, "frequency": {"cnl": 2002, "scale": 1}}}
rapid.load_bindings = lambda: [b1, b2]
rapid._load_bridge_status = lambda: {"updatedAt": 9999999999, "ports": [
    {"remotePort": port, "connected": True, "lastRxAt": 9999999999, "lastTxAt": 9999999999,
     "timeouts": 0, "errors": 0} for port in (15001, 15002)]}
reader_cmds = []
inner_run = rapid.subprocess.run


def recording_run(cmd, *args, **kwargs):
    if cmd and cmd[0] == "dotnet":
        reader_cmds.append([int(n) for n in cmd[4:]])
    return inner_run(cmd, *args, **kwargs)


rapid.subprocess.run = recording_run
with rapid._cache_lock:  # processo novo: nada amostrado ainda
    rapid._channel_store.clear()
    rapid._cache.update(at=0.0, channels={}, error="", requested=set())
leader_rows = {}
leader = threading.Thread(target=lambda: leader_rows.update(rows=rapid.overlay_generators([g1])))
leader.start()
time.sleep(0.3)  # líder filtrado (só gen-a) está no reader
cold = {row["id"]: row for row in rapid.overlay_generators([g1, g2])}
leader.join(10)
assert reader_cmds[-1] == [1001, 1002, 2001, 2002], f"líder filtrado leu só parte: {reader_cmds[-1]}"
for gid in ("gen-a", "gen-b"):
    assert cold[gid].get("telemetryPending") is True, cold[gid]
    assert cold[gid]["telemetryStale"] is False and cold[gid]["definedMetrics"] == []
warm = {row["id"]: row for row in rapid.overlay_generators([g1, g2])}
assert all(warm[g]["status"] == "online" and not warm[g]["telemetryStale"] for g in warm), warm
# Cache vencido + novo líder filtrado em curso: a consulta ampla recebe as amostras por canal.
rapid._cache["at"] = time.monotonic() - rapid.RAPID_CACHE_TTL - 1
leader = threading.Thread(target=lambda: rapid.overlay_generators([g1]))
leader.start()
time.sleep(0.3)
during = {row["id"]: row for row in rapid.overlay_generators([g1, g2])}
leader.join(10)
assert all(during[g]["status"] == "online" and not during[g]["telemetryStale"] for g in during), {
    g: (during[g]["status"], during[g]["telemetryStale"], during[g]["lastError"]) for g in during}
# Efeito no alarme (refresh_observed_alarms real): nenhum COMM_LOSS para gen-b.
industrial_store.refresh_observed_alarms(list(during.values()))
codes = {(a["generator_id"], a["code"]) for a in industrial_store.list_alarms(True)}
assert not any(code == "COMM_LOSS" for _gid, code in codes), codes
# Frescor por canal: só a amostra velha de gen-b fica stale; gen-a segue online.
with rapid._cache_lock:
    for n in (2001, 2002):
        rapid._channel_store[n]["at"] -= rapid.RAPID_SAMPLE_MAX_AGE + 5
    rapid._cache["at"] = time.monotonic()
    rapid._cache["requested"] = {1001, 1002, 2001, 2002}
aged = {row["id"]: row for row in rapid.overlay_generators([g1, g2])}
assert aged["gen-a"]["status"] == "online" and not aged["gen-a"]["telemetryStale"]
assert aged["gen-b"]["telemetryStale"] is True and "expirada" in aged["gen-b"]["lastError"]
rapid.subprocess.run = inner_run
time.sleep(0.2)
with rapid._snapshot_cv:
    rapid._snapshot_pending.clear()
db.save_telemetry_snapshot = original_save_db
print("Líder filtrado + consulta ampla: reader lê todos os bindings, sem amostra = pendente "
      "(não stale), amostra por canal, sem COMM_LOSS falso no alarme; frescor pela idade: OK")

# 2d) Q01 R3: cold start CONCORRENTE em produção (production_mode=True): reader e systemctl
#     lentos, 20 overlays simultâneas. Nenhuma linha pode sair stale/offline (COMM_LOSS) antes
#     da primeira leitura: sem amostra ou sem verificação do coletor = pendente.
db.save_telemetry_snapshot = lambda gid, values, defined=None, **kw: None
rapid.production_mode = lambda: True
real_device_at = rapid._device_collection_at
rapid._device_collection_at = lambda generator: (int(time.time()), "")  # sessão Normal
with rapid._cache_lock:
    rapid._channel_store.clear()
    rapid._cache.update(at=0.0, channels={}, error="", requested=set())
with rapid._collector_lock:
    rapid._collector_cache.update(at=0.0, error="")
systemctl_before = launches["systemctl"]
rows, _durations = concurrent(lambda: rapid.overlay_generators([g1, g2]), n=20)
flat = [row for batch in rows for row in batch]
assert launches["systemctl"] == systemctl_before + 1, launches
assert not any(row["telemetryStale"] for row in flat), [
    (row["id"], row["status"], row["lastError"]) for row in flat if row["telemetryStale"]]
assert all(row["status"] != "offline" for row in flat)
assert all(row.get("telemetryPending") or row["status"] == "online" for row in flat)
pending_msgs = {row["lastError"] for row in flat if row.get("telemetryPending")}
assert pending_msgs <= {"Aguardando verificação do coletor Rapid",
                        "Aguardando primeira amostra do motor de telemetria"}, pending_msgs
assert any("coletor" in msg for msg in pending_msgs), pending_msgs
warm = {row["id"]: row for row in rapid.overlay_generators([g1, g2])}
assert all(warm[g]["status"] == "online" and not warm[g].get("telemetryPending") for g in warm), warm
# Coletor realmente inativo continua falha fechada (stale), não pendente.
rapid.subprocess.run = lambda cmd, *a, **k: (
    subprocess.CompletedProcess(cmd, 3, "inactive\n", "") if cmd[0] == "systemctl" else fake_run(cmd, *a, **k))
with rapid._collector_lock:
    rapid._collector_cache.update(at=0.0, error="")
down = rapid.overlay_generators([g1])[0]
assert down["telemetryStale"] is True and "Coletor Rapid indisponível" in down["lastError"], down["lastError"]
rapid.subprocess.run = fake_run
rapid._device_collection_at = real_device_at
rapid.production_mode = lambda: False
with rapid._collector_lock:
    rapid._collector_cache.update(at=0.0, error="")
time.sleep(0.2)
with rapid._snapshot_cv:
    rapid._snapshot_pending.clear()
db.save_telemetry_snapshot = original_save_db
print(f"Cold start concorrente em produção: {len(flat)} linhas, 1 systemctl, nenhuma stale/offline "
      f"(pendentes: {sorted(pending_msgs)}); coletor inativo segue stale: OK")

# 3) _collector_error: systemctl lento não enfileira os GETs.
rapid.production_mode = lambda: True
rapid._collector_cache.update(at=0.0, error="")
systemctl_before = launches["systemctl"]
_, durations = concurrent(rapid._collector_error, n=20)
assert launches["systemctl"] == systemctl_before + 1, launches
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
# Retry: falha de escrita não perde o dado; o mesmo snapshot é regravado no próximo ciclo.
attempts = []


def flaky_save(generator_id, values, defined=None, **kwargs):
    attempts.append((generator_id, dict(values)))
    if len(attempts) == 1:
        raise RuntimeError("database is locked (sintético)")


db.save_telemetry_snapshot = flaky_save
rapid.queue_telemetry_snapshot("gen-retry", {"rpm": 42}, ["rpm"])
deadline = time.monotonic() + 6
while len(attempts) < 2 and time.monotonic() < deadline:
    time.sleep(0.05)
assert attempts == [("gen-retry", {"rpm": 42}), ("gen-retry", {"rpm": 42})], attempts
assert rapid.snapshot_writer_stats()["retries"] >= 1
db.save_telemetry_snapshot = original_save
print(f"GET não grava: 100 snapshots enfileirados em {elapsed * 1000:.0f} ms com banco lento; "
      f"persistido = mais recente, escritas por gerador {per_gen}, throttle, retry após falha: OK")

# 5) Estático: a única chamada a db.save_telemetry_snapshot em rapid.py é o gravador de fundo.
tree = ast.parse(Path(rapid.__file__).read_text(encoding="utf-8"))
callers = set()
for node in ast.walk(tree):
    if isinstance(node, ast.FunctionDef):
        for sub in ast.walk(node):
            if (
                isinstance(sub, ast.Call)
                and isinstance(sub.func, ast.Attribute)
                and sub.func.attr in {"save_telemetry_snapshot", "save_telemetry_snapshots"}
            ):
                callers.add(node.name)
assert callers == {"_snapshot_writer"}, callers
print("Estático: overlay não chama db.save_telemetry_snapshot (só o gravador de fundo): OK")

print("RC Geradores convoy do caminho GET (FAB-0071): OK")
