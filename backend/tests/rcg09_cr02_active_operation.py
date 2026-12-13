"""RCG-09 CR-02 (banco): consulta da operação de ciclo de vida ativa de um gerador.

A provisão passa a ser idempotente (backend:product): com uma operação de provisão já na
fila ou em execução para o gerador, o pedido devolve essa operação em vez de 409. Para isso,
platform_store.get_active_lifecycle_operation devolve a operação 'queued'/'running' (ou None).
"""
import os
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-rcg09-cr02-db-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "test.db")
os.environ["RC_IBCOM_WEB_STATUS_FILE"] = str(Path(tmp.name) / "ibcom-web-status.json")

from app import db, platform_store  # noqa: E402

db.init_db()
platform_store.init_platform_db()

assert platform_store.get_active_lifecycle_operation("g-x") is None
queued = platform_store.enqueue_lifecycle_operation(
    "op-1", "g-x", "provision", {"confirmation": "PROVISION", "operationId": "op-1"}, "t", "administrador"
)
active = platform_store.get_active_lifecycle_operation("g-x")
assert active and active["operationId"] == queued["operationId"] == "op-1", active
assert active["kind"] == "provision" and active["status"] == "queued", active
assert platform_store.get_active_lifecycle_operation("g-outro") is None
print("1) operação na fila é a ativa do gerador; outro gerador não tem: OK")

claimed = platform_store.claim_lifecycle_operation()
assert claimed and claimed["operationId"] == "op-1"
assert platform_store.get_active_lifecycle_operation("g-x")["status"] == "running"
platform_store.finish_lifecycle_operation("op-1", {"ok": True})
assert platform_store.get_active_lifecycle_operation("g-x") is None
print("2) em execução continua ativa; concluída deixa de ser: OK")
print("RCG-09 CR-02 operação ativa por gerador: OK")
