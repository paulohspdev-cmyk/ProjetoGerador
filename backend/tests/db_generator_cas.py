"""FAB-0109 M9 (Q01 rev 74): db.revert_generator_fields desfaz com compare-and-swap por campo.

Defeito (rev 74): a compensação do PATCH lia o valor atual e gravava em outra operação; uma
edição concorrente que chegasse entre as duas era sobrescrita pelo valor anterior.

Esperado:
  1) campo que ainda tem o valor gravado pela operação volta; campo alterado por outra pessoa
     fica como ela deixou; auditoria "revert" só com o que voltou;
  2) edição concorrente que segura a escrita (BEGIN IMMEDIATE) e grava enquanto a reversão
     espera: a reversão vê o valor novo e NÃO o sobrescreve (a condição está no UPDATE);
  3) estado resultante inválido (porta/Unit já de outro gerador) -> erro e nada muda;
  4) campo fora do contrato -> ValueError sem gravar.
"""

import os
import sqlite3
import tempfile
import threading
import time
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-dbcas-", ignore_cleanup_errors=True)
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "cas.db")

from app import db  # noqa: E402

db.init_db()
base = {"site": "Ensaio", "controller_type": "COMAP", "controller_model": "InteliGen NT",
        "transport": "reverse_tcp", "modbus_unit": 1}
gen = db.create_generator({**base, "tag": "GMG-C1", "name": "Original", "listen_port": 15009}, actor="t")
before = db.get_generator(gen["id"])
written = db.update_generator(gen["id"], {"name": "Patch", "listen_port": 15020}, actor="patch")


def audits(action):
    with db.connect() as conn:
        return [r[0] for r in conn.execute(
            "SELECT detail FROM audit_log WHERE action=? AND entity_id=? ORDER BY rowid", (action, gen["id"])
        )]


# 1) Outro operador mudou o nome depois do PATCH: só a porta volta.
db.update_generator(gen["id"], {"name": "Outro Operador"}, actor="outro")
restored = db.revert_generator_fields(
    gen["id"], {k: written[k] for k in ("name", "listen_port")},
    {k: before[k] for k in ("name", "listen_port")}, actor="patch (desfeito)")
current = db.get_generator(gen["id"])
assert restored == ["listen_port"], restored
assert current["name"] == "Outro Operador" and current["listen_port"] == 15009, current
assert audits("revert") == ["listen_port=15009"], audits("revert")
print("CAS por campo: porta volta, nome de outro operador preservado, auditoria só do que voltou: OK")

# 2) Edição concorrente segurando a escrita enquanto a reversão espera.
written = db.update_generator(gen["id"], {"name": "Patch 2"}, actor="patch")
locked = threading.Event()


def concurrent_edit():
    conn = sqlite3.connect(os.environ["RC_DB_FILE"], timeout=15)
    conn.execute("BEGIN IMMEDIATE")
    locked.set()
    conn.execute("UPDATE generators SET name='Concorrente' WHERE id=?", (gen["id"],))
    time.sleep(0.5)  # a reversão já começou e espera o lock
    conn.commit()
    conn.close()


worker = threading.Thread(target=concurrent_edit)
worker.start()
locked.wait(5)
restored = db.revert_generator_fields(gen["id"], {"name": "Patch 2"}, {"name": "Outro Operador"}, actor="patch")
worker.join()
assert restored == [] and db.get_generator(gen["id"])["name"] == "Concorrente", (restored, db.get_generator(gen["id"]))
print("Edição concorrente entre a decisão e a escrita: não é sobrescrita (condição no UPDATE): OK")

# 3) Estado resultante inválido: a porta antiga agora é de outro gerador com a mesma Unit.
written = db.update_generator(gen["id"], {"listen_port": 15030}, actor="patch")
other = db.create_generator({**base, "tag": "GMG-C2", "name": "Outro", "listen_port": 15009}, actor="t")
try:
    db.revert_generator_fields(gen["id"], {"listen_port": 15030}, {"listen_port": 15009}, actor="patch")
    raise AssertionError("reversão para porta/Unit de outro gerador aceita")
except (ValueError, sqlite3.IntegrityError) as exc:
    print(f"  recusado: {type(exc).__name__}: {exc}")
assert db.get_generator(gen["id"])["listen_port"] == 15030
print("Reversão para identidade já usada por outro gerador: recusada e nada muda: OK")

# 4) Campo fora do contrato.
try:
    db.revert_generator_fields(gen["id"], {"id": "x"}, {"id": "y"})
    raise AssertionError("campo id aceito")
except ValueError:
    pass
print("Campo fora do contrato: ValueError: OK")
print("RC Geradores reversão de gerador com compare-and-swap (FAB-0109 M9): OK")
