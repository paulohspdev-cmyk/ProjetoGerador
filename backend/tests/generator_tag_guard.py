"""Regressão RCG-06 B02/A08 (rotas): tag de gerador x asset na API e boot do lifespan.

Antes: renomear/criar gerador com a tag de um asset avulso gravava o gerador e o
espelho estourava depois do commit (500); a API não subia com o conflito no banco.
Teste isolado: banco temporário, sem VM/modem.
"""

import os
import tempfile
from pathlib import Path

from fastapi import HTTPException

tmp = tempfile.TemporaryDirectory(prefix="rc-tag-guard-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "tag-guard.db")
os.environ["RC_ENABLE_IG200_CONTROL"] = "0"
os.environ["RC_RAPID_LOCAL_OFFSET"] = "10000"

from fastapi.testclient import TestClient  # noqa: E402

from app import db, domain_store, platform_store  # noqa: E402
from app.main import app, generator_update  # noqa: E402
from app.schemas import GeneratorUpdate  # noqa: E402

db.init_db()
domain_store.init_domain_db()
platform_store.init_platform_db()
admin = {"email": "test@local", "role": "administrador", "name": "test"}


def make_generator(tag: str, port: int) -> dict:
    return db.create_generator(
        {
            "tag": tag,
            "site": "Ensaio",
            "controller_type": "COMAP",
            "controller_model": "InteliGen NT",
            "transport": "reverse_tcp",
            "listen_port": port,
            "modbus_unit": 1,
        },
        actor="test",
    )


def mirrored(generator_id: str) -> dict | None:
    return next(
        (a for a in domain_store.list_assets() if a.get("legacy_generator_id") == generator_id),
        None,
    )


domain_store.create_asset({"tag": "GMG-01", "name": "Asset avulso", "kind": "other"}, actor="test")
good = make_generator("GMG-02", 15001)
domain_store.sync_legacy_generators()

try:
    generator_update(good["id"], GeneratorUpdate(tag="gmg-01"), user=admin)
    raise AssertionError("renomear para tag de asset avulso deveria dar 409")
except HTTPException as exc:
    assert exc.status_code == 409, exc.status_code
    assert "GMG-01" in str(exc.detail), exc.detail
assert db.get_generator(good["id"])["tag"] == "GMG-02", "rename recusado não pode ter sido gravado"
renamed = generator_update(good["id"], GeneratorUpdate(tag="GMG-03"), user=admin)
assert renamed["tag"] == "GMG-03"
assert mirrored(good["id"])["tag"] == "GMG-03"
same = generator_update(good["id"], GeneratorUpdate(tag="gmg-03"), user=admin)  # o próprio espelho
assert same["tag"] == "GMG-03"
print("B02 renomear gerador para tag de asset avulso: 409 sem gravar: OK")

# Conflito já gravado no banco (fora da API ou antes da correção): a API sobe e lista.
make_generator("GMG-01", 15002)
with TestClient(app) as client:
    assert client.get("/api/health").status_code == 200
assert domain_store.LAST_SYNC_SKIPPED, "conflito deveria constar como linha pulada"
print("A08 API sobe com linha conflitante no banco: OK")

print("RC Geradores tag de gerador x asset nas rotas (B02/A08): OK")
