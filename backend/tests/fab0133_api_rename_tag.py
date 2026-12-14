"""FAB-0133: POST /api/generators/{id}/rename-tag e ``app.cli generator rename-tag``.

  1) API: sem sessão 401; cadastro, operador e visualizacao 403; sem a confirmação exata 422; tag ocupada
     409; gerador inexistente 404; nada gravado em nenhum desses casos;
  2) tag antiga ou nova numa allowlist de comando do ambiente (RC_*_ALLOWLIST): 409, senão a troca
     daria ou tiraria permissão de comando;
  3) admin renomeia: só a tag muda; o serviço privilegiado do Rapid não é chamado; lifecycle segue
     consistente com o binding ainda dizendo G-129; o PATCH de tag continua recusado;
  4) reconfiguração futura funciona com a tag nova na confirmação e recusa a antiga;
  5) CLI: dry-run é o padrão e não grava; --confirm exige --reason; renomear e desfazer.
"""

import asyncio
import io
import json
import os
import sys
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-rename-api-", ignore_cleanup_errors=True)
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "rename.db")
BINDINGS = Path(tmp.name) / "bindings.json"
os.environ["RC_RAPID_BINDINGS"] = str(BINDINGS)
os.environ["RC_RAPID_BINDINGS_FILE"] = str(BINDINGS)
for key in [k for k in os.environ if k.endswith("_ALLOWLIST")]:
    os.environ.pop(key)

from fastapi.testclient import TestClient  # noqa: E402

from app import cli, db, domain_routes, domain_store  # noqa: E402
from app.auth import current_user  # noqa: E402
from app.main import app  # noqa: E402

ROLE = {"role": None}


def as_role(role):
    ROLE["role"] = role
    if role is None:
        app.dependency_overrides.pop(current_user, None)
    else:
        app.dependency_overrides[current_user] = lambda: {
            "id": f"u-{role}", "email": f"{role}@ensaio", "name": role, "role": role}


privileged = []


async def fake_privileged(generator_id, operation):
    privileged.append(operation)
    items = [i for i in domain_routes.load_bindings() if i["generator_id"] != generator_id]
    if operation == "provision":
        items.append({**binding, "listen_port": db.get_generator(generator_id)["listen_port"],
                      "tag": db.get_generator(generator_id)["tag"]})
    STATE["bindings"] = items
    return {"ok": True}


def dump():
    with db.connect() as conn:
        return {t: sorted(repr(tuple(r)) for r in conn.execute(f"SELECT * FROM {t}"))
                for t in ("generators", "assets", "audit_log", "events", "controller_connections")}


with TestClient(app) as client:
    gen = db.create_generator({
        "tag": "G-129", "name": "G-257 JOGO", "site": "Ensaio", "controller_type": "COMAP",
        "controller_model": "InteliGen NT", "transport": "modbus_tcp_direct", "host": "192.0.2.129",
        "listen_port": 502, "modbus_unit": 1, "rapid_device_num": 208}, actor="test")
    db.create_generator({
        "tag": "G-300", "site": "Ensaio", "controller_type": "COMAP", "controller_model": "InteliGen NT",
        "transport": "modbus_tcp_direct", "host": "192.0.2.130", "listen_port": 502, "modbus_unit": 1}, actor="test")
    domain_store.sync_legacy_generators()
    gid = gen["id"]
    binding = {"generator_id": gid, "tag": "G-129", "controller_type": "COMAP", "controller_model": "InteliGen NT",
               "transport": "modbus_tcp_direct", "host": "192.0.2.129", "listen_port": 502, "modbus_unit": 1,
               "rapid_line_num": 104, "rapid_device_num": 208, "status": "production", "channels": {}}
    STATE = {"bindings": [binding]}
    domain_routes.load_bindings = lambda: STATE["bindings"]
    domain_routes._privileged_operation = fake_privileged

    url = f"/api/generators/{gid}/rename-tag"
    body = {"currentTag": "G-129", "newTag": "G-257", "reason": "numero real",
            "confirmation": "RENOMEAR G-129 PARA G-257"}

    def refused(code, text="", path=url, **patch):
        before = dump()
        response = client.post(path, json={**body, **patch})
        assert response.status_code == code, (code, response.status_code, response.text)
        assert text in response.text, (text, response.text)
        assert dump() == before, "recusa gravou algo"

    # 1) permissão, confirmação, conflito
    as_role(None)
    refused(401)
    for role in ("cadastro", "operador", "visualizacao"):
        as_role(role)
        refused(403)
    as_role("administrador")
    refused(422, "RENOMEAR G-129 PARA G-257", confirmation="SIM")
    refused(422, reason="")
    refused(409, "G-300", newTag="G-300", confirmation="RENOMEAR G-129 PARA G-300")
    refused(409, "G-129", currentTag="G-777", confirmation="RENOMEAR G-777 PARA G-257")
    refused(404, path="/api/generators/gen-nao-existe/rename-tag")
    print("1) só admin, confirmação exata, conflito 409, nada gravado: OK")

    # 2) allowlist de comando do ambiente citando qualquer uma das duas tags
    for name, value in (("RC_IG4_PROD_ALLOWLIST", "g-257"), ("RC_DSE_LAB_ALLOWLIST", "x, G-129")):
        os.environ[name] = value
        refused(409, name)
        os.environ.pop(name)
    os.environ["RC_IG4_PROD_ALLOWLIST"] = gid  # pelo id a permissão não muda: não bloqueia
    print("2) tag em allowlist de comando do ambiente: recusa sem gravar: OK")

    # 3) renomear
    before = db.get_generator(gid)
    response = client.post(url, json=body)
    assert response.status_code == 200, response.text
    os.environ.pop("RC_IG4_PROD_ALLOWLIST")
    after = db.get_generator(gid)
    assert after["tag"] == "G-257" and {k for k in after if after[k] != before[k]} <= {"tag", "updated_at"}
    assert privileged == [] and STATE["bindings"] == [binding], privileged
    audit = next(a for a in db.list_audit(5) if a["action"] == "rename_tag")
    assert audit["actor"] == "administrador@ensaio" and json.loads(audit["detail"])["antes"] == "G-129", audit
    life = client.get(f"/api/generators/{gid}/lifecycle").json()
    assert life["tag"] == "G-257" and life["provisioned"] is True and life["industrialStateConsistent"] is True, life
    assert client.patch(f"/api/generators/{gid}", json={"tag": "G-900"}).status_code == 409
    print("3) admin renomeia: só a tag, Rapid não chamado, lifecycle consistente, PATCH segue recusado: OK")

    # 4) reconfiguração futura com a tag nova
    move = {"transport": "modbus_tcp_direct", "ip": "192.0.2.129", "listenPort": 503, "modbusUnit": 1}
    old = client.post(f"/api/generators/{gid}/reconfigure", json={**move, "confirmation": "RECONFIGURAR G-129"})
    assert old.status_code == 422, old.text
    done = asyncio.run(domain_routes.execute_lifecycle_operation({
        "kind": "reconfigure", "generatorId": gid, "actor": "adm", "actorRole": "administrador",
        "payload": {**move, "confirmation": "RECONFIGURAR G-257"}}))
    assert done["changed"] is True and privileged == ["deprovision", "provision"], (done, privileged)
    assert db.get_generator(gid)["tag"] == "G-257" and STATE["bindings"][0]["tag"] == "G-257"
    print("4) reconfiguração futura funciona com a tag nova: OK")


def run(*argv):
    out, err, real = io.StringIO(), io.StringIO(), sys.stderr
    sys.stderr = err
    try:
        code = cli.run(list(argv), requester="paulo", out=out)
    finally:
        sys.stderr = real
    return code, out.getvalue(), err.getvalue()


# 5) CLI
undo = ("generator", "rename-tag", "--id", gid, "--from", "G-257", "--to", "G-129")
before = dump()
code, out, _ = run(*undo)
assert code == 0 and json.loads(out)["mode"] == "dry-run" and dump() == before, out
assert run(*undo, "--confirm")[0] == cli.EXIT_USAGE and dump() == before
code, _, err = run(*undo[:-1], "G-300", "--confirm", "--reason", "ensaio")
assert code == cli.EXIT_INVALID and "G-300" in err and dump() == before, err
code, _, err = run("generator", "rename-tag", "--id", "G-257", "--from", "G-257", "--to", "G-129")
assert code == cli.EXIT_INVALID and "id" in err, err  # alvo só pelo id, nunca pela tag
code, out, _ = run(*undo, "--confirm", "--reason", "desfazer ensaio")
assert code == 0 and db.get_generator(gid)["tag"] == "G-129", out
assert db.list_audit(1)[0]["actor"] == "cli:paulo"
code, out, _ = run("generator", "rename-tag", "--id", gid, "--from", "G-129", "--to", "G-257",
                   "--confirm", "--reason", "numero real")
assert code == 0 and db.get_generator(gid)["tag"] == "G-257", out
print("5) CLI: dry-run não grava, --confirm exige motivo, renomear e desfazer: OK")
print("RC Geradores renomear tag API e CLI (FAB-0133): OK")
