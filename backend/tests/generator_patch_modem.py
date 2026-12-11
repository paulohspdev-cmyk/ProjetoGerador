"""FAB-0109 M9: PATCH de gerador com modemId inválido não grava nada.

Defeito (FAB-0105 M9): generator_update fazia db.update_generator (commit) e só depois
link_modem_to_generator. Com o vínculo recusado, a rota respondia 422, mas a alteração ficava
gravada e o espelho v3 (domain_store.sync_legacy_generators) ficava sem sincronizar.

Esperado: modem inexistente, não aprovado ou de outra porta -> 422 SEM alterar o gerador (nome,
porta) e sem vínculo; modem válido -> 200, alteração gravada, vínculo e espelho sincronizados.
"""

import os
import tempfile
from pathlib import Path

from fastapi import HTTPException

tmp = tempfile.TemporaryDirectory(prefix="rc-m9-", ignore_cleanup_errors=True)
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "m9.db")
os.environ["RC_ENABLE_IG200_CONTROL"] = "0"
os.environ["RC_RAPID_LOCAL_OFFSET"] = "10000"

from app import db, domain_store, platform_store  # noqa: E402
from app.main import generator_update  # noqa: E402
from app.schemas import GeneratorUpdate  # noqa: E402

db.init_db()
domain_store.init_domain_db()
platform_store.init_platform_db()
admin = {"email": "test@local", "role": "administrador", "name": "test"}

gen = db.create_generator({
    "tag": "GMG-09", "name": "Original", "site": "Ensaio", "controller_type": "COMAP",
    "controller_model": "InteliGen NT", "transport": "reverse_tcp", "listen_port": 15009,
    "modbus_unit": 1,
}, actor="test")
domain_store.sync_legacy_generators()


def modem(port: int, status: str) -> dict:
    return platform_store.create_field_device({
        "kind": "modem", "name": f"Modem {port} {status}", "listen_port": port,
        "status": status, "metadata": {"admissionPort": port},
    }, actor="test")


def links() -> list:
    with db.connect() as conn:
        return [tuple(r) for r in conn.execute(
            "SELECT field_device_id FROM field_device_links WHERE generator_id=?", (gen["id"],)
        ).fetchall()]


def mirror_name() -> str | None:
    asset = next((a for a in domain_store.list_assets() if a.get("legacy_generator_id") == gen["id"]), None)
    return asset and asset.get("name")


other_port = modem(15010, "approved_unlinked")
pending = modem(15009, "pending")
cases = (("inexistente", "fd-nao-existe"), ("não aprovado", pending["id"]),
         ("de outra porta", other_port["id"]))
for label, modem_id in cases:
    try:
        generator_update(gen["id"], GeneratorUpdate(name=f"Alterado {label}", modemId=modem_id), user=admin)
        raise AssertionError(f"modem {label} aceito")
    except HTTPException as exc:
        assert exc.status_code == 422, (label, exc.status_code, exc.detail)
    current = db.get_generator(gen["id"])
    assert current["name"] == "Original", (label, current["name"])
    assert links() == [], (label, links())
print("Modem inexistente, não aprovado e de outra porta: 422 sem gravar o gerador: OK")

# Troca de porta junto com o modem: a validação usa a porta NOVA.
try:
    generator_update(gen["id"], GeneratorUpdate(listenPort=15011, modemId=other_port["id"]), user=admin)
    raise AssertionError("modem da 15010 aceito para a porta nova 15011")
except HTTPException as exc:
    assert exc.status_code == 422, exc.detail
assert db.get_generator(gen["id"])["listen_port"] == 15009
generator_update(gen["id"], GeneratorUpdate(listenPort=15010, name="Novo", modemId=other_port["id"]), user=admin)
current = db.get_generator(gen["id"])
assert current["listen_port"] == 15010 and current["name"] == "Novo", current
assert links() == [(other_port["id"],)], links()
assert mirror_name() == "Novo", mirror_name()
print("Modem válido (porta nova 15010): gerador, vínculo e espelho atualizados: OK")

# Q01 rev 73: corrida. O modem passa a "pending" ENTRE a validação e o vínculo (outro operador).
# Antes: 422, mas nome e porta ficavam gravados. Agora: 422 e o PATCH é desfeito.
racing = modem(15012, "approved_unlinked")
real_update = db.update_generator
calls = []


def update_then_modem_changes(*args, **kwargs):
    result = real_update(*args, **kwargs)
    if not calls:
        platform_store.update_field_device(racing["id"], {"status": "pending"}, "outro-operador")
    calls.append(args)
    return result


db.update_generator = update_then_modem_changes
try:
    generator_update(gen["id"], GeneratorUpdate(listenPort=15012, name="Corrida", modemId=racing["id"]), user=admin)
    raise AssertionError("vínculo aceito com o modem já pendente")
except HTTPException as exc:
    assert exc.status_code == 422, (exc.status_code, exc.detail)
finally:
    db.update_generator = real_update
current = db.get_generator(gen["id"])
assert current["name"] == "Novo" and current["listen_port"] == 15010, current
assert links() == [(other_port["id"],)], links()
assert mirror_name() == "Novo", mirror_name()
assert len(calls) == 2, calls  # o PATCH e a reversão
print("Corrida (modem vira pendente entre validação e vínculo): 422 e PATCH desfeito: OK")

# Reversão não sobrescreve quem alterou depois: só volta o que ainda é o valor deste PATCH.
racing2 = modem(15013, "approved_unlinked")
calls.clear()


def update_then_other_edits(*args, **kwargs):
    result = real_update(*args, **kwargs)
    if not calls:
        calls.append("x")
        real_update(gen["id"], {"name": "Outro Operador"}, actor="outro")
        platform_store.update_field_device(racing2["id"], {"status": "pending"}, "outro-operador")
    return result


db.update_generator = update_then_other_edits
try:
    generator_update(gen["id"], GeneratorUpdate(listenPort=15013, name="Minha", modemId=racing2["id"]), user=admin)
    raise AssertionError("vínculo aceito com o modem já pendente")
except HTTPException as exc:
    assert exc.status_code == 422, (exc.status_code, exc.detail)
finally:
    db.update_generator = real_update
current = db.get_generator(gen["id"])
assert current["listen_port"] == 15010 and current["name"] == "Outro Operador", current
print("Reversão preserva a alteração posterior de outro operador (nome) e desfaz a porta: OK")
print("RC Geradores PATCH de gerador com modem validado antes do update (FAB-0109 M9): OK")
