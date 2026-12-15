"""FAB-0097 R2: carimbo por métrica no snapshot de telemetria + leitura/gravação em lote.

Prova:
1. um last-known carregado mantém o PRÓPRIO carimbo (antes herdava o updated_at novo);
2. carimbo por métrica nunca é posterior ao updated_at;
3. banco v5 (sem a coluna): leitura e gravação continuam; a migração v6 adiciona a coluna,
   é idempotente e TRANSACIONAL (falha ao registrar a versão desfaz o ALTER); linhas
   antigas leem metric_at = 0 (proveniência desconhecida), nunca updated_at, e continuam
   desconhecidas ao serem regravadas (Q01 rev 48: o código antigo renovava updated_at ao
   regravar valor velho, então updated_at não prova a idade);
4. list_telemetry_snapshots lê todos numa consulta; save_telemetry_snapshots grava em uma
   transação e faz rollback de tudo se um item falhar.
"""
import json
import os
import sqlite3
import tempfile
import time
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-snapshot-metric-at-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "snap.db")

from app import db, migrations  # noqa: E402

db.init_db()
now = int(time.time())


def make_generator(index: int) -> str:
    return db.create_generator(
        {
            "id": f"g{index}",
            "tag": f"SNAP{index:04d}",
            "site": "Teste",
            "controller_type": "COMAP",
            "controller_model": "InteliGen 200",
            "transport": "modbus_tcp_direct",
            "host": f"10.0.{index // 250}.{index % 250 + 1}",
            "listen_port": 502,
            "modbus_unit": 1,
        }
    )["id"]


gid = make_generator(0)

# 1/2. carimbo próprio do last-known e limite pelo updated_at
old = now - 7 * 86400
db.save_telemetry_snapshot(gid, {"fuel_level": 42, "rpm": 0}, ["fuel_level", "rpm"], updated_at=old)
snap = db.get_telemetry_snapshot(gid)
assert snap["metric_at"] == {"fuel_level": old, "rpm": old}, snap
db.save_telemetry_snapshot(
    gid,
    {"fuel_level": 42, "rpm": 1500},
    ["rpm"],
    updated_at=now,
    metric_at={"fuel_level": old, "rpm": now + 3600},  # futuro: limitado a updated_at
)
snap = db.get_telemetry_snapshot(gid)
assert snap["updated_at"] == now
assert snap["metric_at"]["fuel_level"] == old, snap  # last-known NÃO rejuvenesce
assert snap["metric_at"]["rpm"] == now, snap
assert snap["defined"] == ["rpm"], snap
print("Last-known mantém o próprio carimbo; carimbo limitado a updated_at: OK")

# merge_existing preserva o carimbo das métricas que não vieram nesta gravação
db.save_telemetry_snapshot(gid, {"rpm": 1490}, ["rpm"], updated_at=now + 5, merge_existing=True)
snap = db.get_telemetry_snapshot(gid)
assert snap["values"] == {"fuel_level": 42, "rpm": 1490}, snap
assert snap["metric_at"] == {"fuel_level": old, "rpm": now + 5}, snap
print("merge_existing preserva carimbo das métricas herdadas: OK")

# 3. banco v5 sem a coluna
legacy_file = Path(tmp.name) / "legacy.db"
conn = sqlite3.connect(legacy_file)
conn.executescript(
    """
    CREATE TABLE generators (id TEXT PRIMARY KEY);
    CREATE TABLE generator_telemetry_snapshots (
        generator_id TEXT PRIMARY KEY,
        values_json TEXT NOT NULL DEFAULT '{}',
        defined_json TEXT NOT NULL DEFAULT '[]',
        updated_at INTEGER NOT NULL,
        FOREIGN KEY(generator_id) REFERENCES generators(id) ON DELETE CASCADE
    );
    INSERT INTO generators(id) VALUES ('lg1'), ('lg2');
    """
)
conn.execute(
    "INSERT INTO generator_telemetry_snapshots VALUES ('lg1', ?, '[\"fuel_level\"]', ?)",
    (json.dumps({"fuel_level": 10}), old),
)
conn.commit()
conn.close()
db.DB_FILE = legacy_file
assert db.get_telemetry_snapshot("lg1") == {
    "values": {"fuel_level": 10}, "defined": ["fuel_level"], "updated_at": old,
    "metric_at": {"fuel_level": db.UNKNOWN_METRIC_AT},
}
db.save_telemetry_snapshot("lg2", {"rpm": 1}, None, updated_at=now, metric_at={"rpm": now - 1})
# Sem coluna o carimbo não é guardado: na leitura, proveniência desconhecida.
assert db.get_telemetry_snapshot("lg2")["metric_at"] == {"rpm": db.UNKNOWN_METRIC_AT}
assert set(db.list_telemetry_snapshots()) == {"lg1", "lg2"}

# v6 transacional: falha ao registrar a versão 6 desfaz o ALTER (nada parcialmente aplicado).
conn = sqlite3.connect(legacy_file)
conn.executescript(
    """
    CREATE TABLE users(id TEXT PRIMARY KEY, role TEXT CHECK(role IN ('visualizacao')));
    CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, applied_at INTEGER NOT NULL,
                                   description TEXT NOT NULL);
    INSERT INTO schema_migrations VALUES (1,0,'v1'),(2,0,'v2'),(3,0,'v3'),(4,0,'v4'),(5,0,'v5');
    CREATE TRIGGER falha_v6 BEFORE INSERT ON schema_migrations WHEN NEW.version = 6
    BEGIN SELECT RAISE(ABORT, 'falha simulada ao registrar v6'); END;
    """
)
conn.commit()
conn.close()
try:
    migrations.run_migrations()
except sqlite3.IntegrityError as exc:
    assert "falha simulada" in str(exc), exc
else:
    raise AssertionError("run_migrations deveria falhar")
with db.connect() as conn:
    cols = [row[1] for row in conn.execute("PRAGMA table_info(generator_telemetry_snapshots)")]
    applied = [row[0] for row in conn.execute("SELECT version FROM schema_migrations ORDER BY version")]
    conn.execute("DROP TRIGGER falha_v6")
assert "metric_at_json" not in cols and applied == [1, 2, 3, 4, 5], (cols, applied)
assert migrations.run_migrations() == 7  # nova tentativa aplica tudo
with db.connect() as conn:
    cols = [row[1] for row in conn.execute("PRAGMA table_info(generator_telemetry_snapshots)")]
    applied = [row[0] for row in conn.execute("SELECT version FROM schema_migrations ORDER BY version")]
assert cols.count("metric_at_json") == 1 and applied == [1, 2, 3, 4, 5, 6, 7], (cols, applied)
print("Migração v6 transacional: falha ao registrar desfaz o ALTER; nova tentativa aplica: OK")

with db.connect() as conn:
    migrations._telemetry_snapshot_metric_at_v6(conn)
    migrations._telemetry_snapshot_metric_at_v6(conn)  # idempotente
    cols = [row[1] for row in conn.execute("PRAGMA table_info(generator_telemetry_snapshots)")]
assert cols.count("metric_at_json") == 1, cols
assert db.get_telemetry_snapshot("lg1")["metric_at"] == {"fuel_level": db.UNKNOWN_METRIC_AT}
db.save_telemetry_snapshot("lg2", {"rpm": 2, "fuel_level": 5}, ["rpm"], updated_at=now, metric_at={"fuel_level": old})
assert db.get_telemetry_snapshot("lg2")["metric_at"] == {"rpm": now, "fuel_level": old}

# Q01 rev 48: linha v5 com valor velho e updated_at renovado (agora-10 s) NÃO vira recente.
conn = sqlite3.connect(legacy_file)
conn.execute(
    "UPDATE generator_telemetry_snapshots SET values_json=?, defined_json='[\"rpm\"]', "
    "updated_at=?, metric_at_json='{}' WHERE generator_id='lg1'",
    (json.dumps({"rpm": 1500, "fuel_level": 10}), now - 10),
)
conn.commit()
conn.close()
legacy = db.get_telemetry_snapshot("lg1")
assert legacy["updated_at"] == now - 10
assert legacy["metric_at"] == {"rpm": 0, "fuel_level": 0}, legacy  # desconhecido, não now-10
assert db.list_telemetry_snapshots()["lg1"]["metric_at"] == {"rpm": 0, "fuel_level": 0}
# Regravar (merge) com só uma leitura nova: o legado herdado continua desconhecido.
db.save_telemetry_snapshot("lg1", {"oil_pressure": 4}, ["oil_pressure"], updated_at=now, merge_existing=True)
assert db.get_telemetry_snapshot("lg1")["metric_at"] == {"oil_pressure": now, "rpm": 0, "fuel_level": 0}
# Carimbo desconhecido passado explicitamente também não rejuvenesce.
db.save_telemetry_snapshot("lg1", {"rpm": 1500, "oil_pressure": 4}, ["oil_pressure"], updated_at=now + 1,
                           metric_at={"rpm": 0, "oil_pressure": now + 1})
assert db.get_telemetry_snapshot("lg1")["metric_at"] == {"rpm": 0, "oil_pressure": now + 1}
print("Snapshot v5 sem metric_at: proveniência desconhecida (stale), não rejuvenesce ao regravar: OK")
db.DB_FILE = Path(os.environ["RC_DB_FILE"])
assert migrations.LATEST_SCHEMA_VERSION >= 6 and 6 in migrations._MIGRATIONS
print("Banco v5 sem coluna lê/grava; migração v6 idempotente: OK")

# 4. lote: 1000 geradores numa transação, leitura em uma consulta
ids = [make_generator(i) for i in range(1, 1001)]
items = [(g, {"rpm": 1500, "fuel_level": 50}, ["rpm", "fuel_level"], {"updated_at": now}) for g in ids]
t0 = time.perf_counter()
assert db.save_telemetry_snapshots(items) == 1000
write_ms = (time.perf_counter() - t0) * 1000
t0 = time.perf_counter()
every = db.list_telemetry_snapshots()
read_ms = (time.perf_counter() - t0) * 1000
assert len(every) == 1001 and every["g500"]["metric_at"] == {"rpm": now, "fuel_level": now}
print(f"Lote: 1000 snapshots gravados em {write_ms:.0f} ms (1 transação), {len(every)} lidos em {read_ms:.0f} ms")
assert read_ms < 500, read_ms

bad = [("g1", {"rpm": 1}, None, {"updated_at": now + 60}), ("nao-existe", {"rpm": 1}, None, {"updated_at": now + 60})]
try:
    db.save_telemetry_snapshots(bad)
except sqlite3.IntegrityError:
    pass
else:
    raise AssertionError("FK violada não falhou")
assert db.get_telemetry_snapshot("g1")["updated_at"] == now  # rollback do lote inteiro
print("Lote com item inválido: rollback de todos: OK")

# list_telemetry_snapshots propaga falha de leitura (erro != "sem snapshot")
db.DB_FILE = Path(tmp.name) / "sem-tabela.db"
try:
    db.list_telemetry_snapshots()
except sqlite3.OperationalError:
    pass
else:
    raise AssertionError("falha de leitura virou lista vazia")
assert db.get_telemetry_snapshot("g1") is None  # consulta unitária mantém o contrato antigo
db.DB_FILE = Path(os.environ["RC_DB_FILE"])
print("Pré-carga propaga falha de leitura (não vira 'sem snapshot'): OK")

print("RC Geradores snapshot com carimbo por métrica (FAB-0097 R2): OK")
