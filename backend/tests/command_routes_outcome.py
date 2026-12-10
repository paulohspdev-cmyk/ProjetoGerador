"""RCG-07 FAB-0089 (Q01 B3 / E01 N08): rotas de comando nunca transformam pós-envio em "falhou".

Antes: (1) falha ao gravar a auditoria DEPOIS do comando confirmado -> exceção -> HTTP 500 e o
operador repetia; (2) commandState "indeterminate" (bridge nova, accepted=false) -> 409
"Controlador recusou" e o operador repetia.
"""

import asyncio
import os
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-command-routes-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "routes.db")

from fastapi import HTTPException  # noqa: E402

from app import command_outcome, db, extra_routes, main  # noqa: E402
from app.schemas import CommandRequest  # noqa: E402

db.init_db()
generator = db.create_generator({
    "tag": "GEN200", "name": "Gerador 200", "site": "LAB", "enabled": True,
    "controller_type": "COMAP", "controller_model": "InteliGen 200", "transport": "reverse_tcp",
    "listen_port": 15001, "modbus_unit": 1, "rapid_device_num": 200,
})
user = {"id": "u1", "email": "operador@example.invalid"}
token = {"id": "tok1", "remote_ip": "203.0.113.9", "allowed_generators": [generator["id"]]}
extra_routes._token_allows_generator = lambda tok, gen: True
extra_routes.scope = lambda tok, required: None
replies = {"result": None, "error": None}
sends = []


async def fake_send(gen, action):
    sends.append(action)
    if replies["error"]:
        raise replies["error"]
    return dict(replies["result"])


main.send_homologated_command = fake_send
extra_routes.send_homologated_command = fake_send
audits = []
audit_ok = {"value": True}


def fake_add_audit(*args):
    if not audit_ok["value"]:
        raise RuntimeError("database is locked")
    audits.append(args)


db.add_audit = fake_add_audit


def ui(result=None, error=None):
    replies.update(result=result, error=error)
    return asyncio.run(main.generator_command(generator["id"], "start", CommandRequest(confirmation="START"), user))


def external(result=None, error=None):
    replies.update(result=result, error=error)
    return asyncio.run(extra_routes.external_command(generator["id"], "start", "START", token))


confirmed = {"ok": True, "accepted": True, "feedback_confirmed": True, "commandState": "confirmed",
             "state": "confirmed", "reason": "confirmado"}
indeterminate = {"ok": False, "accepted": False, "commandState": "indeterminate", "state": "in_progress",
                 "error": "resultado indeterminado após a escrita", "resendBlocked": True}
expired = {"ok": False, "accepted": True, "feedback_confirmed": False, "commandState": "expired",
           "state": "in_progress", "reason": "sem feedback"}
rejected = {"ok": False, "accepted": False, "commandState": "rejected", "state": "rejected",
            "error": "reenvio bloqueado"}

for route_name, route in (("UI", ui), ("token", external)):
    # 1) Confirmado + auditoria quebrada: 200, estado mantido, auditPersisted=false.
    audit_ok["value"] = False
    r = route(confirmed)
    assert r["commandState"] == "confirmed" and r["auditPersisted"] is False, r
    audit_ok["value"] = True

    # 2) Indeterminado e expirado: 200 com "não repita" (state in_progress), auditados.
    for reply in (indeterminate, expired):
        audits.clear()
        r = route(reply)
        assert r["commandState"] == reply["commandState"] and r["state"] == "in_progress", r
        assert r["auditPersisted"] is True and len(audits) == 1
        assert f"commandState={reply['commandState']}" in audits[0][4], audits

    # 3) Rejeitado: 409, auditado; com auditoria quebrada continua 409 (não 500).
    for broken in (False, True):
        audit_ok["value"] = not broken
        try:
            route(rejected)
            raise AssertionError("rejected deve responder 409")
        except HTTPException as exc:
            assert exc.status_code == 409, exc
    audit_ok["value"] = True

    # 4) Recusa antes do envio com auditoria quebrada: 409, não 500.
    audit_ok["value"] = False
    try:
        route(error=ValueError("Controle bloqueado: capability"))
        raise AssertionError("ValueError deve responder 409")
    except HTTPException as exc:
        assert exc.status_code == 409, exc
    audit_ok["value"] = True
    print(f"Rota {route_name}: confirmado com auditoria quebrada=200; indeterminate/expired=200 "
          "'não repita'; só rejected=409; auditoria nunca vira 500: OK")

# 5) Resposta antiga sem commandState: aceito sem feedback não é recusa.
assert command_outcome.command_state_of({"accepted": True, "feedback_confirmed": False}) == "expired"
assert command_outcome.command_state_of({"state": "in_progress", "accepted": True}) == "sent"
assert command_outcome.command_state_of({"accepted": False}) == "rejected"
# 6) Uma chamada = um envio (sem repetição automática).
assert len(sends) == 2 * (1 + 2 + 2 + 1), len(sends)
print("Resposta sem commandState classificada; 1 envio por chamada: OK")
print("RC Geradores rotas de comando sem 'falhou' pós-envio (FAB-0089 B3/N08): OK")
