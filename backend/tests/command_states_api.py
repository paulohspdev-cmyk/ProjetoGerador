"""RCG-07 FAB-0089 (Q01 B3 / E01 N08): estados explícitos do comando na API.

Antes: depois de o pedido ir para a bridge, conexão fechada sem resposta virava ConnectionError
e resposta ilegível virava ValueError (rota: 409 + auditoria "failed"); aceito sem feedback virava
state "failed". Em todos esses casos o comando pode ter sido executado e o operador repetia.
"""

import asyncio
import json
import os
import tempfile
import time
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-command-states-api-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "states.db")

from app import control  # noqa: E402

control._validated_binding = lambda generator: {"status": "field_validated"}
control._validated_controller_firmware = lambda generator, pack: "fw"
socket_file = Path(tmp.name) / "control.sock"
socket_file.write_text("")
control.CONTROL_SOCKET = str(socket_file)

IG200 = {
    "id": "gen-ig200", "tag": "GEN200", "enabled": True, "controller_type": "COMAP",
    "controller_model": "InteliGen 200", "transport": "reverse_tcp", "listen_port": 15001,
    "modbus_unit": 1, "rapid_device_num": 200,
}
sent_payloads = []
scenario = {"reply": b"", "drain_error": None, "connect_timeout": False, "refused": False}


class FakeWriter:
    def write(self, data):
        sent_payloads.append(json.loads(data.decode()))

    async def drain(self):
        if scenario["drain_error"]:
            raise scenario["drain_error"]

    def close(self):
        pass

    async def wait_closed(self):
        pass


async def fake_open_unix_connection(path):
    if scenario["connect_timeout"]:
        raise TimeoutError()
    if scenario["refused"]:
        raise ConnectionRefusedError(111, "Connection refused")
    reader = asyncio.StreamReader()
    if scenario["reply"]:
        reader.feed_data(scenario["reply"])
    reader.feed_eof()
    return reader, FakeWriter()


control.asyncio.open_unix_connection = fake_open_unix_connection


def run(reply=b"", drain_error=None, connect_timeout=False, refused=False) -> dict:
    scenario.update(reply=reply, drain_error=drain_error, connect_timeout=connect_timeout, refused=refused)
    return asyncio.run(control.send_homologated_command(IG200, "start"))


def bridge_reply(**fields) -> bytes:
    return (json.dumps(fields) + "\n").encode()


# 1) Bridge fecha a conexão sem responder DEPOIS do envio: enviado, não "falhou".
r = run(reply=b"")
assert r["commandState"] == "sent" and r["state"] == "in_progress" and r["ok"] is False, r
print("Bridge fecha sem resposta após o envio: commandState=sent, UI 'não repita': OK")

# 2) Resposta ilegível depois do envio.
r = run(reply=b"\x00garbage\n")
assert r["commandState"] == "sent" and r["state"] == "in_progress", r
print("Resposta ilegível após o envio: commandState=sent: OK")

# 3) Conexão cai durante o envio.
r = run(drain_error=ConnectionResetError("reset"))
assert r["commandState"] == "sent" and r["state"] == "in_progress", r
print("Conexão cai durante o envio: commandState=sent: OK")

# 4) Bridge não aceitou a conexão: nada enviado, erro (rejeição antes do envio).
try:
    run(connect_timeout=True)
    raise AssertionError("conexão recusada deveria falhar")
except TimeoutError as exc:
    assert "não enviado" in str(exc)
print("Conexão não aceita: comando não enviado, erro explícito: OK")

# 5) Bridge antiga: aceito sem feedback -> expired (antes: state 'failed').
r = run(reply=bridge_reply(ok=False, accepted=True, feedback_confirmed=False, reason="sem rpm"))
assert r["commandState"] == "expired" and r["state"] == "in_progress", r
print("Aceito sem feedback: commandState=expired, nunca 'failed': OK")

# 6) Bridge nova: indeterminado e rejeitado com bloqueio.
r = run(reply=bridge_reply(ok=False, accepted=False, state="indeterminate", written=True,
                           stages=["requested", "authorized", "sent"], resendBlocked=True,
                           error="resultado indeterminado após a escrita"))
assert r["commandState"] == "indeterminate" and r["state"] == "in_progress" and r["resendBlocked"], r
assert r["stages"] == ["requested", "authorized", "sent"], r
r = run(reply=bridge_reply(ok=False, accepted=False, state="rejected", resendBlocked=True,
                           error="reenvio bloqueado"))
assert r["commandState"] == "rejected" and r["state"] == "rejected", r
print("Bridge nova: indeterminate -> 'não repita'; bloqueio de reenvio -> rejected: OK")

# 7) Confirmado: estágios completos.
r = run(reply=bridge_reply(ok=True, accepted=True, feedback_confirmed=True, state="confirmed",
                           stages=["requested", "authorized", "sent", "protocol_accepted",
                                   "feedback_confirmed"]))
assert r["commandState"] == "confirmed" and r["state"] == "confirmed" and r["ok"] is True, r
assert r["stages"] == list(control.COMMAND_STAGES), r
print("Confirmado: requested -> ... -> feedback_confirmed: OK")

# 8) O pedido leva prazo; nenhuma repetição automática (1 envio por chamada).
assert all(0 < p["deadline"] - time.time() <= control.COMMAND_REQUEST_TTL_SECONDS for p in sent_payloads[-1:])
calls_before = len(sent_payloads)
run(reply=b"")
assert len(sent_payloads) == calls_before + 1
print("Pedido com deadline e 1 envio por chamada (sem repetição automática): OK")

# 9) Revisão Q01 05: linha de resposta acima do limite do StreamReader DEPOIS do envio.
before = len(sent_payloads)
r = run(reply=b"x" * 70000 + b"\n")
assert r["commandState"] == "sent" and r["state"] == "in_progress" and len(sent_payloads) == before + 1, r
print("Linha de resposta acima do limite após o envio: commandState=sent (não escapa como erro): OK")

# 10) Conexão recusada: não enviado (erro que a rota trata como recusa pré-envio).
before = len(sent_payloads)
try:
    run(refused=True)
    raise AssertionError("conexão recusada deveria falhar")
except control.CommandNotSentError as exc:
    assert "não enviado" in str(exc) and isinstance(exc, ConnectionError) and isinstance(exc, TimeoutError)
assert len(sent_payloads) == before
print("Conexão recusada: CommandNotSentError, nada enviado: OK")

# 11) Sucesso só com aceite E feedback; estado explícito incoerente nunca vira sucesso.
classify = control.classify_command_result
assert classify({"state": "confirmed", "accepted": False, "feedback_confirmed": False}) == "indeterminate"
assert classify({"state": "confirmed", "accepted": True, "feedback_confirmed": False}) == "expired"
assert classify({"state": "confirmed", "accepted": True, "feedback_confirmed": "true"}) == "expired"
assert classify({"state": "confirmed", "accepted": True, "feedback_confirmed": True}) == "confirmed"
assert classify({"state": "valor-novo", "accepted": False}) == "indeterminate"
assert classify({"accepted": False}) == "indeterminate"  # sem recusa explícita (revisão Q01 09)
assert classify({"state": "rejected", "accepted": False}) == "rejected"
assert classify({}) == "indeterminate"
r = run(reply=bridge_reply(ok=True, state="confirmed", accepted=False, feedback_confirmed=False))
assert r["commandState"] == "indeterminate" and r["ok"] is False and r["state"] == "in_progress", r
print("'confirmed' sem aceite/feedback = indeterminate/expired; estado desconhecido = indeterminate: OK")

# 12) Revisão Q01 09: resposta vazia/sem estado depois do envio nunca é recusa.
for reply in (b"{}\n", b"null\n", b"[]\n", bridge_reply(ok=False, accepted=False, error="bridge antiga")):
    r = run(reply=reply)
    assert r["commandState"] in ("indeterminate", "sent") and r["state"] == "in_progress", (reply, r)
r = run(reply=bridge_reply(ok=False, accepted=False, state="rejected", error="intertravamento"))
assert r["commandState"] == "rejected" and r["state"] == "rejected", r
print("Resposta vazia/nula/sem estado após o envio = indeterminado ('não repita'); rejected só com "
      "recusa explícita da bridge: OK")
print("RC Geradores estados explícitos do comando na API (FAB-0089 B3/N08): OK")
