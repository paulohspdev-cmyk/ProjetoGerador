"""FAB-0115 (4): python -m app.cli generator provision (root, sem sessão web).

Caso real (FAB-0113 seção 6): depois do remap 1765 o G-113 ficou com cadastro 15031/Unit 12,
rapid_device_num NULL e sem Line/Device no Rapid; não havia caminho na CLI para provisioná-lo
pelo worker (lock, auditoria, reprovisão incremental com rollback).

O comando enfileira a MESMA operação "provision" da API; um lifecycle worker simulado executa
``domain_routes.execute_lifecycle_operation`` de verdade. Só o serviço privilegiado é simulado.
  1) dry-run é o padrão: valida e não grava nada (nem auditoria nem fila);
  2) recusas: desabilitado, Device sem binding (estado inconsistente), porta/Unit já
     provisionada para outro gerador, --confirm sem --reason, gerador inexistente;
  3) já provisionado: "nada a fazer", nada enfileirado;
  4) worker sem heartbeat: 69, nada enfileirado;
  5) --confirm (o caso do G-113): operação provision executada pelo worker, binding ativo,
     auditorias cli_provision / provision_requested / cli_provision_result com o ator cli:<usuário>;
  6) falha do serviço privilegiado: operação failed (70), nada fica provisionado;
  7) uma operação ativa por gerador: segundo pedido com outro em andamento é recusado.
"""

import asyncio
import io
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-cli-prov-", ignore_cleanup_errors=True)
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "cli.db")
os.environ["RC_RAPID_BINDINGS_FILE"] = str(Path(tmp.name) / "bindings.json")

from app import cli, db, domain_routes, domain_store, platform_store, rapid  # noqa: E402

db.init_db()
platform_store.init_platform_db()
domain_store.init_domain_db()


def make(tag, port, unit, *, enabled=True, device=None):
    g = db.create_generator({
        "tag": tag, "site": "Ensaio", "controller_type": "COMAP", "controller_model": "InteliGen 200",
        "transport": "reverse_tcp", "host": "", "listen_port": port, "modbus_unit": unit,
        "enabled": enabled, "rapid_device_num": device,
    }, actor="test")
    domain_store.sync_legacy_generators()
    return g


g113 = make("G-113", 15031, 12)
g_off = make("G-OFF", 15050, 1, enabled=False)
g_ghost = make("G-GHOST", 15051, 1, device=777)  # Device no cadastro sem binding
g_other = make("G-115", 15052, 3)
g_clash = make("G-CLASH", 15053, 4)

bindings = {g_other["id"]: {"generator_id": g_other["id"], "tag": "G-115", "transport": "reverse_tcp",
                            "listen_port": 15052, "modbus_unit": 3}}
calls = []
fail = {"provision": False}


async def fake_privileged(generator_id, operation):
    calls.append((operation, generator_id))
    if fail["provision"]:
        raise RuntimeError("Rapid recusou (simulado)")
    g = db.get_generator(generator_id)
    bindings[generator_id] = {"generator_id": generator_id, "tag": g["tag"], "transport": "reverse_tcp",
                              "listen_port": int(g["listen_port"]), "modbus_unit": int(g["modbus_unit"])}
    return {"ok": True, "existing": False, "operation": operation}


domain_routes._privileged_operation = fake_privileged
domain_routes._active_binding = lambda generator_id: bindings.get(generator_id)
rapid.load_bindings = lambda: list(bindings.values())

stop = threading.Event()
alive = threading.Event()
hold = threading.Event()


def lifecycle_worker():
    from app import lifecycle_worker as lw  # noqa: F401 - mesma semântica de término do worker real
    while not stop.is_set():
        if alive.is_set():
            platform_store.touch_worker_heartbeat("lifecycle", "ok")
        if hold.is_set():
            time.sleep(0.05)
            continue
        item = platform_store.claim_lifecycle_operation()
        if not item:
            time.sleep(0.05)
            continue
        try:
            result = asyncio.run(domain_routes.execute_lifecycle_operation(item))
        except Exception as exc:  # noqa: BLE001
            platform_store.finish_lifecycle_operation(item["operationId"], error=str(getattr(exc, "detail", exc)) or type(exc).__name__)
        else:
            platform_store.finish_lifecycle_operation(item["operationId"], result=result)


worker = threading.Thread(target=lifecycle_worker, daemon=True)
worker.start()


def run(*argv):
    out, err = io.StringIO(), io.StringIO()
    real_err = sys.stderr
    sys.stderr = err
    try:
        code = cli.run(list(argv), requester="paulo", out=out)
    finally:
        sys.stderr = real_err
    return code, out.getvalue(), err.getvalue()


def counts():
    with db.connect() as conn:
        return (conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0],
                conn.execute("SELECT COUNT(*) FROM lifecycle_operations").fetchone()[0])


# 1) dry-run padrão.
before = counts()
code, out, _ = run("generator", "provision", "--id", "G-113")
plan = json.loads(out)
assert code == 0 and plan["mode"] == "dry-run" and plan["identity"] == "reverse_tcp:15031/Unit 12", out
assert "validações OK" in plan["result"] and counts() == before and calls == [], (plan, calls)
print("1) dry-run padrão: validações OK, nada gravado nem enfileirado: OK")

# 2) recusas.
for argv, needle in (
    (("--id", "G-OFF"), "desabilitado"),
    (("--id", "G-GHOST"), "binding ativo está ausente"),
    (("--id", "G-NADA"), "não encontrado"),
):
    code, _, err = run("generator", "provision", *argv)
    assert code == cli.EXIT_INVALID and needle in err, (argv, code, err)
bindings["clash"] = {"generator_id": "outro", "tag": "G-X", "transport": "reverse_tcp", "listen_port": 15053, "modbus_unit": 4}
code, _, err = run("generator", "provision", "--id", "G-CLASH")
assert code == cli.EXIT_INVALID and "já provisionada para G-X" in err, (code, err)
bindings.pop("clash")
code, _, err = run("generator", "provision", "--id", "G-113", "--confirm")
assert code == cli.EXIT_USAGE and "--reason" in err, (code, err)
assert counts() == before and calls == []
print("2) recusas: desabilitado, Device sem binding, porta/Unit de outro, inexistente, sem --reason: OK")

# 3) já provisionado.
code, out, _ = run("generator", "provision", "--id", "G-115", "--confirm", "--reason", "conferência")
assert code == 0 and "já provisionado" in json.loads(out)["result"] and counts() == before, out
print("3) já provisionado: nada a fazer, nada enfileirado: OK")

# 4) worker sem heartbeat.
code, _, err = run("generator", "provision", "--id", "G-113", "--confirm", "--reason", "FAB-0115 G-113")
assert code == cli.EXIT_WORKER and counts() == before, (code, err)
print("4) worker sem heartbeat: 69, nada enfileirado: OK")

# 5) --confirm: o caso do G-113.
alive.set()
# Espera o heartbeat existir: com um tempo fixo, em runner lento o CLI recusava (69) antes dele.
deadline = time.monotonic() + 30
while not cli._worker_alive()[0]:
    assert time.monotonic() < deadline, "worker simulado não gravou heartbeat em 30 s"
    time.sleep(0.05)
code, out, err = run("generator", "provision", "--id", "G-113", "--confirm", "--reason", "FAB-0115 G-113",
                     "--timeout", "10", "--poll", "0.05")
result = json.loads(out)
assert code == 0 and result["operation"]["status"] == "succeeded", (code, out, err)
assert calls == [("provision", g113["id"])] and g113["id"] in bindings, calls
with db.connect() as conn:
    actions = [(r["actor"], r["action"]) for r in conn.execute(
        "SELECT actor,action FROM audit_log WHERE entity_id=? ORDER BY id", (g113["id"],))]
assert ("cli:paulo", "cli_provision") in actions and ("cli:paulo", "provision_requested") in actions, actions
assert ("cli:paulo", "cli_provision_result") in actions, actions
print("5) --confirm (G-113 15031/U12 sem Device): provision pelo worker, binding ativo, auditorias: OK")

# 6) falha do serviço privilegiado.
g_fail = make("G-FAIL", 15054, 5)
fail["provision"] = True
code, out, _ = run("generator", "provision", "--id", "G-FAIL", "--confirm", "--reason", "teste falha",
                   "--timeout", "10", "--poll", "0.05")
assert code == cli.EXIT_FAILED and json.loads(out)["operation"]["status"] == "failed", (code, out)
assert g_fail["id"] not in bindings
fail["provision"] = False
print("6) falha do serviço privilegiado: failed (70), nada provisionado: OK")

# 7) uma operação ativa por gerador.
g_lock = make("G-LOCK", 15055, 6)
hold.set()
platform_store.enqueue_lifecycle_operation("held-op-00001", g_lock["id"], "provision",
                                           {"operationId": "held-op-00001", "confirmation": "PROVISION"}, "test", "administrador")
code, _, err = run("generator", "provision", "--id", "G-LOCK", "--confirm", "--reason", "segundo pedido",
                   "--timeout", "1", "--poll", "0.05")
assert code == cli.EXIT_INVALID and "em andamento" in err, (code, err)
hold.clear()
stop.set()
print("7) uma operação ativa por gerador: segundo pedido recusado: OK")
print("RC Geradores CLI generator provision (FAB-0115): OK")
