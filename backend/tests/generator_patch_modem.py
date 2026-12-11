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
assert len(calls) == 1, calls  # o PATCH; a reversão vai por db.revert_generator_fields (CAS)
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

# Q01 rev 74: edição concorrente do MESMO campo que chega entre a decisão da reversão e a sua
# escrita. Injeção determinística: depois que o vínculo é recusado, o 1º BEGIN IMMEDIATE (a escrita
# da compensação) é precedido pelo commit de outra conexão que muda o nome. Antes (ler, depois
# db.update_generator) o nome concorrente era sobrescrito pelo anterior; com o CAS no UPDATE fica.
import contextlib  # noqa: E402
import sqlite3  # noqa: E402

racing3 = modem(15014, "approved_unlinked")
armed = {"on": False, "fired": 0}
real_connect = db.connect
real_link = platform_store.link_modem_to_generator


class _HookedConnection:
    def __init__(self, conn):
        self._conn = conn

    def __getattr__(self, name):
        return getattr(self._conn, name)

    def execute(self, sql, *args):
        if armed["on"] and str(sql).strip().upper().startswith("BEGIN IMMEDIATE"):
            armed["on"] = False
            armed["fired"] += 1
            other = sqlite3.connect(os.environ["RC_DB_FILE"], timeout=15)
            other.execute("UPDATE generators SET name='Na Janela' WHERE id=?", (gen["id"],))
            other.commit()
            other.close()
        return self._conn.execute(sql, *args)


@contextlib.contextmanager
def hooked_connect():
    with real_connect() as conn:
        yield _HookedConnection(conn)


def link_then_arm(*args, **kwargs):
    try:
        return real_link(*args, **kwargs)
    except ValueError:
        armed["on"] = True
        raise


def update_then_pending(*args, **kwargs):
    result = real_update(*args, **kwargs)
    platform_store.update_field_device(racing3["id"], {"status": "pending"}, "outro-operador")
    return result


db.update_generator = update_then_pending
db.connect = hooked_connect
platform_store.link_modem_to_generator = link_then_arm
try:
    generator_update(gen["id"], GeneratorUpdate(listenPort=15014, name="Minha 3", modemId=racing3["id"]), user=admin)
    raise AssertionError("vínculo aceito com o modem já pendente")
except HTTPException as exc:
    assert exc.status_code == 422, (exc.status_code, exc.detail)
finally:
    db.update_generator, db.connect, platform_store.link_modem_to_generator = real_update, real_connect, real_link
assert armed["fired"] == 1, armed
current = db.get_generator(gen["id"])
assert current["name"] == "Na Janela", current  # edição concorrente preservada
assert current["listen_port"] == 15010, current  # porta deste PATCH desfeita
print("Edição concorrente do mesmo campo entre decisão e escrita da reversão: preservada (CAS); porta desfeita: OK")

# Q01 rev 77: sync concorrente do espelho v3 logo depois do PATCH gravado (vê porta/nome
# temporários). Depois do 422 o espelho tem de refletir o banco restaurado, não o temporário.
def mirror_port():
    with db.connect() as conn:
        row = conn.execute("SELECT listen_port FROM controller_connections WHERE id=?", (f"conn-{gen['id']}",)).fetchone()
    return row and int(row[0])


racing4 = modem(15015, "approved_unlinked")
domain_store.sync_legacy_generators()
db_before = db.get_generator(gen["id"])
assert mirror_name() == db_before["name"] and mirror_port() == db_before["listen_port"], (mirror_name(), mirror_port())
seen = {}


def update_sync_then_pending(*args, **kwargs):
    result = real_update(*args, **kwargs)
    domain_store.sync_legacy_generators()  # outro request sincroniza o espelho agora
    seen["name"], seen["port"] = mirror_name(), mirror_port()
    platform_store.update_field_device(racing4["id"], {"status": "pending"}, "outro-operador")
    return result


db.update_generator = update_sync_then_pending
try:
    generator_update(gen["id"], GeneratorUpdate(listenPort=15015, name="Temporario", modemId=racing4["id"]), user=admin)
    raise AssertionError("vínculo aceito com o modem já pendente")
except HTTPException as exc:
    assert exc.status_code == 422, (exc.status_code, exc.detail)
finally:
    db.update_generator = real_update
assert seen == {"name": "Temporario", "port": 15015}, seen  # o sync concorrente viu o temporário
current = db.get_generator(gen["id"])
assert current["name"] == db_before["name"] and current["listen_port"] == db_before["listen_port"], current
assert mirror_name() == current["name"] and mirror_port() == current["listen_port"], (mirror_name(), mirror_port(), current)
print("Sync concorrente viu o estado temporário; após o 422 o espelho v3 reflete o banco restaurado: OK")

# Q01 rev 78: espelho deste gerador falha na ressincronização (o sincronizador pula e só registra
# em LAST_SYNC_SKIPPED). A rota não pode responder 422 como se estivesse tudo coerente: 500.
racing5 = modem(15016, "approved_unlinked")
real_sync_one = domain_store._sync_one_generator
fail_mirror = {"on": False}


def sync_one_maybe_fail(conn, generator, now):
    if fail_mirror["on"] and generator.get("id") == gen["id"]:
        raise ValueError("espelho sintético indisponível")
    return real_sync_one(conn, generator, now)


def update_then_pending_fail_mirror(*args, **kwargs):
    result = real_update(*args, **kwargs)
    platform_store.update_field_device(racing5["id"], {"status": "pending"}, "outro-operador")
    fail_mirror["on"] = True
    return result


db.update_generator = update_then_pending_fail_mirror
domain_store._sync_one_generator = sync_one_maybe_fail
try:
    generator_update(gen["id"], GeneratorUpdate(listenPort=15016, name="Sem Espelho", modemId=racing5["id"]), user=admin)
    raise AssertionError("vínculo aceito com o modem já pendente")
except HTTPException as exc:
    assert exc.status_code == 500, (exc.status_code, exc.detail)
    assert "espelho v3 não foi ressincronizado" in exc.detail and "espelho sintético indisponível" in exc.detail, exc.detail
finally:
    db.update_generator, domain_store._sync_one_generator = real_update, real_sync_one
assert any(item["generatorId"] == gen["id"] for item in domain_store.LAST_SYNC_SKIPPED), domain_store.LAST_SYNC_SKIPPED
assert db.get_generator(gen["id"])["listen_port"] != 15016  # banco desfeito mesmo assim
domain_store.sync_legacy_generators()
print("Espelho do gerador pulado na ressincronização: 500 explícito (não 422), banco desfeito: OK")
print("RC Geradores PATCH de gerador com modem validado antes do update (FAB-0109 M9): OK")
