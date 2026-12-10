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
clash = make_generator("gmg-01", 15002)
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

conflicting = make_generator("GMG-01", 15003)  # conflita de novo com o asset avulso
assert domain_store.sync_legacy_generators() >= 1  # demais linhas seguem

# Reconfiguração depende do espelho do SEU gerador para decidir o rollback.
try:
    domain_store.sync_legacy_generators(require_generator_id=conflicting["id"])
    raise AssertionError("sync exigido para o gerador conflitante deveria falhar")
except ValueError as exc:
    assert "GMG-01" in str(exc)
assert domain_store.sync_legacy_generators(require_generator_id=late["id"]) >= 1
print("Sync exigido por gerador (rollback da reconfiguração) continua estrito: OK")

print("RC Geradores sync de assets tolerante (B02/A08): OK")
