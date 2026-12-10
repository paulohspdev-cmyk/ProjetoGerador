"""Regressão RCG-06 A03/M01/M02: travas e robustez dos comandos START/STOP na bridge.

A03: BaseBox/InteliLite 4 sem trava por gerador -> comando escrito duas vezes.
M01: IG4 LAB segurava remote_lock nos 6 s de feedback e uma leitura falha virava "falhou".
M02: resposta MBAP atrasada rejeitada sem consumir a PDU desalinhava o fluxo até o fim.
Teste isolado: sem modem/VM; streams em memória e controladora simulada.
"""

import asyncio
import os
import struct
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-cmd-guards-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "cmd-guards.db")

from app import bridge, bridge_runtime  # noqa: E402


def frame(tid: int, unit: int, pdu: bytes) -> bytes:
    return bridge.mbap(tid, unit, pdu)


def reader_with(data: bytes, eof: bool = False) -> asyncio.StreamReader:
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    if eof:
        reader.feed_eof()
    return reader


async def a03_direct_commands_are_exclusive_per_generator():
    gate = asyncio.Event()
    calls = []

    async def slow_command(generator, action):
        calls.append((generator["id"], action))
        await gate.wait()
        return {"ok": True, "action": action}

    gen_a = {"id": "gen-a", "tag": "GMG-A"}
    gen_b = {"id": "gen-b", "tag": "GMG-B"}
    first = asyncio.create_task(bridge.run_exclusive_direct_command(gen_a, slow_command, "start"))
    await asyncio.sleep(0)
    try:
        await bridge.run_exclusive_direct_command(gen_a, slow_command, "start")
        raise AssertionError("segundo comando simultâneo no mesmo gerador deveria ser recusado")
    except PermissionError as exc:
        assert "em andamento" in str(exc)
    other = asyncio.create_task(bridge.run_exclusive_direct_command(gen_b, slow_command, "stop"))
    await asyncio.sleep(0)
    gate.set()
    assert (await first)["ok"] and (await other)["ok"]
    assert calls == [("gen-a", "start"), ("gen-b", "stop")], calls  # o duplicado nunca executou
    again = await bridge.run_exclusive_direct_command(gen_a, slow_command, "stop")
    assert again["ok"], "trava deve ser liberada ao terminar"
    print("A03 comando direto exclusivo por gerador (duplicado recusado, outro gerador livre): OK")


async def m02_late_response_is_consumed_and_discarded():
    late = frame(0x5105, 1, bytes([3, 2, 0x00, 0x11]))
    expected = frame(0x5106, 1, bytes([3, 2, 0x05, 0xDC]))
    reader = reader_with(late + expected)
    pdu = await bridge._ignt_tcp_response(reader, 0x5106, 1)
    assert pdu == bytes([3, 2, 0x05, 0xDC]), pdu.hex()  # antes: ValueError e PDU antiga no buffer
    assert reader._buffer == b"", "frame descartado deve ser consumido inteiro"

    # Próxima requisição continua alinhada no mesmo fluxo.
    reader.feed_data(frame(0x5107, 1, bytes([3, 2, 0x00, 0x00])))
    assert await bridge._ignt_tcp_response(reader, 0x5107, 1) == bytes([3, 2, 0, 0])

    # Frame cortado no meio não é realinhável: sessão deve ser refeita.
    cut = reader_with(frame(0x5108, 1, bytes([3, 2, 0x05, 0xDC]))[:9], eof=True)
    try:
        await bridge._ignt_tcp_response(cut, 0x5108, 1, timeout=1.0)
        raise AssertionError("frame cortado deveria virar ConnectionError")
    except ConnectionError:
        pass
    garbage = reader_with(struct.pack(">HHHB", 0x5109, 7, 3, 1) + b"\x03\x00")
    try:
        await bridge._ignt_tcp_response(garbage, 0x5109, 1, timeout=1.0)
        raise AssertionError("protocolo inválido deveria virar ConnectionError")
    except ConnectionError:
        pass
    print("M02 resposta atrasada consumida e descartada; frame cortado derruba a sessão: OK")


async def m01_ig4_lab_feedback_outside_link_lock():
    port = bridge_runtime.HardenedRtuBridgePort(15996)
    ready = {"mode": 1, "engine": 1, "breaker": 1, "timer": 0, "rpm": 0,
             "battery_raw": 249, "log_bout_1": 0}
    running = {**ready, "engine": 7, "rpm": 1500}
    script = [dict(ready), dict(ready), RuntimeError("timeout simulado"), running]
    lock_free_during_feedback = []
    writes = []

    async def fake_snapshot(_unit):
        item = script.pop(0) if script else running
        if isinstance(item, Exception):
            raise item
        return item

    async def fake_request(_unit, pdu):
        writes.append(pdu[0])
        if pdu[0] == 16:
            return struct.pack(">BHH", 16, bridge_runtime.IG4_COMMAND_ARGUMENT_ADDRESS, 2)
        return struct.pack(">BHH", 6, bridge_runtime.IG4_COMMAND_CODE_ADDRESS, 1)

    async def fake_read(_unit, address, count=1):
        writes.append("retorno")
        return [0, 0x01FF]

    port._ig4_lab_snapshot_locked = fake_snapshot
    port._ig4_lab_request_locked = fake_request
    port._ig4_lab_read_locked = fake_read

    async def rapid_poll():
        while "retorno" not in writes:  # comando escrito e confirmado: daqui em diante é feedback
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.1)
        try:
            await asyncio.wait_for(port.remote_lock.acquire(), 0.2)
        except TimeoutError:
            lock_free_during_feedback.append(False)
            return
        port.remote_lock.release()
        lock_free_during_feedback.append(True)

    start = asyncio.create_task(port.ig4_lab_start(4))
    poller = asyncio.create_task(rapid_poll())
    await asyncio.sleep(0.05)
    try:
        await port.ig4_lab_start(4)
        raise AssertionError("START simultâneo no mesmo Unit deveria ser recusado")
    except PermissionError as exc:
        assert "em andamento" in str(exc)
    result = await start  # antes: a leitura falha propagava e o START aceito virava "falhou"
    await poller
    assert result["accepted"] is True and result["running_confirmed"] is True, result
    assert any("error" in sample for sample in result["samples"]), result["samples"]
    assert lock_free_during_feedback == [True], "remote_lock segurado durante o feedback (Rapid parado)"
    print("M01 feedback IG4 LAB fora do remote_lock, leitura falha tolerada, START duplicado recusado: OK")


async def main():
    await a03_direct_commands_are_exclusive_per_generator()
    await m02_late_response_is_consumed_and_discarded()
    await m01_ig4_lab_feedback_outside_link_lock()


asyncio.run(main())
print("RC Geradores travas de comando na bridge (A03/M01/M02): OK")

# RCG-07 FAB-0089 (Q01 B5 / E01 N21): socket da bridge revalida a homologação no pack.
import subprocess as _gate_subprocess  # noqa: E402
import sys as _gate_sys  # noqa: E402
from pathlib import Path as _GatePath  # noqa: E402

_gate = _gate_subprocess.run(
    [_gate_sys.executable, str(_GatePath(__file__).resolve().parent / "bridge_command_gate.py")],
    cwd=_GatePath(__file__).resolve().parents[1],
    stdout=_gate_subprocess.PIPE,
    stderr=_gate_subprocess.STDOUT,
    text=True,
    timeout=180,
    check=False,
)
assert _gate.returncode == 0, _gate.stdout
print("Gate de homologação no socket da bridge (RCG-07 FAB-0089): OK")

# RCG-07 FAB-0089 (Q01 B3 / E01 N08): estados explícitos e bloqueio de reenvio no socket.
_states = _gate_subprocess.run(
    [_gate_sys.executable, str(_GatePath(__file__).resolve().parent / "bridge_command_states.py")],
    cwd=_GatePath(__file__).resolve().parents[1],
    stdout=_gate_subprocess.PIPE,
    stderr=_gate_subprocess.STDOUT,
    text=True,
    timeout=180,
    check=False,
)
assert _states.returncode == 0, _states.stdout
print("Estados explícitos do comando e bloqueio de reenvio (RCG-07 FAB-0089 B3/N08): OK")
