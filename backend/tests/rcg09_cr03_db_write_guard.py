"""RCG-09 CR-03 (banco, Q01 rev 116): guard de gravação de gerador DENTRO da transação.

A recusa de framing misto (produto) lia os outros geradores antes e fora da transação do
INSERT/UPDATE; duas gravações concorrentes viam a porta vazia e passavam. db agora chama os
guards registrados sob BEGIN IMMEDIATE em create_generator, update_generator e
revert_generator_fields, com os demais geradores lidos na própria transação.
"""
import os
import tempfile
import threading
import time
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-rcg09-cr03-db-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "test.db")
os.environ["RC_IBCOM_WEB_STATUS_FILE"] = str(Path(tmp.name) / "ibcom-web-status.json")

from app import db  # noqa: E402

db.init_db()


def rec(tag, model, port, unit):
    return {
        "tag": tag, "site": "Lab", "controller_type": "GENERIC", "controller_model": model,
        "transport": "reverse_tcp", "listen_port": port, "modbus_unit": unit,
    }


SEEN_PREVIOUS = []


def mixed(record, previous, others):
    """Guard de teste: na mesma porta reverse, o modelo faz o papel do framing; só julga quando a
    gravação muda porta/modelo (como o guard de produto)."""
    time.sleep(0.25)  # alarga a janela entre ler e gravar
    SEEN_PREVIOUS.append(previous)
    if previous and all(
        str(previous.get(k)) == str(record.get(k)) for k in ("listen_port", "controller_model")
    ):
        return
    for other in others:
        if (
            other.get("transport") == "reverse_tcp"
            and int(other.get("listen_port") or 0) == int(record.get("listen_port") or 0)
            and other.get("controller_model") != record.get("controller_model")
        ):
            raise RuntimeError(f"framing misto com {other['tag']}")


def race(port, writer):
    results = []
    barrier = threading.Barrier(2)

    def run(tag, model, unit):
        barrier.wait()
        try:
            writer(rec(tag, model, port, unit))
            results.append("ok")
        except RuntimeError:
            results.append("recusado")

    threads = [threading.Thread(target=run, args=(f"A{port}", "M-A", 1)),
               threading.Thread(target=run, args=(f"B{port}", "M-B", 2))]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    on_port = [g for g in db.list_generators() if int(g.get("listen_port") or 0) == port]
    return sorted(results), len(on_port)


# 0) contraprova do padrão antigo: checar fora da transação e depois gravar deixa as duas passarem
def check_then_write(record):
    others = [g for g in db.list_generators()]
    mixed(record, None, others)
    db.create_generator(record)


results, stored = race(7101, check_then_write)
assert results == ["ok", "ok"] and stored == 2, (results, stored)
print("0) contraprova: checar fora da transação deixa 2 framings na mesma porta: OK")

# 1) guard na transação: exatamente uma criação concorrente passa
db.register_generator_write_guard(mixed)
db.register_generator_write_guard(mixed)
assert db._GENERATOR_WRITE_GUARDS.count(mixed) == 1
results, stored = race(7102, db.create_generator)
assert results == ["ok", "recusado"] and stored == 1, (results, stored)
print("1) criações concorrentes: uma passa, a outra é recusada na transação: OK")

# 2) edição: recusa dentro da transação e nada fica gravado
# quem venceu a corrida na 7102 é aleatório; o outro gerador usa o modelo oposto ao vencedor
winner = next(g for g in db.list_generators() if int(g["listen_port"]) == 7102)["controller_model"]
other = db.create_generator(rec("C7103", "M-B" if winner == "M-A" else "M-A", 7103, 3))
try:
    db.update_generator(other["id"], {"listen_port": 7102})
    raise AssertionError("update deveria ser recusado")
except RuntimeError:
    pass
assert int(db.get_generator(other["id"])["listen_port"]) == 7103
print("2) edição para porta com outro framing recusada; registro intacto: OK")

# 3) caminho privilegiado (reconfiguração) também passa pelo guard
try:
    db.update_generator(other["id"], {"listen_port": 7102}, allow_industrial_identity=True)
    raise AssertionError("reconfiguração deveria ser recusada")
except RuntimeError:
    pass
assert int(db.get_generator(other["id"])["listen_port"]) == 7103
print("3) gravação da reconfiguração (allow_industrial_identity) recusada pelo guard: OK")

# 4) compensação CAS também revalida
try:
    db.revert_generator_fields(other["id"], {"listen_port": 7103}, {"listen_port": 7102})
    raise AssertionError("revert deveria ser recusado")
except RuntimeError:
    pass
assert int(db.get_generator(other["id"])["listen_port"]) == 7103
assert SEEN_PREVIOUS[-1] and int(SEEN_PREVIOUS[-1]["listen_port"]) == 7103, SEEN_PREVIOUS[-1]
print("4) revert CAS para porta com outro framing recusado (anterior lido antes do UPDATE): OK")

# 5) o guard recebe o anterior: gravação sem mudança de conexão num estado já misto passa
legacy = db.create_generator(rec("D7104", "M-A", 7104, 4))
db._GENERATOR_WRITE_GUARDS.remove(mixed)
db.create_generator(rec("E7104", "M-B", 7104, 5))  # legado misto, gravado sem guard
db.register_generator_write_guard(mixed)
assert db.update_generator(legacy["id"], {"name": "Legado renomeado"})["name"] == "Legado renomeado"
assert SEEN_PREVIOUS[-1] and SEEN_PREVIOUS[-1]["id"] == legacy["id"]
print("5) editar o nome de um legado em porta já mista não é recusado (guard vê o anterior): OK")
print("RCG-09 CR-03 guard de gravação na transação: OK")
