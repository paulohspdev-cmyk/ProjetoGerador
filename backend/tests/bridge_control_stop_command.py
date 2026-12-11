"""RCG-07 Setor 4 (7) / Q01 rev.40: parada do socket de controle com comando em curso.

Q01 rev.40: o stop abortava o cliente após a folga, mas START/STOP real espera feedback por
15/30 s; com a escrita já feita, o EOF virava ConnectionError e a API devolvia 409 (rejeição
falsa). Decisão M01: antes de abortar, a bridge responde explicitamente:
- comando JÁ ESCRITO -> state=indeterminate (motivo shutdown), diário segue bloqueando reenvio;
- comando ainda SEM escrita -> state=rejected/notSent e a escrita posterior é recusada.
Aqui o desfecho real chega DEPOIS da folga (feedback de 5 s com prazo de parada de 2 s), pelo
handler REAL do controle, servido em TCP local pelo mesmo wrapper rastreado dos sockets Unix.
"""

import asyncio
import json
import os
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-ctlstop-cmd-", ignore_cleanup_errors=True)
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "ctl-cmd.db")
os.environ["RC_ENABLE_IG200_CONTROL"] = "1"
os.environ["RC_BRIDGE_CONTROL_STOP_TIMEOUT"] = "2"

from app import bridge, db  # noqa: E402

bridge.ENABLE_IG200_CONTROL = True
db.init_db()
bridge.init_command_journal(confirm=True)
IG200 = db.create_generator({
    "tag": "GEN200", "name": "Gerador 200", "site": "LAB", "enabled": True,
    "controller_type": "COMAP", "controller_model": "InteliGen 200", "transport": "reverse_tcp",
    "listen_port": 15001, "modbus_unit": 1, "rapid_device_num": 200,
})
bridge.resolve_ig200 = lambda device: (IG200, 15001, 1)
writes: list[str] = []
behaviour = {"before_write": 0.0, "feedback": 5.0}


class FakePort:
    remote_writer = object()

    async def read_registers_privileged(self, unit, address, count):
        return [0]

    async def execute_privileged_command(self, executor, unit, action, password=None):
        await asyncio.sleep(behaviour["before_write"])  # trava/intertravamento antes da escrita
        bridge.authorize_command_write()  # como os executores reais, antes da 1ª escrita
        writes.append(action)
        await asyncio.sleep(behaviour["feedback"])  # espera de feedback (15/30 s no real)
        return {"ok": True, "accepted": True, "feedback_confirmed": True,
                "reason": "confirmado", "return_value": "0x000001FF"}


bridge.bridges[15001] = FakePort()
REQUEST = (json.dumps({"confirm": "REMOTE_CONTROL_CONFIRMED", "action": "start",
                       "executor": "ig200_privileged", "device": 200}) + "\n").encode()


async def stop_with_client(name: str, wait_before_stop: float):
    server = await asyncio.start_server(
        bridge.tracked_control_handler(name, bridge.handle_control), "127.0.0.1", 0
    )
    reader, writer = await asyncio.open_connection("127.0.0.1", server.sockets[0].getsockname()[1])
    writer.write(REQUEST)
    await writer.drain()
    await asyncio.sleep(wait_before_stop)
    result = await bridge.stop_control_listener(server, name)
    lines = []
    while True:
        line = await asyncio.wait_for(reader.readline(), 2)
        if not line:
            break
        lines.append(json.loads(line))
    writer.close()
    return result, lines


async def main():
    # (1) Comando JÁ ESCRITO, feedback chegando depois da folga: indeterminate explícito.
    behaviour.update(before_write=0.0, feedback=5.0)
    writes.clear()
    result, lines = await stop_with_client("controle-w", 0.3)
    assert writes == ["start"], writes
    assert len(lines) == 1, lines  # uma única resposta, a da parada
    r = lines[0]
    assert r["state"] == "indeterminate" and r["written"] is True and r["reason"] == "shutdown", r
    assert r["resendBlocked"] is True and r["accepted"] is False, r
    assert result.get("indeterminate") == 1 and result["elapsedMs"] <= 2000 + 150, result
    outcome = bridge._load_command_outcomes().get(IG200["id"]) or {}
    assert outcome.get("state") == "sent", outcome  # diário segue bloqueando o reenvio
    blocked = await bridge.resolve_resend_block(
        IG200["id"], bridge.command_identity("ig200_privileged", IG200, 15001, 1),
        "ig200_privileged", IG200, bridge.bridges[15001], 1,
    )
    assert blocked is not None, "reenvio deveria seguir bloqueado"
    print(f"Comando já escrito, feedback após a folga: resposta explícita state=indeterminate "
          f"(shutdown), resendBlocked, diário 'sent' bloqueia reenvio; parada {result['elapsedMs']:.0f} ms: OK")
    await asyncio.sleep(5)  # o executor termina; o diário recebe o desfecho real
    bridge.COMMAND_STATE_FILE.write_text("{}", encoding="utf-8")
    bridge._command_outcomes.clear()

    # (2) Comando ainda SEM escrita (preso antes da escrita além da folga): notSent explícito e a
    #     escrita posterior é recusada (nada chega ao equipamento depois do "não enviado").
    behaviour.update(before_write=3.0, feedback=0.1)
    writes.clear()
    result, lines = await stop_with_client("controle-n", 0.3)
    assert len(lines) == 1, lines
    r = lines[0]
    assert r["state"] == "rejected" and r["written"] is False and r["notSent"] is True, r
    assert result.get("notSent") == 1, result
    await asyncio.sleep(3.5)  # o executor chega ao ponto de escrita depois da resposta
    assert writes == [], writes
    print("Comando sem escrita na parada: state=rejected/notSent explícito; a escrita posterior "
          "foi recusada (0 escritas): OK")


asyncio.run(main())
print("RC Geradores parada do controle com comando em curso (RCG-07 Setor 4.7 / Q01 rev.40): OK")
