"""FAB-0097 R2: overlay em escala, produtor único de snapshot e last-known sem carimbo novo.

Prova:
1. 1000 geradores (40 canais cada, bindings reais em arquivo, snapshots no SQLite, status da
   bridge): overlay <= 300 ms (reader simulado: o custo do .NET fica fora; ver FAB-0096 A3),
   sem 1 SELECT por gerador (pré-carga) e sem reparse do arquivo de bindings sem mudança;
2. bindings: troca do arquivo (os.replace) é vista; arquivo inválido continua levantando erro;
3. produtor único: processo que não é o worker só atualiza memória; o worker persiste;
4. last-known herdado mantém o PRÓPRIO carimbo (FAB-0096 M1): não vira "defined", o card
   mostra a idade real e o modo IB-COM snapshot não o apresenta como leitura atual.
"""
import json
import os
import statistics
import tempfile
import time
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-overlay-scale-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "scale.db")
os.environ["RC_RAPID_BINDINGS"] = str(Path(tmp.name) / "rapid-bindings.json")
os.environ["RC_IBCOM_WEB_STATUS_FILE"] = str(Path(tmp.name) / "ibcom-web-status.json")  # RCG08-T01
os.environ.pop("RC_ENVIRONMENT", None)
os.environ.pop("RC_TELEMETRY_SNAPSHOT_PRODUCER", None)
# Meta de produto: <= 300 ms (medida e registrada no relatório; aqui só impressa). O assert
# usa um orçamento com margem para o runner do CI (máquina compartilhada, carga variável)
# não virar teste instável: padrão 1500 ms = 5x a meta; RC_TEST_OVERLAY_BUDGET_MS ajusta
# (ex.: 300 para validar a meta numa máquina dedicada). Pega regressão de ordem de grandeza
# (o custo anterior era 5,5 s), não oscilação de ruído.
TARGET_MS = 300.0
BUDGET_MS = float(os.environ.get("RC_TEST_OVERLAY_BUDGET_MS", "1500"))

from app import binding_store, db, rapid  # noqa: E402

db.init_db()
N, CH = 1000, 40
# RCG08-T01: o status do IB-COM web fica no diretório do teste, nunca em /var/lib (D:/var no Windows).
assert Path(rapid.ibcom_web._STATUS_FILE).resolve().is_relative_to(Path(tmp.name).resolve()), (
    rapid.ibcom_web._STATUS_FILE
)
BINDINGS_FILE = Path(os.environ["RC_RAPID_BINDINGS"])


def generator(i):
    return {
        "id": f"g{i}", "tag": f"GEN{i:04d}", "name": f"g{i}", "customer": "", "site": "S",
        "controller_type": "COMAP", "controller_model": "InteliGen 200", "transport": "reverse_tcp",
        "host": "", "listen_port": 15001 + i, "modbus_unit": 1, "rapid_device_num": 200 + i,
        "nominal_power_kw": 500.0, "fuel_capacity_l": 550.0, "power_topology": "auto", "enabled": True,
    }


def binding(i):
    channels = {"rpm": {"cnl": 2000 + i * CH, "scale": 1}, "fuel_level": {"cnl": 2000 + i * CH + 1, "scale": 1}}
    for k in range(2, CH):
        channels[f"m{k}"] = {"cnl": 2000 + i * CH + k, "scale": 1}
    gen = generator(i)
    return {**{k: gen[k] for k in ("tag", "controller_type", "controller_model", "transport",
                                    "listen_port", "modbus_unit", "rapid_device_num")},
            "generator_id": gen["id"], "rapid_line_num": 100 + i, "channels": channels}


def write_bindings(items):
    tmp_file = BINDINGS_FILE.with_suffix(".tmp")
    tmp_file.write_text(json.dumps(items), encoding="utf-8")
    os.replace(tmp_file, BINDINGS_FILE)


generators = [generator(i) for i in range(N)]
write_bindings([binding(i) for i in range(N)])
with db.connect() as conn:
    conn.executemany(
        "INSERT INTO generators (id, tag, name, customer, site, controller_type, controller_model, transport, "
        "host, listen_port, modbus_unit, rapid_device_num, enabled, created_at, updated_at) "
        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,1,0,0)",
        [(g["id"], g["tag"], g["name"], "", "S", "COMAP", "InteliGen 200", "reverse_tcp", "",
          g["listen_port"], 1, g["rapid_device_num"]) for g in generators],
    )
old = int(time.time()) - 7 * 86400
db.save_telemetry_snapshots(
    [(g["id"], {"fuel_level": 40}, ["fuel_level"], {"updated_at": old}) for g in generators[: N // 2]]
)
status = {"updatedAt": 9999999999, "ports": [
    {"remotePort": g["listen_port"], "connected": True, "lastRxAt": 1, "lastTxAt": 1, "timeouts": 0, "errors": 0}
    for g in generators]}
rapid._load_bridge_status = lambda: status
CURRENT = {"skip": set()}


def fake_reader(nums):
    at = time.time()
    return {n: {"val": 1500, "stat": 1, "defined": True, "at": at} for n in nums if n not in CURRENT["skip"]}, ""


rapid.read_channels = fake_reader
single_reads = {"n": 0}
original_single = db.get_telemetry_snapshot


def counting_single(gid):
    single_reads["n"] += 1
    return original_single(gid)


db.get_telemetry_snapshot = counting_single
assert rapid.snapshot_producer() is False, "processo de teste não é o worker"

# 1. custo
rapid.overlay_generators(generators)  # aquece caches (packs, catálogo, assets, bindings)
loads_before = rapid.bindings_cache_stats["loads"]
runs = []
for _ in range(5):
    t0 = time.perf_counter()
    rows = rapid.overlay_generators(generators)
    runs.append((time.perf_counter() - t0) * 1000)
median_ms = statistics.median(runs)
print(f"Overlay 1000 geradores x {CH} canais: mediana {median_ms:.0f} ms (passadas: "
      + ", ".join(f"{r:.0f}" for r in runs) + f"); meta {TARGET_MS:.0f} ms "
      + ("atingida" if median_ms <= TARGET_MS else "NÃO atingida nesta máquina")
      + f"; orçamento do teste {BUDGET_MS:.0f} ms")
assert len(rows) == N and all(r["status"] == "online" for r in rows), {r["status"] for r in rows}
assert median_ms <= BUDGET_MS, f"overlay {median_ms:.0f} ms > {BUDGET_MS:.0f} ms"
assert single_reads["n"] == 0, f"{single_reads['n']} SELECTs unitários de snapshot (pré-carga falhou?)"
assert rapid.bindings_cache_stats["loads"] == loads_before, "bindings relidos sem mudança no arquivo"
print(f"Overlay 1000 geradores <= {BUDGET_MS:.0f} ms, 0 SELECT por gerador, bindings sem reparse: OK")

# 2. bindings: mudança e corrupção
write_bindings([binding(i) for i in range(N - 1)])
rows = {r["id"]: r for r in rapid.overlay_generators(generators)}
assert rows[f"g{N - 1}"]["lastError"] == "Controladora com perfil de produção, sem vínculo no motor de telemetria", rows[f"g{N - 1}"]["lastError"]
BINDINGS_FILE.write_text("{corrompido", encoding="utf-8")
for _ in range(2):
    try:
        rapid.load_bindings()
    except binding_store.BindingStoreError:
        pass
    else:
        raise AssertionError("binding corrompido virou cache")
write_bindings([binding(i) for i in range(N)])
assert len(rapid.load_bindings()) == N
print("Bindings: troca do arquivo vista na hora; arquivo inválido sempre levanta erro: OK")

# 3. produtor único
with rapid._snapshot_cv:
    before = dict(rapid._snapshot_stats)
    pending = len(rapid._snapshot_pending)
assert pending == 0 and before["memoryOnly"] >= N, before  # API: só memória
assert rapid.latest_telemetry_snapshot("g1")["values"]["rpm"] == 1500  # last-known em memória
rapid._main_module_name = lambda: "app.worker"
assert rapid.snapshot_producer() is True
os.environ["RC_TELEMETRY_SNAPSHOT_MIN_SECONDS"] = "1"
rapid.SNAPSHOT_MIN_SECONDS = 1.0
rapid.overlay_generators(generators[:3])
deadline = time.monotonic() + 10
while rapid.snapshot_writer_stats()["pending"] and time.monotonic() < deadline:
    time.sleep(0.05)
time.sleep(0.2)
persisted = db.list_telemetry_snapshots()
assert persisted["g0"]["values"]["rpm"] == 1500 and rapid.snapshot_writer_stats()["batches"] >= 1
os.environ["RC_TELEMETRY_SNAPSHOT_PRODUCER"] = "0"
assert rapid.snapshot_producer() is False  # variável explícita vence o papel automático
os.environ.pop("RC_TELEMETRY_SNAPSHOT_PRODUCER")
print("Produtor único: API só memória; worker persiste em lote; variável força o papel: OK")

# 4. last-known com o próprio carimbo
gen = generators[0]
fuel_cnl = binding(0)["channels"]["fuel_level"]["cnl"]
CURRENT["skip"] = {fuel_cnl}  # leitura atual sem combustível
rapid._snapshot_latest.pop(gen["id"], None)
with db.connect() as conn:
    conn.execute("DELETE FROM generator_telemetry_snapshots WHERE generator_id=?", (gen["id"],))
db.save_telemetry_snapshot(gen["id"], {"fuel_level": 40}, ["fuel_level"], updated_at=old)
rapid._reload_snapshot_preload(force=True)
row = rapid.overlay_generators([gen])[0]
assert row["status"] == "online" and row["fuelLevel"] == 40
assert row["metricStates"]["fuel_level"]["lastKnown"] is True
assert row["metricStates"]["fuel_level"]["at"] == old, row["metricStates"]["fuel_level"]
mem = rapid.latest_telemetry_snapshot(gen["id"])
assert mem["metric_at"]["fuel_level"] == old and mem["metric_at"]["rpm"] > old, mem["metric_at"]
assert "fuel_level" not in mem["defined"], mem["defined"]
deadline = time.monotonic() + 10
while rapid.snapshot_writer_stats()["pending"] and time.monotonic() < deadline:
    time.sleep(0.05)
time.sleep(0.2)
stored = db.get_telemetry_snapshot(gen["id"])
assert stored["metric_at"]["fuel_level"] == old, stored  # persistido sem rejuvenescer
# Perda de leitura: o card mostra a idade REAL do last-known, não a da última amostra.
rapid.read_channels = lambda nums: ({}, "Falha ao consultar motor de telemetria: sintético")
row = rapid.overlay_generators([gen])[0]
assert row["telemetryStale"] is True and row["fuelLevel"] == 40
assert row["lastTelemetryAt"] == old and row["dataAgeSeconds"] >= 7 * 86400 - 5, row["lastTelemetryAt"]
print("Last-known herdado mantém o próprio carimbo (memória, banco e card): OK")

# IB-COM em modo snapshot: métrica herdada antiga não vira leitura atual.
os.environ["RC_IBCOM_WEB_MODE"] = "snapshot"
rapid.ibcom_web.supports = lambda g: True
now = int(time.time())
rapid._snapshot_latest[gen["id"]] = {
    "values": {"rpm": 1500, "fuel_level": 40}, "defined": ["rpm"], "updated_at": now,
    "metric_at": {"rpm": now, "fuel_level": old},
}
row = rapid.overlay_generators([gen])[0]
assert row["telemetrySource"] == "ibcom_web" and row["rpm"] == 1500
assert "fuel_level" not in row["definedMetrics"] and row["fuelLevel"] == 40, row["metrics"]
assert row["metricStates"]["fuel_level"]["lastKnown"] is True
assert row["metricStates"]["fuel_level"]["at"] == old
rapid._snapshot_latest[gen["id"]]["metric_at"]["rpm"] = old
row = rapid.overlay_generators([gen])[0]
assert row["telemetrySource"] != "ibcom_web" or row["status"] != "online", row
print("IB-COM snapshot: só métricas com amostra própria recente: OK")

# Q01 rev 48: snapshot v5 sem metric_at (rpm antigo, updated_at renovado = agora-10 s), sem
# leitura atual. Antes: online, telemetryStale=false. Agora: proveniência desconhecida.
rapid._snapshot_latest.pop(gen["id"], None)
with db.connect() as conn:
    conn.execute(
        "INSERT OR REPLACE INTO generator_telemetry_snapshots"
        "(generator_id,values_json,defined_json,updated_at,metric_at_json) VALUES (?,?,?,?,'{}')",
        (gen["id"], json.dumps({"rpm": 1500, "fuel_level": 40}), json.dumps(["rpm", "fuel_level"]),
         int(time.time()) - 10),
    )
rapid._reload_snapshot_preload(force=True)
legacy = rapid.latest_telemetry_snapshot(gen["id"])
assert legacy["metric_at"] == {"rpm": 0, "fuel_level": 0}, legacy
row = rapid.overlay_generators([gen])[0]
assert not (row["status"] == "online" and row["telemetryStale"] is False), row
assert row["telemetrySource"] != "ibcom_web" and row["rpm"] is None, (row["telemetrySource"], row["rpm"])
assert row["telemetryStale"] is True and row["lastTelemetryAt"] is None and row["dataAgeSeconds"] is None, row
os.environ.pop("RC_IBCOM_WEB_MODE")
# Caminho Rapid: sem leitura atual, last-known legado é stale e sem idade inventada.
row = rapid.overlay_generators([gen])[0]
assert row["telemetryStale"] is True and row["fuelLevel"] == 40, row
assert row["lastTelemetryAt"] is None and row["metricStates"]["fuel_level"]["at"] is None, row["metricStates"]
# Com leitura atual: só as métricas lidas ganham carimbo; o combustível legado segue desconhecido.
rapid.read_channels = fake_reader  # leitura atual (sem combustível: CURRENT["skip"])
row = rapid.overlay_generators([gen])[0]
assert row["status"] == "online" and row["fuelLevel"] == 40
assert row["metricStates"]["fuel_level"]["lastKnown"] is True and row["metricStates"]["fuel_level"]["at"] is None
assert row["metricStates"]["rpm"]["at"] is not None
assert rapid.latest_telemetry_snapshot(gen["id"])["metric_at"]["fuel_level"] == 0  # não rejuvenesce
print("Snapshot v5 sem metric_at: stale/idade desconhecida até amostra real (IB-COM e Rapid): OK")

print("RC Geradores overlay em escala + snapshot (FAB-0097 R2): OK")
