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
from app.main import app, generator_create, generator_update  # noqa: E402
from app.schemas import GeneratorCreate, GeneratorUpdate  # noqa: E402
import threading  # noqa: E402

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

# POST com a tag de um asset avulso: 409 e nada gravado (checado na transação do INSERT).
modem = platform_store.create_field_device(
    {"kind": "modem", "name": "MDM-TAG", "status": "unknown",
     "metadata": {"admissionPort": 15005, "admissionIp": "10.0.0.5"}},
    actor="test",
)
platform_store.update_field_device(modem["id"], {"status": "approved_unlinked"}, actor="test")
before = len(db.list_generators())
try:
    generator_create(
        GeneratorCreate(tag="gmg-01", site="Ensaio", controller="InteliGen NT", controllerType="COMAP",
                        transport="reverse_tcp", listenPort=15005, modemId=modem["id"]),
        user=admin,
    )
    raise AssertionError("POST com tag de asset avulso deveria dar 409")
except HTTPException as exc:
    assert exc.status_code == 409, (exc.status_code, exc.detail)
    assert "GMG-01" in str(exc.detail)
assert len(db.list_generators()) == before, "POST recusado não pode ter gravado gerador"
print("B02 POST de gerador com tag de asset avulso: 409 sem gravar: OK")

# Corrida pela rota: asset sendo criado (dentro da transação) quando chega o PATCH.
inside, release = threading.Event(), threading.Event()
original_check = domain_store._ensure_asset_tag_free_of_generators


def paused_check(*args, **kwargs):
    original_check(*args, **kwargs)
    inside.set()
    assert release.wait(10)


domain_store._ensure_asset_tag_free_of_generators = paused_check
asset_result = {}
asset_thread = threading.Thread(
    target=lambda: asset_result.setdefault(
        "asset", domain_store.create_asset({"tag": "RACE-R", "kind": "other"}, actor="test")
    )
)
asset_thread.start()
assert inside.wait(10)
domain_store._ensure_asset_tag_free_of_generators = original_check
patch_result = {}


def do_patch():
    try:
        patch_result["ok"] = generator_update(good["id"], GeneratorUpdate(tag="race-r"), user=admin)
    except HTTPException as exc:
        patch_result["err"] = exc


patch_thread = threading.Thread(target=do_patch)
patch_thread.start()
patch_thread.join(0.5)
assert patch_thread.is_alive(), "PATCH deveria esperar a transação do asset"
release.set()
asset_thread.join(10)
patch_thread.join(20)
assert asset_result["asset"]["tag"] == "RACE-R"
assert "err" in patch_result and patch_result["err"].status_code == 409, patch_result
assert db.get_generator(good["id"])["tag"] == "GMG-03", "PATCH perdedor não pode ter gravado"
assert mirrored(good["id"])["tag"] == "GMG-03"
print("B02 corrida pela rota (asset x PATCH): 409, sem sucesso com espelho ausente: OK")

# Conflito já gravado no banco (fora da API ou antes da correção): a API sobe e lista.
_original = db._validate_generator_tag_against_assets
db._validate_generator_tag_against_assets = lambda _conn, _record: None
try:
    make_generator("GMG-01", 15002)
finally:
    db._validate_generator_tag_against_assets = _original
with TestClient(app) as client:
    assert client.get("/api/health").status_code == 200
assert domain_store.LAST_SYNC_SKIPPED, "conflito deveria constar como linha pulada"
print("A08 API sobe com linha conflitante no banco: OK")

print("RC Geradores tag de gerador x asset nas rotas (B02/A08): OK")

# FAB-0109 M9: PATCH com modemId inválido não grava o gerador (processo separado).
import subprocess as _fab0109_subprocess  # noqa: E402
import sys as _fab0109_sys  # noqa: E402

_fab0109 = _fab0109_subprocess.run(
    [_fab0109_sys.executable, str(Path(__file__).resolve().parent / "generator_patch_modem.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_fab0109_subprocess.PIPE,
    stderr=_fab0109_subprocess.STDOUT, text=True, timeout=120, check=False,
)
assert _fab0109.returncode == 0, _fab0109.stdout
print("PATCH de gerador valida o modem antes do update (FAB-0109 M9): OK")
