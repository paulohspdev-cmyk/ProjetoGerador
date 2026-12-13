"""FAB-0115 (1): operação do lifecycle nunca termina "succeeded" sem todos os passos.

Incidente (FAB-0113 seção 5): o revert 1761 do G-113 terminou rc 0 / succeeded com
result_json={} tendo feito SÓ a retirada. Causa: o cliente do serviço privilegiado esperava 100 s
fixos; a retirada levou ~100 s, o asyncio.TimeoutError (str vazia) chegou ao worker como erro ""
e o registro trata erro vazio como sucesso. Sem update de listen_port nem provisão.

Aqui, com o worker real (lifecycle_worker.process_item) e o serviço privilegiado simulado:
  A) retirada que estoura o prazo do cliente -> operação failed, com mensagem, cadastro intocado;
  B) qualquer exceção sem mensagem vira failed com o nome do tipo;
  C) resultado vazio, sem ok ou com passo pendente -> failed (operação incompleta);
  D) reconfiguração completa registra os 3 passos e termina succeeded;
  E) o prazo do cliente acompanha RC_PROVISION_OPERATION_TIMEOUT (+ carência + 30 s).
"""

import asyncio
import os
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-lifecycle-nofalse-", ignore_cleanup_errors=True)
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "lifecycle.db")

from app import db, domain_routes, domain_store, lifecycle_worker, platform_store  # noqa: E402

db.init_db()
platform_store.init_platform_db()
domain_store.init_domain_db()
generator = db.create_generator({
    "tag": "G-913", "name": "Teste revert", "site": "Bancada", "controller_type": "COMAP",
    "controller_model": "InteliGen 200", "transport": "reverse_tcp", "host": "", "listen_port": 15032,
    "modbus_unit": 12, "rapid_device_num": 913, "enabled": True,
})
state = {"active": True}
domain_routes._active_binding = lambda _gid: {"generator_id": generator["id"]} if state["active"] else None


def run_operation(kind, payload):
    operation_id = f"test-{uuid.uuid4()}"
    platform_store.enqueue_lifecycle_operation(operation_id, generator["id"], kind, payload, "test", "administrador")
    item = platform_store.claim_lifecycle_operation()
    assert item and item["operationId"] == operation_id
    lifecycle_worker.process_item(item)
    return platform_store.get_lifecycle_operation(operation_id)


def revert_payload(port, unit):
    return {"transport": "reverse_tcp", "ip": "", "listenPort": port, "modbusUnit": unit,
            "confirmation": "RECONFIGURAR G-913"}


# A) retirada estoura o prazo do cliente (serviço não responde): failed, nada além da retirada.
class SilentReader:
    async def readline(self):
        await asyncio.sleep(3600)


class SinkWriter:
    def write(self, _data):
        pass

    async def drain(self):
        pass

    def close(self):
        pass

    async def wait_closed(self):
        pass


async def silent_service(_path):
    return SilentReader(), SinkWriter()


domain_routes.asyncio.open_unix_connection = silent_service
domain_routes.PROVISION_CLIENT_TIMEOUT = 0.3
operation = run_operation("reconfigure", revert_payload(15031, 12))
assert operation["status"] == "failed", operation
assert "sem resposta do serviço privilegiado" in operation["error"] and "reconcilie" in operation["error"], operation
current = db.get_generator(generator["id"])
assert int(current["listen_port"]) == 15032 and int(current["modbus_unit"]) == 12, current
print(f"A) retirada sem resposta no prazo: failed ({operation['error'][:60]}...), cadastro intocado: OK")

# B) exceção sem mensagem (o caso exato: asyncio.TimeoutError()).
real_execute = lifecycle_worker.execute_lifecycle_operation


async def raises_bare_timeout(_item):
    raise asyncio.TimeoutError()


lifecycle_worker.execute_lifecycle_operation = raises_bare_timeout
operation = run_operation("reconfigure", revert_payload(15031, 12))
assert operation["status"] == "failed" and operation["error"] == "TimeoutError sem mensagem", operation
assert lifecycle_worker.failure_message(RuntimeError("x")) == "RuntimeError: x"
print("B) exceção sem mensagem -> failed 'TimeoutError sem mensagem': OK")

# C) resultados incompletos.
for result, why in (
    ({}, "resultado vazio"),
    ({"ok": False}, "sem ok=true"),
    ({"ok": True, "changed": True}, "sem registro dos passos"),
    ({"ok": True, "changed": True, "steps": {"deprovision": "done", "update": "done", "provision": "pending"}},
     "provision=pending"),
):
    async def returns(_item, result=result):
        return result

    lifecycle_worker.execute_lifecycle_operation = returns
    operation = run_operation("reconfigure", revert_payload(15031, 12))
    assert operation["status"] == "failed" and why in operation["error"], (result, operation)
print("C) resultado vazio / sem ok / sem passos / passo pendente -> failed (operação incompleta): OK")

# D) reconfiguração completa: os 3 passos concluídos, succeeded.
lifecycle_worker.execute_lifecycle_operation = real_execute
calls = []


async def privileged(_gid, operation_name):
    calls.append(operation_name)
    state["active"] = operation_name == "provision"
    return {"ok": True}


async def deprovision(gid):
    return await privileged(gid, "deprovision")


domain_routes._privileged_operation = privileged
domain_routes._privileged_deprovision = deprovision
operation = run_operation("reconfigure", revert_payload(15031, 12))
assert operation["status"] == "succeeded", operation
assert operation["result"]["steps"] == {"deprovision": "done", "update": "done", "provision": "done"}, operation
assert calls == ["deprovision", "provision"], calls
current = db.get_generator(generator["id"])
assert int(current["listen_port"]) == 15031, current
print("D) reconfiguração completa: deprovision/update/provision = done, succeeded: OK")

# E) prazo do cliente acompanha o do serviço.
env = {**os.environ, "RC_PROVISION_OPERATION_TIMEOUT": "300", "RC_PROVISION_TERMINATE_GRACE": "5"}
proc = subprocess.run(
    [sys.executable, "-c", "from app import domain_routes as d; print(d.PROVISION_CLIENT_TIMEOUT)"],
    cwd=Path(__file__).resolve().parents[1], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    text=True, timeout=120,
)
# RCG-09 CR-06: a carência do cliente segue a faixa do serviço (10–120 s); 5 vira 10, como lá.
assert proc.stdout.strip().splitlines()[-1] == "340.0", proc.stdout
print("E) prazo do cliente = RC_PROVISION_OPERATION_TIMEOUT 300 + carência 10 (5 limitado à faixa do serviço) + 30 = 340 s: OK")
print("RC Geradores lifecycle sem sucesso falso (FAB-0115): OK")
