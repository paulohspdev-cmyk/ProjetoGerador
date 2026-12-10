"""RCG-06 FAB-0078: 'database is locked' no domain-sync do startup da API.

No deploy 2 o lifespan registrou 11x "[domain-sync] gerador ... não espelhado no domínio v3:
database is locked". Causa: a sincronização abria uma transação DEFERRED (o primeiro
SAVEPOINT), lia e só depois escrevia. Em WAL, se outro processo (bridge) confirma uma escrita
depois da leitura, a promoção para escrita falha NA HORA (SQLITE_BUSY_SNAPSHOT: o busy_timeout
não se aplica) e o snapshot velho faz falhar todos os geradores seguintes.
Agora a sincronização começa com BEGIN IMMEDIATE (lock de escrita antes de ler; o
busy_timeout espera o outro escritor) e repete a rodada uma vez se ainda assim falhar.
"""

import os
import sqlite3
import tempfile
import threading
import time
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-domain-sync-locked-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "domain-sync.db")
os.environ["RC_ENABLE_IG200_CONTROL"] = "0"

from app import db, domain_store  # noqa: E402

db.init_db()
domain_store.init_domain_db()
generators = [
    db.create_generator(
        {"tag": f"GEN{i:03d}", "name": f"G{i}", "customer": "", "site": "S", "controller_type": "COMAP",
         "controller_model": "InteliGen 200", "transport": "reverse_tcp", "host": "",
         "listen_port": 15000 + i, "modbus_unit": 1, "rapid_device_num": 200 + i, "enabled": True},
        actor="test",
    )
    for i in range(1, 12)
]

# Outro processo (a bridge) escreve no mesmo banco logo depois da 1ª leitura da sincronização.
original_conflict = domain_store._conflicting_asset_for_tag
other = {"started": False, "committed_at": None, "error": None}
sync_started = {}


def other_writer():
    try:
        conn = sqlite3.connect(os.environ["RC_DB_FILE"], timeout=15)
        # Mudança real (UPDATE sem alteração de valor não invalida o snapshot do leitor).
        conn.execute("UPDATE generators SET name=name || '.' WHERE id=?", (generators[0]["id"],))
        conn.commit()
        conn.close()
        other["committed_at"] = time.monotonic()
    except sqlite3.Error as exc:  # pragma: no cover - reportado na asserção
        other["error"] = exc


def conflict_then_concurrent_write(conn, tag, generator_id):
    result = original_conflict(conn, tag, generator_id)  # a leitura abre o snapshot
    if not other["started"]:
        other["started"] = True
        writer = threading.Thread(target=other_writer)
        writer.start()
        writer.join(0.5)  # DEFERRED: a bridge confirma aqui; IMMEDIATE: ela espera o sync
    return result


domain_store._conflicting_asset_for_tag = conflict_then_concurrent_write
sync_started["at"] = time.monotonic()
count = domain_store.sync_legacy_generators()
sync_done = time.monotonic()
domain_store._conflicting_asset_for_tag = original_conflict
deadline = time.monotonic() + 20
while other["committed_at"] is None and other["error"] is None and time.monotonic() < deadline:
    time.sleep(0.05)

assert domain_store.LAST_SYNC_SKIPPED == [], domain_store.LAST_SYNC_SKIPPED[:2]
assert count == len(generators), count
assert other["error"] is None and other["committed_at"] is not None, other
print(f"domain-sync com escritor concorrente: {count} de {len(generators)} espelhados, 0 'database "
      "is locked'; o outro escritor esperou e confirmou depois: OK")

# Repetição: uma rodada inteira que falha por lock é refeita uma vez, e o inventário é relido
# DENTRO da nova transação (Q01 R5): entre as tentativas outro processo renomeia um gerador e
# cria outro; o retry não pode gravar o inventário velho por cima do espelho mais novo.
calls = {"n": 0}
original_sync_round = domain_store._sync_round
renamed_id = generators[1]["id"]


def concurrent_inventory_change():
    conn = sqlite3.connect(os.environ["RC_DB_FILE"], timeout=15)
    conn.execute("UPDATE generators SET name='RENOMEADO' WHERE id=?", (renamed_id,))
    conn.commit()
    conn.close()


def flaky_round(*args, **kwargs):
    calls["n"] += 1
    if calls["n"] == 1:
        concurrent_inventory_change()
        late = db.create_generator(
            {"tag": "GEN099", "name": "G99", "customer": "", "site": "S", "controller_type": "COMAP",
             "controller_model": "InteliGen 200", "transport": "reverse_tcp", "host": "",
             "listen_port": 15099, "modbus_unit": 1, "rapid_device_num": 299, "enabled": True},
            actor="test",
        )
        calls["late"] = late["id"]
        raise sqlite3.OperationalError("database is locked")
    return original_sync_round(*args, **kwargs)


domain_store._sync_round = flaky_round
count = domain_store.sync_legacy_generators()
domain_store._sync_round = original_sync_round
assert calls["n"] == 2 and domain_store.LAST_SYNC_SKIPPED == [], (calls, domain_store.LAST_SYNC_SKIPPED[:2])
assert count == len(generators) + 1, count
with db.connect() as conn:
    renamed = conn.execute("SELECT name FROM assets WHERE legacy_generator_id=?", (renamed_id,)).fetchone()
    late_row = conn.execute("SELECT id FROM assets WHERE legacy_generator_id=?", (calls["late"],)).fetchone()
assert renamed is not None and renamed["name"] == "RENOMEADO", dict(renamed) if renamed else None
assert late_row is not None, "gerador criado entre as tentativas não foi espelhado"
print("domain-sync: rodada com 'database is locked' é repetida uma vez com inventário relido na "
      "transação (renomeação e gerador novo entre tentativas espelhados, sem sobrescrita): OK")
print("RC Geradores domain-sync sem 'database is locked' no startup (FAB-0078): OK")
