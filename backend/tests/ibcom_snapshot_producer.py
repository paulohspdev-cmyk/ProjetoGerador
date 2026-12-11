"""FAB-0099: o produtor único de snapshot (FAB-0097) precisa incluir o IB-COM.

Cenário de produção (drop-in 70-ibcom-snapshot.conf):
- API: roda o coletor IB-COM (main.py -> ibcom_web.start_background), não é o produtor;
- worker: produtor, com RC_IBCOM_WEB_MODE=snapshot; não coleta IB-COM, só lê o snapshot gravado.
Regressão: com a API só em memória, ninguém gravava o snapshot IB-COM e o worker via G-127/G-204
STALE. Alarme/evento/histórico precisam disso sem ninguém com o painel aberto. Prova:
0. SEM NENHUMA REQUISIÇÃO: a bomba da API grava G-127/G-204 continuamente (intervalo próprio,
   abaixo da validade de 20 s; o geral é 30 s), sem reader .NET, e o worker os vê online e não
   stale; num processo em modo snapshot a bomba não faz nada;
1. API (GET): leitura IB-COM direta é persistida; Rapid continua só em memória na API;
2. worker (modo snapshot, processo novo = memória vazia): IB-COM online e não stale a partir do
   que a API gravou, sem nunca chamar o coletor IB-COM;
3. o eco do worker no modo snapshot não é regravado (não sobrescreve a linha da API com dado
   mais velho); o Rapid continua persistido pelo worker;
4. sem gravação nova da API, o worker expira o IB-COM (nada velho vira atual).
"""
import json
import os
import tempfile
import time
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-ibcom-producer-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "ibcom.db")
os.environ["RC_RAPID_BINDINGS"] = str(Path(tmp.name) / "rapid-bindings.json")
os.environ.pop("RC_TELEMETRY_SNAPSHOT_MIN_SECONDS", None)  # geral = 30 s (produção)
os.environ["RC_IBCOM_SNAPSHOT_PUMP_SECONDS"] = "2"
os.environ["RC_IBCOM_SNAPSHOT_MIN_SECONDS"] = "1"
os.environ.pop("RC_ENVIRONMENT", None)
os.environ.pop("RC_IBCOM_WEB_MODE", None)

from app import db, ibcom_web, rapid  # noqa: E402

db.init_db()
IBCOM = ("G-127", "G-204")


def generator(i, tag):
    return {
        "id": f"gen-{tag.lower()}", "tag": tag, "name": tag, "customer": "", "site": "S",
        "controller_type": "COMAP", "controller_model": "InteliGen 200", "transport": "reverse_tcp",
        "host": "", "listen_port": 15100 + i, "modbus_unit": 1, "rapid_device_num": 300 + i,
        "nominal_power_kw": 500.0, "fuel_capacity_l": 550.0, "power_topology": "auto", "enabled": True,
    }


generators = [generator(i, tag) for i, tag in enumerate((*IBCOM, "G-RAPID"))]
ids = {g["tag"]: g["id"] for g in generators}
with db.connect() as conn:
    conn.executemany(
        "INSERT INTO generators (id, tag, name, customer, site, controller_type, controller_model, transport, "
        "host, listen_port, modbus_unit, rapid_device_num, enabled, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1,0,0)",
        [(g["id"], g["tag"], g["name"], "", "S", "COMAP", "InteliGen 200", "reverse_tcp", "",
          g["listen_port"], 1, g["rapid_device_num"]) for g in generators],
    )
Path(os.environ["RC_RAPID_BINDINGS"]).write_text(json.dumps([
    {"generator_id": g["id"], "tag": g["tag"], "controller_type": "COMAP", "controller_model": "InteliGen 200",
     "transport": "reverse_tcp", "listen_port": g["listen_port"], "modbus_unit": 1,
     "rapid_device_num": g["rapid_device_num"], "rapid_line_num": 100 + i,
     "channels": {"rpm": {"cnl": 5000 + i * 10, "scale": 1}, "oil_pressure": {"cnl": 5001 + i * 10, "scale": 1}}}
    for i, g in enumerate(generators)
]), encoding="utf-8")
status = {"updatedAt": 9999999999, "ports": [
    {"remotePort": g["listen_port"], "connected": True, "lastRxAt": 1, "lastTxAt": 1, "timeouts": 0, "errors": 0}
    for g in generators]}
rapid._load_bridge_status = lambda: status
rapid.read_channels = lambda nums: (
    {n: {"val": 1500 if n % 10 == 0 else 4, "stat": 1, "defined": True, "at": time.time()} for n in nums}, "")
ibcom_web.supports = lambda g: g.get("tag") in IBCOM

writes: list[str] = []
_save_batch = db.save_telemetry_snapshots


def counting_save(items):
    items = list(items)
    writes.extend(str(item[0]) for item in items)
    return _save_batch(items)


db.save_telemetry_snapshots = counting_save


def flush():
    deadline = time.monotonic() + 10
    while rapid.snapshot_writer_stats()["pending"] and time.monotonic() < deadline:
        time.sleep(0.05)
    time.sleep(0.3)


def by_tag(rows):
    return {r["tag"]: r for r in rows}


def worker_view():
    """Worker: processo novo (memória vazia), produtor, drop-in RC_IBCOM_WEB_MODE=snapshot."""
    saved = {k: os.environ.get(k) for k in ("RC_TELEMETRY_SNAPSHOT_PRODUCER", "RC_IBCOM_WEB_MODE")}
    saved_collector = ibcom_web.telemetry
    os.environ["RC_TELEMETRY_SNAPSHOT_PRODUCER"] = "1"
    os.environ["RC_IBCOM_WEB_MODE"] = "snapshot"
    ibcom_web.telemetry = lambda g: (None, "") if not ibcom_web.supports(g) else worker_collector(g)
    with rapid._snapshot_cv:
        latest = dict(rapid._snapshot_latest)
        rapid._snapshot_latest.clear()
    rapid._snapshot_db.update(at=None, items={}, ok=False)
    try:
        return by_tag(rapid.overlay_generators(generators))
    finally:
        with rapid._snapshot_cv:
            rapid._snapshot_latest.clear()
            rapid._snapshot_latest.update(latest)
        ibcom_web.telemetry = saved_collector
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def worker_collector(g):
    raise AssertionError("o worker não coleta IB-COM (o coletor vive na API)")


# API: coletor IB-COM aqui, não é o produtor.
os.environ["RC_TELEMETRY_SNAPSHOT_PRODUCER"] = "0"
collector_calls = {"n": 0}


def api_collector(g):
    collector_calls["n"] += 1
    if not ibcom_web.supports(g):
        return None, ""
    return {"values": {"rpm": 1500, "oil_pressure": 4.2}, "at": time.time()}, ""


ibcom_web.telemetry = api_collector
read_calls = {"n": 0}
_reader = rapid.read_channels


def counting_reader(nums):
    read_calls["n"] += 1
    return _reader(nums)


rapid.read_channels = counting_reader
overlay_calls = {"n": 0}
_overlay = rapid.overlay_generators


def counting_overlay(gens):
    overlay_calls["n"] += 1
    return _overlay(gens)


rapid.overlay_generators = counting_overlay

# 0. Sem nenhuma requisição: só a bomba da API.
rapid.start_ibcom_snapshot_pump(db.list_generators)
rapid.start_ibcom_snapshot_pump(db.list_generators)  # idempotente
stamps: set[int] = set()
deadline = time.monotonic() + 15
while time.monotonic() < deadline:
    stored = db.list_telemetry_snapshots()
    if all(ids[t] in stored for t in IBCOM):
        stamps.add(stored[ids["G-127"]]["metric_at"]["rpm"])
        if len(stamps) >= 2:
            break
    time.sleep(0.2)
stored = db.list_telemetry_snapshots()
assert all(ids[t] in stored for t in IBCOM), ("bomba não gravou o IB-COM sem requisição", sorted(stored))
assert len(stamps) >= 2, ("IB-COM não regravado continuamente (intervalo geral de 30 s?)", stamps)
assert ids["G-RAPID"] not in stored, "bomba grava só IB-COM"
assert overlay_calls["n"] == 0 and read_calls["n"] == 0, (overlay_calls, read_calls)
stats = rapid.ibcom_snapshot_pump_stats()
assert stats["running"] and stats["ticks"] >= 2 and stats["errors"] == 0, stats
rows = worker_view()
for tag in IBCOM:
    row = rows[tag]
    assert row["telemetrySource"] == "ibcom_web" and row["status"] == "online", (tag, row["status"], row["lastError"])
    assert row["telemetryStale"] is False and row["rpm"] == 1500, (tag, row["telemetryStale"])
assert rapid.stop_ibcom_snapshot_pump() is True
assert not rapid.ibcom_snapshot_pump_stats()["running"]
os.environ["RC_IBCOM_WEB_MODE"] = "snapshot"
assert rapid.ibcom_snapshot_pump_tick(db.list_generators) == 0  # processo leitor: não faz nada
os.environ.pop("RC_IBCOM_WEB_MODE")
print(f"Sem requisição: bomba da API grava G-127/G-204 ({len(stamps)} carimbos em sequência, sem reader "
      ".NET, sem GET) e o worker os vê online e não stale: OK")

# 0b. Encerramento REAL (Q01 rev 52): a thread da bomba presa numa passada durante o stop.
import contextlib  # noqa: E402
import io  # noqa: E402
import threading  # noqa: E402

rapid.overlay_generators = _overlay
rapid.read_channels = _reader


def blocked_pump(where):
    """Inicia a bomba com a passada presa em ``where`` ('coleta' ou 'banco') até ``release``."""
    entered, release = threading.Event(), threading.Event()

    def hold():
        entered.set()
        assert release.wait(30), "teste não liberou a bomba"

    def provider():
        if where == "banco":
            hold()  # presa lendo o inventário no banco
        return db.list_generators()

    def collector(g):
        if where == "coleta" and ibcom_web.supports(g):
            hold()  # presa na coleta IB-COM
        return api_collector(g)

    ibcom_web.telemetry = collector
    assert rapid.start_ibcom_snapshot_pump(provider) is True
    assert entered.wait(10), f"bomba não entrou na passada ({where})"
    return release


for where in ("coleta", "banco"):
    # (a) não termina no prazo: stop devolve False, alerta registrado, stats = estado real.
    release = blocked_pump(where)
    out = io.StringIO()
    t0 = time.monotonic()
    with contextlib.redirect_stdout(out):
        stopped = rapid.stop_ibcom_snapshot_pump(timeout=0.5)
    waited = time.monotonic() - t0
    stats = rapid.ibcom_snapshot_pump_stats()
    assert stopped is False and waited >= 0.45, (where, stopped, waited)
    assert stats["running"] is True and stats["stopping"] is True, (where, stats)  # não mascara
    assert "ALERTA: bomba IB-COM não terminou" in out.getvalue(), out.getvalue()
    # Nova bomba não é iniciada por cima da que ainda encerra.
    os.environ["RC_IBCOM_SNAPSHOT_PUMP_STOP_SECONDS"] = "0.2"
    rapid.IBCOM_PUMP_STOP_SECONDS = 0.2
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert rapid.start_ibcom_snapshot_pump(db.list_generators) is False
    assert "nova bomba não iniciada" in out.getvalue(), out.getvalue()
    assert sum(t.name == "rc-ibcom-snapshot-pump" for t in threading.enumerate()) == 1
    # Liberada a passada, a thread sai; stop seguinte confirma e stats mostra parada.
    release.set()
    assert rapid.stop_ibcom_snapshot_pump(timeout=10) is True
    stats = rapid.ibcom_snapshot_pump_stats()
    assert stats["running"] is False and stats["stopping"] is False, (where, stats)
    assert not any(t.name == "rc-ibcom-snapshot-pump" for t in threading.enumerate())

    # (b) termina dentro do prazo: stop ESPERA a passada em curso e só então devolve True.
    release = blocked_pump(where)
    threading.Timer(0.4, release.set).start()
    t0 = time.monotonic()
    assert rapid.stop_ibcom_snapshot_pump(timeout=10) is True
    waited = time.monotonic() - t0
    assert waited >= 0.35, (where, waited)
    assert not rapid.ibcom_snapshot_pump_stats()["running"]
    assert not any(t.name == "rc-ibcom-snapshot-pump" for t in threading.enumerate())
rapid.IBCOM_PUMP_STOP_SECONDS = 5.0
ibcom_web.telemetry = api_collector
print("Encerramento real (passada presa na coleta e no banco): stop espera a thread; sem terminar "
      "no prazo devolve False, alerta e stats running/stopping reais; sem 2ª bomba: OK")

# 1. API via GET (mesmo caminho): banco limpo.
flush()
with db.connect() as conn:
    conn.execute("DELETE FROM generator_telemetry_snapshots")
with rapid._snapshot_cv:
    rapid._snapshot_latest.clear()
    rapid._snapshot_last_write.clear()
writes.clear()
rows = by_tag(rapid.overlay_generators(generators))
assert all(rows[t]["telemetrySource"] == "ibcom_web" and rows[t]["status"] == "online" for t in IBCOM), rows
flush()
stored = db.list_telemetry_snapshots()
assert set(IBCOM) <= {t for t, gid in ids.items() if gid in stored}, (
    "API não gravou o snapshot IB-COM: o worker em modo snapshot ficaria STALE", sorted(stored))
assert ids["G-RAPID"] not in stored, "Rapid na API deveria ser só memória (produtor = worker)"
assert sorted(writes) == sorted(ids[t] for t in IBCOM), writes
print("API: leitura IB-COM direta persistida; Rapid só em memória na API: OK")

# 2. Worker: processo novo (memória vazia), produtor, drop-in RC_IBCOM_WEB_MODE=snapshot.
with rapid._snapshot_cv:
    rapid._snapshot_latest.clear()
rapid._snapshot_db.update(at=None, items={}, ok=False)
os.environ["RC_TELEMETRY_SNAPSHOT_PRODUCER"] = "1"
os.environ["RC_IBCOM_WEB_MODE"] = "snapshot"


def worker_collector(g):
    raise AssertionError("o worker não coleta IB-COM (o coletor vive na API)")


ibcom_web.telemetry = lambda g: (None, "") if not ibcom_web.supports(g) else worker_collector(g)
writes.clear()
rows = by_tag(rapid.overlay_generators(generators))
for tag in IBCOM:
    row = rows[tag]
    assert row["telemetrySource"] == "ibcom_web" and row["status"] == "online", (tag, row["status"], row["lastError"])
    assert row["telemetryStale"] is False and row["rpm"] == 1500, (tag, row["telemetryStale"])
assert rows["G-RAPID"]["status"] == "online"
print("Worker (modo snapshot): G-127/G-204 online e não stale a partir do snapshot da API: OK")

# 3. Eco do worker não regrava o IB-COM; o Rapid é persistido pelo worker.
flush()
assert writes == [ids["G-RAPID"]], writes
print("Worker: eco IB-COM só em memória (não sobrescreve a API); Rapid persistido: OK")

# 4. API parou de gravar: o snapshot IB-COM envelhece e o worker o expira.
old = int(time.time()) - 120
with db.connect() as conn:
    for tag in IBCOM:
        conn.execute(
            "UPDATE generator_telemetry_snapshots SET updated_at=?, metric_at_json=? WHERE generator_id=?",
            (old, json.dumps({"rpm": old, "oil_pressure": old}), ids[tag]),
        )
with rapid._snapshot_cv:
    rapid._snapshot_latest.clear()
rapid._reload_snapshot_preload(force=True)
rows = by_tag(rapid.overlay_generators(generators))
for tag in IBCOM:
    assert not (rows[tag]["telemetrySource"] == "ibcom_web" and rows[tag]["status"] == "online"
                and rows[tag]["telemetryStale"] is False), (tag, rows[tag]["status"])
print("Sem gravação nova da API: worker expira o IB-COM (nada velho como atual): OK")

# FAB-0106 (Q01 rev 53): prazos da bomba finitos e limitados (processos separados).
import subprocess as _subprocess  # noqa: E402
import sys as _sys  # noqa: E402

_limits = _subprocess.run(
    [_sys.executable, str(Path(__file__).resolve().parent / "ibcom_pump_env_limits.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_subprocess.PIPE,
    stderr=_subprocess.STDOUT, text=True, timeout=600, check=False,
)
assert _limits.returncode == 0, _limits.stdout
print("Prazos da bomba IB-COM finitos e limitados (FAB-0106 rev 53): OK")

print("RC Geradores produtor de snapshot inclui IB-COM (FAB-0099): OK")
