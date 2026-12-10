"""RCG-07 FAB-0089 (Q01 B3 / E01 N08): rotas de comando nunca transformam pós-envio em "falhou".

Antes: (1) falha ao gravar a auditoria DEPOIS do comando -> exceção -> HTTP 500; (2) commandState
"indeterminate" (accepted=false) -> 409 "Controlador recusou"; (3) revisão Q01 05: erro de
leitura depois do despacho (linha de resposta acima do limite) -> 409 + auditoria "failed".
Em todos o operador repetia um comando que pode ter sido executado.
"""

import asyncio
import os
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-command-routes-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "routes.db")

from fastapi import HTTPException  # noqa: E402

from app import command_outcome, control, db, extra_routes, main  # noqa: E402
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
real_send = control.send_homologated_command


async def fake_send(gen, action):
    sends.append(action)
    if replies["error"]:
        raise replies["error"]
    return dict(replies["result"])


audits = []
audit_ok = {"value": True}


def fake_add_audit(*args):
    if not audit_ok["value"]:
        raise RuntimeError("database is locked")
    audits.append(args)


db.add_audit = fake_add_audit


def use_send(function):
    main.send_homologated_command = function
    extra_routes.send_homologated_command = function


use_send(fake_send)


def ui(result=None, error=None):
    replies.update(result=result, error=error)
    return asyncio.run(main.generator_command(generator["id"], "start", CommandRequest(confirmation="START"), user))


def external(result=None, error=None):
    replies.update(result=result, error=error)
    return asyncio.run(extra_routes.external_command(generator["id"], "start", "START", token))


def expect_409(call):
    try:
        call()
    except HTTPException as exc:
        assert exc.status_code == 409, exc
        return
    raise AssertionError("esperado 409")


confirmed = {"ok": True, "accepted": True, "feedback_confirmed": True, "commandState": "confirmed",
             "state": "confirmed", "reason": "confirmado"}
indeterminate = {"ok": False, "accepted": False, "commandState": "indeterminate", "state": "in_progress",
                 "error": "resultado indeterminado após a escrita", "resendBlocked": True}
expired = {"ok": False, "accepted": True, "feedback_confirmed": False, "commandState": "expired",
           "state": "in_progress", "reason": "sem feedback"}
rejected = {"ok": False, "accepted": False, "commandState": "rejected", "state": "rejected",
            "error": "reenvio bloqueado"}

for route_name, route in (("UI", ui), ("token", external)):
    # 1) Confirmado com auditoria gravada: sucesso.
    r = route(confirmed)
    assert r["commandState"] == "confirmed" and r["auditPersisted"] is True, r

    # 2) Auditoria pós-envio quebrada: indeterminado + alerta, estado original preservado, 200.
    audit_ok["value"] = False
    r = route(confirmed)
    assert r["commandState"] == "indeterminate" and r["bridgeCommandState"] == "confirmed", r
    assert r["state"] == "in_progress" and r["auditPersisted"] is False and "ALERTA" in r["reason"], r
    audit_ok["value"] = True

    # 3) Indeterminado e expirado: 200 com "não repita", auditados com o commandState.
    for reply in (indeterminate, expired):
        audits.clear()
        r = route(reply)
        assert r["commandState"] == reply["commandState"] and r["state"] == "in_progress", r
        assert len(audits) == 1 and f"commandState={reply['commandState']}" in audits[0][4], audits

    # 4) Rejeitado pela bridge: 409, com ou sem auditoria (nada escrito).
    for broken in (False, True):
        audit_ok["value"] = not broken
        expect_409(lambda: route(rejected))
    audit_ok["value"] = True

    # 5) Recusa pré-envio (gate ou nenhum byte saiu): 409, mesmo com auditoria quebrada.
    for error in (ValueError("Controle bloqueado: capability"),
                  control.CommandNotSentError("Socket ausente; comando não enviado")):
        for broken in (False, True):
            audit_ok["value"] = not broken
            expect_409(lambda: route(error=error))
    audit_ok["value"] = True

    # 6) Qualquer outra exceção do despacho: indeterminado (200), nunca 409/502.
    for error in (RuntimeError("falha inesperada"), ConnectionResetError("reset"), TimeoutError()):
        audits.clear()
        r = route(error=error)
        assert r["commandState"] == "indeterminate" and r["state"] == "in_progress", (error, r)
        assert audits and audits[0][1] == "command_start_indeterminate", audits
    print(f"Rota {route_name}: auditoria pós-envio quebrada = indeterminate + alerta (200); só "
          "rejected/pré-envio = 409; exceção do despacho = indeterminate: OK")

# 7) Contraprova Q01 05 com o transporte REAL da API: linha de resposta acima do limite depois do
# envio -> as duas rotas respondem 200 "não repita", nenhuma auditoria "failed".
control._validated_binding = lambda gen: {"status": "field_validated"}
control._validated_controller_firmware = lambda gen, pack: "fw"
socket_file = Path(tmp.name) / "control.sock"
socket_file.write_text("")
control.CONTROL_SOCKET = str(socket_file)
written = []


class Writer:
    def write(self, data):
        written.append(data)

    async def drain(self):
        pass

    def close(self):
        pass

    async def wait_closed(self):
        pass


bridge_reply = {"data": b"x" * 70000 + b"\n"}


async def long_line_bridge(path):
    reader = asyncio.StreamReader()
    reader.feed_data(bridge_reply["data"])
    reader.feed_eof()
    return reader, Writer()


control.asyncio.open_unix_connection = long_line_bridge
use_send(real_send)
for route in (ui, external):
    audits.clear()
    r = route()
    assert r["commandState"] == "sent" and r["state"] == "in_progress", r
    assert not any(a[1].endswith("_failed") for a in audits), audits
assert len(written) == 2
print("Transporte real, linha longa após o envio: 200 'não repita' nas duas rotas, sem 'failed': OK")

# Revisão Q01 09: resposta {} (e legada sem estado) depois do envio -> 200 indeterminado, nunca 409.
for data in (b"{}\n", b'{"ok": false, "accepted": false, "error": "bridge antiga"}\n'):
    bridge_reply["data"] = data
    for route in (ui, external):
        audits.clear()
        r = route()
        assert r["commandState"] == "indeterminate" and r["state"] == "in_progress", (data, r)
        assert not any(a[1].endswith("_failed") for a in audits), audits
bridge_reply["data"] = b'{"ok": false, "accepted": false, "state": "rejected", "error": "intertravamento"}\n'
for route in (ui, external):
    expect_409(route)
print("Transporte real, {} ou resposta legada sem estado: 200 indeterminado; 409 só com recusa "
      "explícita da bridge: OK")

# 8) Uma chamada = um envio (sem repetição automática).
assert len(sends) == 2 * (2 + 2 + 2 + 4 + 3), len(sends)
print("1 envio por chamada (sem repetição automática): OK")
print("RC Geradores rotas de comando sem 'falhou' pós-envio (FAB-0089 B3/N08): OK")
