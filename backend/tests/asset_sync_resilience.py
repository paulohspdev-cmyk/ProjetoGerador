"""Regressão RCG-06 B02/A08: sync legado -> domínio v3 tolerante e tag de gerador x asset.

B02: tag de gerador igual à de um asset avulso fazia o upsert do sync estourar
IntegrityError (assets.tag UNIQUE), derrubando GET de assets/topologia e o boot da API.
A08: uma linha ruim (ex.: porta incompatível com RC_RAPID_LOCAL_OFFSET) abortava o sync
inteiro (e, no lifespan, o boot da API).
Teste isolado: banco temporário, sem VM/modem.
"""

import os
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-asset-sync-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "asset-sync.db")
os.environ["RC_ENABLE_IG200_CONTROL"] = "0"
os.environ["RC_RAPID_LOCAL_OFFSET"] = "10000"

from app import db, domain_store, platform_store  # noqa: E402

db.init_db()
domain_store.init_domain_db()
platform_store.init_platform_db()


def make_generator(tag: str, port: int, unit: int = 1) -> dict:
    return db.create_generator(
        {
            "tag": tag,
            "site": "Ensaio",
            "controller_type": "COMAP",
            "controller_model": "InteliGen NT",
            "transport": "reverse_tcp",
            "listen_port": port,
            "modbus_unit": unit,
        },
        actor="test",
    )


def make_legacy_conflict(tag: str, port: int) -> dict:
    """Simula conflito JÁ gravado no banco (antes da validação ou fora da API)."""
    original = db._validate_generator_tag_against_assets
    db._validate_generator_tag_against_assets = lambda _conn, _record: None
    try:
        return make_generator(tag, port)
    finally:
        db._validate_generator_tag_against_assets = original


def mirrored(generator_id: str) -> dict | None:
    for asset in domain_store.list_assets():
        if asset.get("legacy_generator_id") == generator_id:
            return asset
    return None


# --- B02: asset avulso "GMG-01" criado antes de um gerador com a mesma tag -------------
standalone = domain_store.create_asset({"tag": "GMG-01", "name": "Asset avulso", "kind": "other"}, actor="test")
good = make_generator("GMG-02", 15001)
domain_store.sync_legacy_generators()
assert mirrored(good["id"]) is not None

# O estado conflitante pode já existir no banco (criado antes da validação ou fora da API).
clash = make_legacy_conflict("gmg-01", 15002)
synced = domain_store.sync_legacy_generators()  # antes: sqlite3.IntegrityError
assert mirrored(clash["id"]) is None, "gerador conflitante não pode sobrescrever o asset avulso"
assert mirrored(good["id"]) is not None, "gerador saudável deve continuar espelhado"
assert domain_store.get_asset(standalone["id"])["name"] == "Asset avulso"
skipped = {item["generatorId"]: item for item in domain_store.LAST_SYNC_SKIPPED}
assert clash["id"] in skipped and "GMG-01" in skipped[clash["id"]]["reason"], skipped
assert synced == 1, synced
domain_store.list_assets()  # GET de assets não pode quebrar
print("B02 sync tolerante a tag de gerador igual a asset avulso: OK")

# A validação explícita recusa criar/renomear gerador com a tag de um asset alheio.
try:
    domain_store.ensure_generator_tag_available("gmg-01")
    raise AssertionError("tag de asset avulso deveria ser recusada")
except ValueError as exc:
    assert "GMG-01" in str(exc)
domain_store.ensure_generator_tag_available("GMG-02", generator_id=good["id"])  # o próprio espelho
domain_store.ensure_generator_tag_available("GMG-99")

print("B02 checagem de tag de gerador x asset avulso: OK")

# --- A08: linha que viola a validação de conexão não aborta o sync nem o boot ----------
db.delete_generator(clash["id"], actor="test")
os.environ["RC_RAPID_LOCAL_OFFSET"] = "60000"  # 15001+60000 > 65535: conexão inválida
try:
    late = make_generator("GMG-04", 5001)  # 5001+60000 = 65001: válida mesmo com offset alto
    synced = domain_store.sync_legacy_generators()  # antes: ValueError abortava tudo
finally:
    os.environ["RC_RAPID_LOCAL_OFFSET"] = "10000"
skipped = {item["generatorId"] for item in domain_store.LAST_SYNC_SKIPPED}
assert good["id"] in skipped, domain_store.LAST_SYNC_SKIPPED
assert mirrored(late["id"]) is not None, "linha boa depois da ruim deve ser espelhada"
assert synced == 1, synced
assert mirrored(good["id"]) is not None, "espelho anterior da linha ruim permanece intacto"
print("A08 linha inválida pulada; demais sincronizadas: OK")

conflicting = make_legacy_conflict("GMG-01", 15003)  # conflita de novo com o asset avulso
assert domain_store.sync_legacy_generators() >= 1  # demais linhas seguem

# Reconfiguração depende do espelho do SEU gerador para decidir o rollback.
try:
    domain_store.sync_legacy_generators(require_generator_id=conflicting["id"])
    raise AssertionError("sync exigido para o gerador conflitante deveria falhar")
except ValueError as exc:
    assert "GMG-01" in str(exc)
assert domain_store.sync_legacy_generators(require_generator_id=late["id"]) >= 1
print("Sync exigido por gerador (rollback da reconfiguração) continua estrito: OK")


# --- B02 corrida: checagem e gravação na MESMA transação (revisão Q01 do #282) ---------
import threading  # noqa: E402

from app import db as _db  # noqa: E402


def run_paused(target, hook_owner, hook_name, other):
    """Pausa `target` DENTRO da transação de escrita (após a checagem) e roda `other`."""
    inside = threading.Event()
    release = threading.Event()
    original = getattr(hook_owner, hook_name)

    def paused(*args, **kwargs):
        result = original(*args, **kwargs)
        inside.set()
        assert release.wait(10), "teste travou"
        return result

    setattr(hook_owner, hook_name, paused)
    outcome = {}

    def first():
        try:
            outcome["first"] = target()
        except Exception as exc:  # noqa: BLE001
            outcome["first"] = exc

    def second():
        try:
            outcome["second"] = other()
        except Exception as exc:  # noqa: BLE001
            outcome["second"] = exc

    t1 = threading.Thread(target=first)
    t1.start()
    assert inside.wait(10), "primeira escrita não chegou à checagem"
    setattr(hook_owner, hook_name, original)  # a segunda usa a checagem normal
    t2 = threading.Thread(target=second)
    t2.start()
    t2.join(0.5)
    assert t2.is_alive(), "segunda escrita deveria esperar a transação da primeira (BEGIN IMMEDIATE)"
    release.set()
    t1.join(10)
    t2.join(20)
    return outcome["first"], outcome["second"]


# Gerador grava primeiro; asset com a mesma tag chega no meio da transação.
gen_first, asset_second = run_paused(
    lambda: make_generator("RACE-1", 15011),
    _db,
    "_validate_generator_tag_against_assets",
    lambda: domain_store.create_asset({"tag": "race-1", "name": "Concorrente", "kind": "other"}, actor="test"),
)
assert isinstance(gen_first, dict) and gen_first["tag"] == "RACE-1", gen_first
assert isinstance(asset_second, ValueError) and "RACE-1" in str(asset_second), asset_second
domain_store.sync_legacy_generators(require_generator_id=gen_first["id"])
assert mirrored(gen_first["id"]) is not None, "gerador vencedor precisa estar espelhado"

# Asset grava primeiro; gerador com a mesma tag chega no meio da transação.
asset_first, gen_second = run_paused(
    lambda: domain_store.create_asset({"tag": "RACE-2", "name": "Avulso", "kind": "other"}, actor="test"),
    domain_store,
    "_ensure_asset_tag_free_of_generators",
    lambda: make_generator("race-2", 15012),
)
assert isinstance(asset_first, dict) and asset_first["tag"] == "RACE-2", asset_first
assert isinstance(gen_second, _db.GeneratorTagConflictError), gen_second
assert not [g for g in _db.list_generators() if g["tag"] == "RACE-2"], "gerador perdedor não pode ter sido gravado"

# Renomear asset para a tag de um gerador também é recusado na transação.
try:
    domain_store.update_asset(asset_first["id"], {"tag": "race-1"}, actor="test")
    raise AssertionError("renomear asset para tag de gerador deveria falhar")
except ValueError as exc:
    assert "RACE-1" in str(exc)
assert domain_store.get_asset(asset_first["id"])["tag"] == "RACE-2"
print("B02 corrida gerador x asset: checagem e gravação na mesma transação, nos dois sentidos: OK")

print("RC Geradores sync de assets tolerante (B02/A08): OK")
