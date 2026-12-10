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


async def stop_long_contract_answers_before_web_limit():
    """Revisão Q01 #284: STOP com contrato 35 s não pode passar do limite do frontend."""
    import re
    import time

    api_ts = Path(__file__).resolve().parents[2] / "frontend" / "src" / "lib" / "api.ts"
    text = api_ts.read_text(encoding="utf-8")
    match = re.search(r"/commands/\$\{action\}`[\s\S]*?\},\s*([\d_]+),\s*\)", text, re.S)
    assert match, "timeout do POST de comando não encontrado em frontend/src/lib/api.ts"
    frontend_ms = int(match.group(1).replace("_", ""))
    transport_margin = 3.0
    worst_api = control.COMMAND_CONNECT_SECONDS + 0.75 + control.COMMAND_RESPONSE_BUDGET_MAX_SECONDS
    assert worst_api + transport_margin < frontend_ms / 1000, (worst_api, frontend_ms)

    # Clamp (Q01 R2): override de ambiente nunca passa do teto; só reduz.
    budget = control._command_response_budget
    for raw, expected in (("60", 35.0), ("1e9", 35.0), ("inf", 35.0), ("nan", 35.0), ("abc", 35.0),
                          (None, 35.0), ("", 35.0), ("20", 20.0), ("1", 5.0), ("0.5", 5.0),
                          ("-3", 35.0), ("-inf", 35.0), ("0", 35.0), ("-0", 35.0)):
        assert budget(raw) == expected, (raw, budget(raw))
    import importlib
    import os
    os.environ["RC_COMMAND_RESPONSE_BUDGET_SECONDS"] = "60"
    try:
        reloaded = importlib.reload(control)
        assert reloaded.COMMAND_RESPONSE_BUDGET_SECONDS == 35.0, reloaded.COMMAND_RESPONSE_BUDGET_SECONDS
    finally:
        del os.environ["RC_COMMAND_RESPONSE_BUDGET_SECONDS"]
        importlib.reload(control)
    print("A04 RC_COMMAND_RESPONSE_BUDGET_SECONDS=60 limitado a 35 s (teto rígido): OK")

    seen = {}

    async def pending_socket(_path, payload, timeout):
        seen["timeout"] = timeout
        raise control.CommandPendingError("Comando enviado à bridge; confirmação não recebida")

    generator = {"id": "gen-a04b", "tag": "GMG-A04B", "rapid_device_num": 205}
    for contract_seconds in (30, 35):  # STOP IG4 de 30 e 35 s (ig4_prod.py)
        contract = {"executor": "ig200_privileged", "timeoutSeconds": contract_seconds}
        with patch.object(control, "command_contract", return_value=({}, contract)), patch.object(
            control, "_send_socket_command", pending_socket
        ):
            result = await control.send_homologated_command(generator, "stop")
        assert seen["timeout"] == 35.0, (contract_seconds, seen)
        assert result["state"] == "in_progress"

    # Tempo real: bridge silenciosa, orçamento curto -> "em andamento" dentro do orçamento.
    with patch.object(control, "COMMAND_RESPONSE_BUDGET_SECONDS", 0.3), patch.object(
        control, "command_contract", return_value=({}, contract)
    ), patch.object(control, "CONTROL_SOCKET", str(socket_file)), patch.object(
        control.asyncio, "open_unix_connection", silent_bridge, create=True
    ):
        started = time.monotonic()
        result = await control.send_homologated_command(generator, "stop")
        elapsed = time.monotonic() - started
    assert result["state"] == "in_progress", result
    # _send_socket_command espera no mínimo 3 s pela leitura; o orçamento nunca é excedido.
    assert elapsed < max(3.0, 0.3) + 1.0, f"resposta deveria sair no orçamento, levou {elapsed:.2f}s"
    print(
        f"A04 STOP 35 s responde em até {worst_api:.2f}s (< {frontend_ms / 1000:g}s do frontend "
        f"com {transport_margin:g}s de transporte); medido com orçamento curto: {elapsed:.2f}s: OK"
    )


async def main():
    await socket_timeouts_have_messages()
    await api_waits_pipeline_and_reports_in_progress()
    await stop_long_contract_answers_before_web_limit()


asyncio.run(main())
print("RC Geradores prazo de comando API x bridge (A04): OK")
