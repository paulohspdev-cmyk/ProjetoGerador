"""Regressão RCG-06 A04: API não declara "falhou" enquanto a bridge ainda executa o comando.

Antes: a API esperava só timeoutSeconds (20/35 s) enquanto a bridge gastava 15/30 s
apenas no feedback, depois das leituras/escritas prévias; o estouro virava 409 com
mensagem vazia (str(TimeoutError())) e auditoria "failed" com o motor parando.
Teste isolado: sem bridge real; socket Unix simulado.
"""

import asyncio
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

tmp = tempfile.TemporaryDirectory(prefix="rc-cmd-timeout-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "cmd-timeout.db")

from app import control  # noqa: E402

socket_file = Path(tmp.name) / "control.sock"
socket_file.write_text("")


class SilentReader:
    async def readline(self):
        await asyncio.sleep(3600)  # bridge ainda executando o feedback


class Writer:
    def __init__(self):
        self.payload = b""

    def write(self, data):
        self.payload += data

    async def drain(self):
        return None

    def close(self):
        return None

    async def wait_closed(self):
        return None


async def silent_bridge(_path):
    return SilentReader(), Writer()


async def bridge_not_accepting(_path):
    await asyncio.sleep(3600)


async def socket_timeouts_have_messages():
    with patch.object(control.asyncio, "open_unix_connection", silent_bridge, create=True):
        try:
            await control._send_socket_command(socket_file, {"action": "stop"}, timeout=0.1)
            raise AssertionError("deveria estourar o prazo")
        except control.CommandPendingError as exc:
            assert str(exc), "mensagem vazia (antes: str(TimeoutError()) == '')"
            assert "enviado" in str(exc)
    with patch.object(control.asyncio, "open_unix_connection", bridge_not_accepting, create=True):
        original_wait_for = asyncio.wait_for

        async def fast_wait_for(awaitable, timeout):
            return await original_wait_for(awaitable, min(timeout, 0.1))

        with patch.object(control.asyncio, "wait_for", fast_wait_for):
            try:
                await control._send_socket_command(socket_file, {"action": "stop"}, timeout=0.1)
                raise AssertionError("deveria estourar a conexão")
            except control.CommandPendingError:
                raise AssertionError("sem conexão o comando não foi enviado: não é 'em andamento'")
            except TimeoutError as exc:
                assert "não enviado" in str(exc), exc
    print("A04 timeouts do socket com mensagem (enviado x não enviado): OK")


async def api_waits_pipeline_and_reports_in_progress():
    seen = {}

    async def pending_socket(_path, payload, timeout):
        seen["timeout"] = timeout
        raise control.CommandPendingError("Comando enviado à bridge; confirmação não recebida")

    generator = {"id": "gen-a04", "tag": "GMG-A04", "rapid_device_num": 204}
    contract = {"executor": "ig200_privileged", "timeoutSeconds": 20}
    with patch.object(control, "command_contract", return_value=({}, contract)), patch.object(
        control, "_send_socket_command", pending_socket
    ):
        result = await control.send_homologated_command(generator, "stop")
    assert seen["timeout"] == 20 + control.COMMAND_PIPELINE_MARGIN_SECONDS, seen
    assert seen["timeout"] > 30, "a API precisa esperar mais que o feedback de STOP (30 s) da bridge"
    assert result["state"] == "in_progress", result
    assert result["ok"] is False and result["accepted"] is True
    assert result["feedback_confirmed"] is False
    assert "em andamento" in result["reason"] and "antes de repetir" in result["reason"], result
    assert result["contract"]["timeoutSeconds"] == 20
    print("A04 API espera contrato + margem e responde 'em andamento' (não 'falhou'): OK")


async def main():
    await socket_timeouts_have_messages()
    await api_waits_pipeline_and_reports_in_progress()


asyncio.run(main())
print("RC Geradores prazo de comando API x bridge (A04): OK")
