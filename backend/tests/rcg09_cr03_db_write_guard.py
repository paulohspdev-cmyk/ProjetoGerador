"""RCG-09 CR-03 (banco, Q01 rev 116/119): framing misto é invariante do banco, na transação.

Rev 116: a checagem lia os outros geradores fora da transação; gravações concorrentes passavam.
Rev 119: (1) update_generator montava o estado prospectivo ANTES do BEGIN IMMEDIATE: T1 muda o
modelo, T2 (que leu o modelo antigo) muda a porta e o estado velho era validado; (2) o guard era
registrado pela camada de produto, e quem importa só app.db (ops/migrate_old_db.py) gravava sem
ele. Agora db._validate_reverse_framing roda sob BEGIN IMMEDIATE em toda gravação, sobre o
registro relido na transação, sem registro nem import lateral.

Modelos reais do catálogo: "IG4 200" usa modbus_rtu no reverse TCP; "InteliGen 200" usa
modbus_tcp.
"""
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-rcg09-cr03-db-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "test.db")
os.environ["RC_IBCOM_WEB_STATUS_FILE"] = str(Path(tmp.name) / "ibcom-web-status.json")
os.environ.pop("RC_RAPID_PORT_FRAMING_OVERRIDES", None)

from app import db  # noqa: E402

db.init_db()
RTU, TCP = "IG4 200", "InteliGen 200"
assert db.reverse_tcp_framing({"controller_model": RTU}) != db.reverse_tcp_framing(
    {"controller_model": TCP}
), "pré-condição: os dois modelos precisam ter framings diferentes"


def rec(tag, model, port, unit):
    return {
        "tag": tag, "site": "Lab", "controller_type": "GENERIC", "controller_model": model,
        "transport": "reverse_tcp", "listen_port": port, "modbus_unit": unit,
    }


def on_port(port):
    return sorted(
        db.reverse_tcp_framing(g) for g in db.list_generators()
        if g.get("enabled") and int(g.get("listen_port") or 0) == port
    )


def race_create(port):
    """Duas criações concorrentes; a checagem prévia (fora da transação) passa nas duas."""
    results, barrier = [], threading.Barrier(2, timeout=20)

    def run(tag, model, unit):
        record = rec(tag, model, port, unit)
        assert not db.reverse_framing_conflict(record, db.list_generators())  # checagem prévia
        barrier.wait()
        try:
            db.create_generator(record)
            results.append("ok")
        except db.GeneratorFramingConflictError:
            results.append("recusado")

    threads = [threading.Thread(target=run, args=(f"A{port}", RTU, 1)),
               threading.Thread(target=run, args=(f"B{port}", TCP, 2))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    return sorted(results)


# 0) contraprova: sem o invariante na transação, as duas criações gravam framing misto
original = db._validate_reverse_framing
db._validate_reverse_framing = lambda conn, record, previous: None
try:
    assert race_create(7101) == ["ok", "ok"] and len(set(on_port(7101))) == 2, on_port(7101)
finally:
    db._validate_reverse_framing = original
print("0) contraprova: sem o invariante, 2 criações concorrentes gravam framing misto: OK")

# 1) com o invariante: exatamente uma criação concorrente passa
assert race_create(7102) == ["ok", "recusado"] and len(on_port(7102)) == 1, on_port(7102)
print("1) criações concorrentes: uma passa, a outra é recusada na transação: OK")

# 2) cenário exato do Q01 rev 119: T1 muda o modelo; T2, com o registro antigo, muda a porta
x = db.create_generator(rec("X7103", TCP, 7103, 1))
y = db.create_generator(rec("Y7104", TCP, 7104, 1))
stale_y = db.get_generator(y["id"])  # T2 leu Y antes de T1


def t2_with_stale_read():
    real_get, calls = db.get_generator, []

    def stale_get(generator_id):
        calls.append(generator_id)
        return dict(stale_y) if len(calls) == 1 else real_get(generator_id)

    db.get_generator = stale_get
    try:
        return db.update_generator(y["id"], {"listen_port": 7103, "modbus_unit": 2})
    finally:
        db.get_generator = real_get


db.update_generator(y["id"], {"controller_model": RTU})  # T1 (Y sozinho na 7104: permitido)
# contraprova: validar o estado prospectivo montado do registro antigo deixaria passar
stale_prospective = {**stale_y, "listen_port": 7103, "modbus_unit": 2}
assert not db.reverse_framing_conflict(stale_prospective, db.list_generators())
try:
    t2_with_stale_read()
    raise AssertionError("T2 deveria ser recusado: Y já é modbus_rtu e X na 7103 é modbus_tcp")
except db.GeneratorFramingConflictError as exc:
    assert "framing misto" in str(exc).lower(), exc
current_y = db.get_generator(y["id"])
assert int(current_y["listen_port"]) == 7104 and current_y["controller_model"] == RTU, current_y
assert len(set(on_port(7103))) == 1
print("2) Q01 rev 119: T1 muda o modelo, T2 com leitura antiga muda a porta: recusado; "
      "validar o registro antigo aceitaria (contraprova): OK")

# 3) reconfiguração (allow_industrial_identity) e revert CAS revalidam na transação
try:
    db.update_generator(y["id"], {"listen_port": 7103, "modbus_unit": 3}, allow_industrial_identity=True)
    raise AssertionError("reconfiguração deveria ser recusada")
except db.GeneratorFramingConflictError:
    pass
try:
    db.revert_generator_fields(
        y["id"], {"modbus_unit": 1, "listen_port": 7104}, {"modbus_unit": 4, "listen_port": 7103}
    )
    raise AssertionError("revert deveria ser recusado")
except db.GeneratorFramingConflictError:
    pass
assert int(db.get_generator(y["id"])["listen_port"]) == 7104
print("3) reconfiguração e revert CAS para porta com outro framing recusados: OK")

# 4) só a mudança de conexão é julgada: renomear legado em porta já mista passa
db._validate_reverse_framing = lambda conn, record, previous: None
try:
    legacy = db.create_generator(rec("L7105", RTU, 7105, 1))
    db.create_generator(rec("M7105", TCP, 7105, 2))
finally:
    db._validate_reverse_framing = original
assert db.update_generator(legacy["id"], {"name": "Legado renomeado"})["name"] == "Legado renomeado"
print("4) renomear legado em porta já mista não é recusado: OK")

# 5) override de framing: porta fora da regra (mesmo env da bridge)
os.environ["RC_RAPID_PORT_FRAMING_OVERRIDES"] = "7106=modbus_rtu"
try:
    db.create_generator(rec("O7106", RTU, 7106, 1))
    db.create_generator(rec("P7106", TCP, 7106, 2))
finally:
    os.environ.pop("RC_RAPID_PORT_FRAMING_OVERRIDES", None)
print("5) porta com override de framing fica fora da regra: OK")

# 6) ops/migrate_old_db.py importa só app.db: o invariante vale sem nenhum registro
old = Path(tmp.name) / "old.db"
src = sqlite3.connect(old)
src.execute(
    "CREATE TABLE generators (code TEXT, name TEXT, customer TEXT, site TEXT, controller_type TEXT,"
    " controller_model TEXT, transport TEXT, modbus_unit INTEGER, listen_port INTEGER, enabled INTEGER)"
)
src.executemany(
    "INSERT INTO generators VALUES (?,?,?,?,?,?,?,?,?,?)",
    [("MIG-1", "M1", "", "S", "GENERIC", RTU, "rtu_over_tcp", 1, 7201, 1),
     ("MIG-2", "M2", "", "S", "GENERIC", TCP, "rtu_over_tcp", 2, 7201, 1)],
)
src.commit()
src.close()
target = Path(tmp.name) / "migrated.db"
env = {**os.environ, "RC_DB_FILE": str(target)}
script = Path(__file__).resolve().parents[2] / "ops" / "migrate_old_db.py"
proc = subprocess.run(
    [sys.executable, str(script), "--source", str(old)],
    env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120, check=False,
)
assert proc.returncode != 0 and "Framing misto" in proc.stdout, proc.stdout
migrated = sqlite3.connect(target)
tags = [row[0] for row in migrated.execute("SELECT tag FROM generators ORDER BY tag")]
migrated.close()
assert tags == ["MIG-1"], tags
print("6) migrate_old_db (só app.db): o segundo framing na porta é recusado, nada misto gravado: OK")
print("RCG-09 CR-03 framing misto como invariante do banco: OK")
