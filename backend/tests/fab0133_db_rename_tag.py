"""FAB-0133: db.rename_generator_tag troca a tag do gerador e do asset espelho numa só transação.

  1) renomear: só tag/updated_at mudam (gerador e asset); auditoria com antes/depois/motivo;
     eventos, alarmes e demais históricos seguem ligados pelo generator_id;
  2) recusas sem gravar nada: tag ocupada em geradores e em assets (sem diferenciar caixa), tag
     igual ao id de outro gerador, tag atual diferente da esperada, tag vazia/longa/igual,
     gerador inexistente, espelho ausente, operação de ciclo de vida ativa, e tag antiga OU nova
     citada em token de API ativo ou regra de automação (a permissão seguiria a tag);
  3) falha no meio (no asset e na auditoria): nada muda;
  4) desfazer é a mesma operação no sentido inverso; a tag liberada volta a ficar livre.
"""

import json
import os
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-rename-", ignore_cleanup_errors=True)
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "rename.db")
os.environ["RC_RAPID_BINDINGS_FILE"] = str(Path(tmp.name) / "bindings.json")

from app import db, domain_store, ops_store, platform_store  # noqa: E402

db.init_db()
ops_store.init_ops_db()
platform_store.init_platform_db()
domain_store.init_domain_db()


def make(tag, port, name=None):
    g = db.create_generator({
        "tag": tag, "name": name, "site": "Ensaio", "controller_type": "COMAP",
        "controller_model": "InteliGen NT", "transport": "modbus_tcp_direct",
        "host": f"192.0.2.{port - 500}", "listen_port": port, "modbus_unit": 1,
        "rapid_device_num": port,
    }, actor="test")
    domain_store.sync_legacy_generators()
    return g


g129 = make("G-129", 601, "G-257 JOGO")
other = make("G-300", 602)
domain_store.create_asset({"tag": "AVULSO-1", "name": "Avulso", "kind": "genset", "site": "Ensaio"}, "test")
gid = g129["id"]


def execute(sql, params=()):
    with db.connect() as conn:
        conn.execute(sql, params)


def dump():
    """Todas as linhas de todas as tabelas: prova de "nada mudou"."""
    with db.connect() as conn:
        tables = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
        return {t: sorted(repr(tuple(r)) for r in conn.execute(f'SELECT * FROM "{t}"')) for t in tables}


def mirror():
    with db.connect() as conn:
        return dict(conn.execute("SELECT * FROM assets WHERE legacy_generator_id=?", (gid,)).fetchone())


def refused(exc_type, text, *args, **kwargs):
    before = dump()
    try:
        db.rename_generator_tag(*args, **kwargs)
    except exc_type as exc:
        assert text in str(exc), (text, str(exc))
    else:
        raise AssertionError(f"deveria recusar: {text}")
    assert dump() == before, f"recusa gravou algo: {text}"


# 0) ensaio: mesmas recusas e mesmo resultado, sem gravar
before_dry = dump()
assert db.rename_generator_tag(gid, "G-129", "G-257", reason="ensaio", dry_run=True)["tag"] == "G-257"
assert dump() == before_dry, "o ensaio gravou algo"
refused(db.GeneratorTagConflictError, "gerador", gid, "G-129", "G-300", reason="ensaio", dry_run=True)
print("0) ensaio (dry_run): valida de verdade e não grava: OK")

# 1) renomear
gen_before, asset_before = db.get_generator(gid), mirror()
history_before = dump()["events"]
renamed = db.rename_generator_tag(gid, "g-129", " g-257 ", actor="paulo", reason="numero real da maquina")
assert renamed["tag"] == "G-257" and renamed["id"] == gid
drop = lambda row: {k: v for k, v in row.items() if k not in {"tag", "updated_at"}}  # noqa: E731
assert drop(renamed) == drop(gen_before), "outro campo do gerador mudou"
assert mirror()["tag"] == "G-257" and drop(mirror()) == drop(asset_before), "outro campo do asset mudou"
assert dump()["events"] == history_before, "histórico alterado"
audit = db.list_audit(1)[0]
assert (audit["actor"], audit["action"], audit["entity_type"], audit["entity_id"]) == (
    "paulo", "rename_tag", "generator", gid), audit
assert json.loads(audit["detail"]) == {
    "antes": "G-129", "depois": "G-257", "motivo": "numero real da maquina", "asset": mirror()["id"]}, audit
domain_store.sync_legacy_generators(require_generator_id=gid)
assert mirror()["tag"] == "G-257", "o sync seguinte desfez a troca no asset"
print("1) renomear: gerador e asset juntos, só a tag muda, histórico e auditoria: OK")

# 2) recusas
conflict, invalid = db.GeneratorTagConflictError, db.GeneratorRenameError
refused(conflict, "gerador", gid, "G-257", "g-300", reason="ensaio")
refused(conflict, "asset", gid, "G-257", "avulso-1", reason="ensaio")
refused(conflict, "gerador", gid, "G-257", other["id"], reason="ensaio")
refused(invalid, "G-129", gid, "G-129", "G-400", reason="ensaio")
refused(invalid, "vazia", gid, "G-257", "  ", reason="ensaio")
refused(invalid, "32", gid, "G-257", "X" * 33, reason="ensaio")
refused(invalid, "já é", gid, "G-257", "g-257", reason="ensaio")
refused(invalid, "motivo", gid, "G-257", "G-400", reason=" ")
refused(LookupError, "não encontrado", "gen-nao-existe", "G-257", "G-400", reason="ensaio")
refused(LookupError, "não encontrado", "G-257", "G-257", "G-400", reason="ensaio")  # só por id
for status in ("queued", "running"):
    execute("INSERT INTO lifecycle_operations(id,generator_id,kind,status,created_at,updated_at) "
            "VALUES ('op1',?,'provision',?,1,1)", (gid, status))
    refused(conflict, "op1", gid, "G-257", "G-400", reason="ensaio")
    execute("DELETE FROM lifecycle_operations")
for cited in ("g-257", "g-400"):
    _raw, token = platform_store.create_api_token("ensaio", ["ops.read"], 10, None, [cited], [])
    refused(conflict, "token", gid, "G-257", "G-400", reason="ensaio")
    platform_store.revoke_api_token(token["id"])
    for trigger in (f"generator_offline:{cited}", json.dumps({"type": "generator_offline", "tag": cited})):
        execute("INSERT INTO automation_rules(id,name,trigger_text,action_text,created_at,updated_at) "
                "VALUES ('r1','Regra',?,'notify:webhook',1,1)", (trigger,))
        refused(conflict, "regra", gid, "G-257", "G-400", reason="ensaio")
        execute("DELETE FROM automation_rules")
# Tag que só contém a outra (G-2570) não bloqueia: a comparação é pela tag inteira.
execute("INSERT INTO automation_rules(id,name,trigger_text,action_text,created_at,updated_at) "
        "VALUES ('r2','Regra','generator_offline:G-2570','notify:webhook',1,1)")
execute("UPDATE assets SET legacy_generator_id=NULL, tag='SOLTO' WHERE legacy_generator_id=?", (gid,))
refused(invalid, "espelho", gid, "G-257", "G-400", reason="ensaio")
execute("UPDATE assets SET legacy_generator_id=?, tag='G-257' WHERE tag='SOLTO'", (gid,))
print("2) tag ocupada, tag atual divergente, operação ativa, token/regra pela tag: recusa sem gravar: OK")

# 3) falha no meio da transação: no asset (depois do gerador) e na auditoria (depois dos dois)
for where in ("UPDATE ON assets", "INSERT ON audit_log"):
    execute(f"CREATE TRIGGER falha BEFORE {where} BEGIN SELECT RAISE(ABORT,'falha sintetica'); END")
    refused(Exception, "falha sintetica", gid, "G-257", "G-400", reason="ensaio")
    execute("DROP TRIGGER falha")
print("3) falha no meio: gerador, asset e auditoria intactos: OK")

# 4) desfazer
undone = db.rename_generator_tag(gid, "G-257", "G-129", actor="paulo", reason="desfazer")
assert undone["tag"] == "G-129" and mirror()["tag"] == "G-129" and drop(undone) == drop(gen_before)
make("G-257", 603)  # a tag liberada pode ser usada por outra máquina
print("4) desfazer pela mesma operação; tag liberada: OK")
print("RC Geradores renomear tag no banco (FAB-0133): OK")
