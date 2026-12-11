"""FAB-0097 R2: topologia elétrica e catálogo fora do custo por gerador do overlay.

Prova:
1. o índice de assets dá o MESMO resultado do algoritmo anterior (1 consulta por gerador),
   num grafo com metadados explícitos, hasMainsSource, ATS/REDE a 1..5 saltos e JSON inválido;
2. mudança de cadastro feita por OUTRA conexão (outro processo) é vista na próxima checagem;
3. catalog_for_model monta o índice uma vez, devolve cópia e reconstrói se o catálogo muda;
4. custo: 1000 geradores resolvidos bem abaixo do orçamento do overlay.
"""
import json
import os
import random
import shutil
import sqlite3
import tempfile
import time
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-topology-cache-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "topology.db")
os.environ["RC_ASSET_TOPOLOGY_CHECK_SECONDS"] = "0"  # checa assinatura a cada chamada

from app import controller_library, db, domain_store, power_topology  # noqa: E402
from app.power_topology import resolve_power_topology  # noqa: E402

db.init_db()
domain_store.init_domain_db()
DB_FILE = os.environ["RC_DB_FILE"]


def reference_asset_topology(generator_id):
    """Cópia fiel do algoritmo anterior (main 00ac50ae, power_topology.py:75-153)."""
    try:
        conn = sqlite3.connect(DB_FILE)
        conn.row_factory = sqlite3.Row
        try:
            asset = conn.execute(
                "SELECT id, metadata_json FROM assets WHERE legacy_generator_id=?", (generator_id,)
            ).fetchone()
            if not asset:
                return None
            try:
                metadata = json.loads(str(asset["metadata_json"] or "{}"))
            except (TypeError, ValueError, json.JSONDecodeError):
                metadata = {}
            explicit = metadata.get("powerTopology", metadata.get("power_topology"))
            if explicit is not None:
                try:
                    return power_topology.normalize_power_topology(explicit, allow_auto=False), "asset_metadata"
                except ValueError:
                    pass
            if isinstance(metadata.get("hasMainsSource"), bool):
                return (
                    power_topology.POWER_TOPOLOGY_MAINS if metadata["hasMainsSource"]
                    else power_topology.POWER_TOPOLOGY_GENSET_ONLY,
                    "asset_metadata",
                )
            kinds = {str(r["id"]): str(r["kind"] or "").strip().lower() for r in conn.execute("SELECT id, kind FROM assets")}
            links = conn.execute("SELECT from_asset_id, to_asset_id FROM asset_links").fetchall()
        finally:
            conn.close()
    except Exception:
        return None
    adjacency = {}
    for link in links:
        adjacency.setdefault(str(link[0]), set()).add(str(link[1]))
        adjacency.setdefault(str(link[1]), set()).add(str(link[0]))
    start = str(asset["id"])
    seen, frontier = {start}, {start}
    for _ in range(4):
        nxt = set()
        for node in frontier:
            for nb in adjacency.get(node, set()):
                if nb in seen:
                    continue
                seen.add(nb)
                if kinds.get(nb) in {"mains", "ats"}:
                    return power_topology.POWER_TOPOLOGY_MAINS, "asset_graph"
                nxt.add(nb)
        if not nxt:
            break
        frontier = nxt
    return None


def write(sql, params=()):
    # Conexão independente: simula o cadastro alterado por outro processo (API x worker).
    conn = sqlite3.connect(DB_FILE)
    try:
        conn.execute(sql, params)
        conn.commit()
    finally:
        conn.close()


now = int(time.time())
rng = random.Random(97)
N = 1000
rows, links = [], []
for i in range(N):
    gid = f"g{i}"
    variant = i % 7
    metadata = "{}"
    if variant == 0:
        metadata = json.dumps({"powerTopology": "genset_only"})
    elif variant == 1:
        metadata = json.dumps({"hasMainsSource": True})
    elif variant == 2:
        metadata = "{json inválido"
    elif variant == 3:
        metadata = json.dumps(["lista", "não", "objeto"])
    rows.append((f"a-{gid}", f"T{gid}", gid, "generator", gid, metadata))
    # cadeia de 1..5 saltos até um ATS (5 saltos fica fora do alcance de 4)
    hops = rng.randint(1, 5) if variant in (4, 5, 6) else 0
    prev = f"a-{gid}"
    for h in range(hops):
        node = f"n-{gid}-{h}"
        kind = "ats" if h == hops - 1 else "bus"
        rows.append((node, f"T{node}", node, kind, None, "{}"))
        links.append((f"l-{prev}-{node}", prev, node))
        prev = node

conn = sqlite3.connect(DB_FILE)
conn.executemany(
    "INSERT INTO assets(id, tag, name, kind, legacy_generator_id, metadata_json, created_at, updated_at) "
    "VALUES (?,?,?,?,?,?,?,?)",
    [(a, t, n, k, g, m, now, now) for a, t, n, k, g, m in rows],
)
conn.executemany(
    "INSERT INTO asset_links(id, from_asset_id, to_asset_id, relation, created_at) VALUES (?,?,?,'feeds',?)",
    [(i, f, t, now) for i, f, t in links],
)
conn.commit()
conn.close()

# 1. equivalência com o algoritmo anterior
generators = [{"id": f"g{i}", "controller_model": "InteliGen 200", "controller_type": "COMAP"} for i in range(N)]
generators.append({"id": "sem-asset", "controller_model": "InteliGen 200", "controller_type": "COMAP"})
mismatch = []
for gen in generators:
    expected = reference_asset_topology(gen["id"])
    got = power_topology._asset_graph_topology(gen)
    if expected != got:
        mismatch.append((gen["id"], expected, got))
assert not mismatch, mismatch[:5]
kinds_seen = {power_topology._asset_graph_topology(g) for g in generators}
assert ("mains_genset", "asset_graph") in kinds_seen and None in kinds_seen, kinds_seen
print(f"Índice de assets = algoritmo anterior em {len(generators)} geradores: OK")

# 2. mudança de cadastro feita por outra conexão
assert power_topology._asset_graph_topology({"id": "g0"}) == ("genset_only", "asset_metadata")
write("UPDATE assets SET metadata_json=?, updated_at=? WHERE id='a-g0'", (json.dumps({"powerTopology": "mains_genset"}), now + 1))
assert power_topology._asset_graph_topology({"id": "g0"}) == ("mains_genset", "asset_metadata")
write("DELETE FROM asset_links WHERE from_asset_id='a-g4'")
assert power_topology._asset_graph_topology({"id": "g4"}) is None
write("INSERT INTO assets(id, tag, name, kind, legacy_generator_id, metadata_json, created_at, updated_at) VALUES ('a-novo','TN','novo','generator','novo','{\"hasMainsSource\": false}',?,?)", (now, now))
assert power_topology._asset_graph_topology({"id": "novo"}) == ("genset_only", "asset_metadata")
write("DELETE FROM assets WHERE id='a-novo'")
assert power_topology._asset_graph_topology({"id": "novo"}) is None
print("Mudança de cadastro por outra conexão invalida o índice: OK")

# 2b. idade máxima: edição que preserva a assinatura é vista após RC_ASSET_TOPOLOGY_MAX_AGE_SECONDS
power_topology.ASSET_TOPOLOGY_MAX_AGE_SECONDS = 1.0
write("UPDATE assets SET metadata_json=? WHERE id='a-g7'", ('{"powerTopology":"mains_genset"}',))
power_topology.invalidate_power_topology_cache()
assert power_topology._asset_graph_topology({"id": "g7"}) == ("mains_genset", "asset_metadata")
# mesmo tamanho de JSON e mesmo updated_at: assinatura igual, só a idade máxima revela
write("UPDATE assets SET metadata_json=? WHERE id='a-g7'", ('{"powerTopology":"genset_only "}',))
assert power_topology._asset_graph_topology({"id": "g7"}) == ("mains_genset", "asset_metadata")
time.sleep(1.1)
after = power_topology._asset_graph_topology({"id": "g7"})
assert after == ("genset_only", "asset_metadata") == reference_asset_topology("g7"), after
power_topology.ASSET_TOPOLOGY_MAX_AGE_SECONDS = 30.0
print("Idade máxima reconstrói mesmo com assinatura igual: OK")

# 2c. falha de leitura não derruba: sem evidência e tenta de novo na próxima
original_connect = db.connect
db.connect = lambda: (_ for _ in ()).throw(sqlite3.OperationalError("disk I/O error"))
power_topology.invalidate_power_topology_cache()
assert power_topology._asset_graph_topology({"id": "g1"}) is None
db.connect = original_connect
assert power_topology._asset_graph_topology({"id": "g1"}) == ("mains_genset", "asset_metadata")
print("Falha de leitura de assets: sem evidência e recuperação na próxima: OK")

# 3. catálogo: índice único, cópia e invalidação por mudança do arquivo
controller_library.invalidate_catalog_index()
base_rebuilds = controller_library.catalog_index_stats["rebuilds"]
first = controller_library.catalog_for_model("InteliGen 200")
assert first and first["model"]
for _ in range(500):
    controller_library.catalog_for_model("InteliGen 200")
    controller_library.catalog_power_topology_hint("DSE335")
assert controller_library.catalog_index_stats["rebuilds"] == base_rebuilds + 1, controller_library.catalog_index_stats
first["model"] = "CONTAMINADO"
assert controller_library.catalog_for_model("InteliGen 200")["model"] != "CONTAMINADO"
assert controller_library.catalog_for_model("modelo inexistente") is None
assert controller_library.catalog_for_model("") is None

catalog_copy = Path(tmp.name) / "catalog-v1.json"
shutil.copy2(controller_library.CATALOG_FILE, catalog_copy)
original_catalog = controller_library.CATALOG_FILE
controller_library.CATALOG_FILE = catalog_copy
data = json.loads(catalog_copy.read_text(encoding="utf-8"))
data["controllers"].append({"manufacturer": "Teste", "family": "T", "model": "Modelo FAB97", "application": "genset", "powerTopology": "genset_only"})
assert controller_library.catalog_for_model("Modelo FAB97") is None
catalog_copy.write_text(json.dumps(data), encoding="utf-8")
assert controller_library.catalog_for_model("Modelo FAB97")["model"] == "Modelo FAB97"
assert controller_library.catalog_power_topology_hint("modelo  fab97") == "genset_only"
assert power_topology._catalog_topology({"controller_model": "Modelo FAB97"}) == ("genset_only", "catalog")
controller_library.CATALOG_FILE = original_catalog
print("Catálogo: 1 montagem, cópia por chamada e invalidação por mudança do arquivo: OK")

# 4. custo para 1000 geradores (mesmo caminho do overlay: assets -> catálogo -> binding)
for gen in generators:
    resolve_power_topology(gen, ["rpm", "mains_frequency"], True)
power_topology.ASSET_TOPOLOGY_CHECK_SECONDS = 1.0
t0 = time.perf_counter()
for gen in generators:
    resolve_power_topology(gen, ["rpm", "mains_frequency"], True)
elapsed_ms = (time.perf_counter() - t0) * 1000
print(f"resolve_power_topology x{len(generators)}: {elapsed_ms:.1f} ms")
assert elapsed_ms < 100, elapsed_ms
print("Custo da topologia para 1000 geradores < 100 ms: OK")

print("RC Geradores topologia/catálogo em cache (FAB-0097 R2): OK")
