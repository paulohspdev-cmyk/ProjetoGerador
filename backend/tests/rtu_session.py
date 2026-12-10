"""Regressão RCG-06 A01/A02: sessão Modbus RTU transparente no reverse TCP.

A01: resposta RTU atrasada (após timeout) era entregue à próxima leitura do mesmo
Unit/FC/tamanho -> valor errado no SCADA sem erro. Desenho: após timeout do Unit, drenagem
até silêncio antes do envio + leitura de SINCRONIZAÇÃO com byte count distinto; frames com o
byte count antigo são descartados e só depois da sonda casar o Unit volta a receber dados.
A02: frame de outro Unit (escravo lento no RS485) virava ValueError -> clear_remote()
e backoff de 30 s para TODOS os Units da porta.
Teste isolado: modem simulado com streams em memória, sem rede.
"""

import asyncio
import os
import struct
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-rtu-session-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "rtu.db")
os.environ["RC_RAPID_BRIDGE_TIMEOUT_15990"] = "0.6"
os.environ["RC_RAPID_RTU_QUIET_MS"] = "150"

from app import bridge, bridge_runtime  # noqa: E402


def rtu(unit: int, pdu: bytes) -> bytes:
    return bridge_runtime._rtu_frame(unit, pdu)


def fc03_response(unit: int, *registers: int) -> bytes:
    data = b"".join(struct.pack(">H", r) for r in registers)
    return rtu(unit, bytes([3, len(data)]) + data)


READ_2 = bytes([3]) + struct.pack(">HH", 100, 2)  # FC03, 2 registradores -> byte count 4


class FakeModem:
    """Writer que, a cada requisição, entrega ao reader o que o roteiro mandar."""

    def __init__(self, reader: asyncio.StreamReader):
        self.reader = reader
        self.sent: list[bytes] = []
        self.script: list = []  # por requisição: (atraso_s, bytes) ou None (sem resposta)

    def write(self, data: bytes) -> None:
        self.sent.append(bytes(data))
        step = self.script.pop(0) if self.script else None
        if callable(step):
            step = step(bytes(data))
        if step is not None:
            delay, payload = step
            asyncio.get_running_loop().call_later(delay, self.reader.feed_data, payload)

    async def drain(self) -> None:
        return None

    def is_closing(self) -> bool:
        return False

    def close(self) -> None:
        return None

    async def wait_closed(self) -> None:
        return None

    def get_extra_info(self, _name, default=None):
        return default


def make_port():
    port = bridge_runtime.HardenedRtuBridgePort(15990)
    reader = asyncio.StreamReader()
    modem = FakeModem(reader)
    port.remote_reader = reader
    port.remote_writer = modem
    port.remote_peer = ("127.0.0.1", 50000)
    return port, reader, modem


async def a02_frame_from_other_unit_is_discarded():
    port, _reader, modem = make_port()
    # Unit 4 (lento) responde no meio da requisição para o Unit 3.
    modem.script = [(0.05, fc03_response(4, 0xAAAA, 0xBBBB) + fc03_response(3, 0x0102, 0x0304))]
    response = await port.transact(1, 3, READ_2)
    assert response == bytes([3, 4, 0x01, 0x02, 0x03, 0x04]), response.hex()
    assert port.remote_writer is modem, "frame de outro Unit não pode derrubar a sessão (A02)"
    assert 3 not in port._unit_backoff_until and 4 not in port._unit_backoff_until
    # Exceção Modbus de outro Unit também é descartada.
    exception_other = rtu(4, bytes([0x83, 0x0B]))
    modem.script = [(0.05, exception_other + fc03_response(3, 7, 8))]
    response = await port.transact(2, 3, READ_2)
    assert response == bytes([3, 4, 0, 7, 0, 8]), response.hex()
    assert port.remote_writer is modem
    assert port.rtu_discarded_frames == 2
    print("A02 frame/exceção de outro Unit descartados sem derrubar a porta: OK")


async def a01_stale_buffer_discarded_before_send():
    port, reader, modem = make_port()
    reader.feed_data(fc03_response(3, 0xDEAD, 0xBEEF))  # sobra de requisição anterior
    modem.script = [(0.05, fc03_response(3, 0x0011, 0x0022))]
    response = await port.transact(3, 3, READ_2)
    assert response == bytes([3, 4, 0x00, 0x11, 0x00, 0x22]), (
        f"resposta antiga entregue à requisição nova (A01): {response.hex()}"
    )
    print("A01 bytes residuais descartados antes do envio: OK")


def probe_answer(delay=0.05, prefix=b"", value=0x5050):
    """Responde à sonda com a quantidade que ela pediu (e opcionalmente algo antes)."""

    def step(request: bytes):
        unit, quantity = request[0], struct.unpack(">H", request[4:6])[0]
        assert request[1] == 3 and quantity != 2, f"sonda deveria ter quantidade != 2: {request.hex()}"
        return delay, prefix + fc03_response(unit, *([value] * quantity))

    return step


def sent_quantities(modem):
    return [struct.unpack(">H", frame[4:6])[0] for frame in modem.sent]


async def expire(port, modem, unit=3, tid=90):
    """Requisição (ou sonda) sem resposta dentro do prazo (0,6 s); libera o backoff."""
    modem.script = [None]
    result = await port.transact(tid, unit, READ_2)
    assert result == bridge.exception_pdu(3, 11), result.hex()
    port._unit_backoff_until.pop(unit, None)


A = fc03_response(3, 0xAAAA, 0xAAAA)  # resposta antiga da leitura A (endereço 100, 2 registradores)
B = fc03_response(3, 0xBBBB, 0xBBBB)  # resposta da leitura B (mesmo Unit/FC/quantidade)


async def a01_q01_r3_old_a_alone_in_window_is_discarded():
    """Cenário exato do Q01 R3: depois do silêncio, só A antiga chega na janela -> descartada."""
    port, _reader, modem = make_port()
    await expire(port, modem)
    modem.sent.clear()
    modem.script = [(0.05, A)]  # na janela da sonda chega APENAS A antiga
    response = await port.transact(5, 3, READ_2)
    assert response == bridge.exception_pdu(3, 11), f"resposta antiga entregue: {response.hex()}"
    assert sent_quantities(modem) == [1], f"B não pode ser enviado antes da sonda casar: {modem.sent}"
    snap = port.snapshot()
    assert snap["rtuStaleFrames"] == 1 and snap["rtuUnsyncedUnits"] == [3], snap
    assert port.remote_writer is modem
    port._unit_backoff_until.pop(3, None)
    # Recuperação: sonda respondida (quantidade nova), depois B normal.
    modem.sent.clear()
    modem.script = [probe_answer(), (0.05, B)]
    response = await port.transact(6, 3, READ_2)
    assert response == bytes([3, 4, 0xBB, 0xBB, 0xBB, 0xBB]), response.hex()
    assert port.snapshot()["rtuUnsyncedUnits"] == []
    print("A01 Q01 R3: A antiga única na janela descartada; B só depois da sonda: OK")


async def a01_order_late_a_then_probe_then_b():
    port, _reader, modem = make_port()
    await expire(port, modem)
    modem.script = [probe_answer(prefix=A), (0.05, B)]
    response = await port.transact(7, 3, READ_2)
    assert response == bytes([3, 4, 0xBB, 0xBB, 0xBB, 0xBB]), f"A entregue: {response.hex()}"
    assert port.rtu_stale_frames == 1
    print("A01 ordem A antiga -> sonda -> B: A descartada, B entregue: OK")


async def a01_order_b_then_late_a():
    """A antiga chegando depois de B (após a sonda) fica no buffer e é drenada antes do envio seguinte."""
    port, _reader, modem = make_port()
    await expire(port, modem)
    loop = asyncio.get_running_loop()
    modem.script = [probe_answer(), lambda _req: (0.05, B)]
    original_write = modem.write

    def write_then_late_a(data):
        original_write(data)
        if len(modem.sent) == 3:  # A expirada, sonda, B
            loop.call_later(0.3, modem.reader.feed_data, A)

    modem.write = write_then_late_a
    response = await port.transact(8, 3, READ_2)
    assert response == bytes([3, 4, 0xBB, 0xBB, 0xBB, 0xBB]), response.hex()
    await asyncio.sleep(0.4)
    modem.write = original_write
    modem.script = [(0.05, fc03_response(3, 0x0C0C, 0x0C0C))]
    response = await port.transact(9, 3, READ_2)
    assert response == bytes([3, 4, 0x0C, 0x0C, 0x0C, 0x0C]), f"A entregue a C: {response.hex()}"
    assert port.rtu_drained_bytes >= len(A)
    print("A01 ordem B -> A antiga: B entregue; A drenada antes da leitura seguinte: OK")


async def a01_mute_unit_then_valid_response():
    """Unit mudo: sondas falham sem derrubar a porta; quando volta, sonda casa e o dado é entregue."""
    port, _reader, modem = make_port()
    for tid in (10, 11, 12, 13, 14):
        await expire(port, modem, tid=tid)
    snap = port.snapshot()
    assert snap["rtuUnsyncedUnits"] == [3] and snap["rtuSyncFailures"] == 4, snap
    stale = port._rtu_stale_byte_counts[3]
    assert len(stale) == 5, stale  # 1 por timeout; sonda nunca repete byte count antigo
    modem.script = [probe_answer(), (0.05, fc03_response(3, 0x0D0D, 0x0D0D))]
    response = await port.transact(15, 3, READ_2)
    assert response == bytes([3, 4, 0x0D, 0x0D, 0x0D, 0x0D]), response.hex()
    assert port.remote_writer is modem and port.rtu_correlation_resets == 0
    assert port.snapshot()["rtuUnsyncedUnits"] == []
    print("A01 Unit mudo (5 timeouts) e depois resposta válida: sonda casa e dado entregue: OK")


async def a01_other_unit_not_probed_and_late_frame_discarded():
    port, _reader, modem = make_port()
    await expire(port, modem)
    modem.sent.clear()
    modem.script = [(0.05, A + fc03_response(4, 5, 6))]
    assert await port.transact(16, 4, READ_2) == bytes([3, 4, 0, 5, 0, 6])
    assert sent_quantities(modem) == [2], "outro Unit não passa por sonda"
    print("A01 outro Unit: sem sonda; A antiga descartada; resposta própria entregue: OK")


async def a01_link_never_quiet_resets_session():
    port, _reader, modem = make_port()
    await expire(port, modem)
    loop = asyncio.get_running_loop()
    stop = loop.time() + 2.5

    def chatter():
        if loop.time() < stop:
            modem.reader.feed_data(b"\x00")
            loop.call_later(0.05, chatter)

    chatter()
    started = loop.time()
    response = await port.transact(17, 3, READ_2)
    assert loop.time() - started < port.rtu_drain_limit + 0.2, "drenagem passou do limite"
    assert response == bridge.exception_pdu(3, 11), response.hex()
    assert port.remote_writer is None, "enlace que não silencia deve restabelecer a sessão"
    assert port.rtu_correlation_resets == 1
    await asyncio.sleep(max(0.0, stop - loop.time()) + 0.1)
    print("A01 enlace que não silencia: sessão restabelecida dentro do limite, sem enviar: OK")


async def main():
    await a02_frame_from_other_unit_is_discarded()
    await a01_stale_buffer_discarded_before_send()
    await a01_q01_r3_old_a_alone_in_window_is_discarded()
    await a01_order_late_a_then_probe_then_b()
    await a01_order_b_then_late_a()
    await a01_mute_unit_then_valid_response()
    await a01_other_unit_not_probed_and_late_frame_discarded()
    await a01_link_never_quiet_resets_session()


asyncio.run(main())
print("RC Geradores sessão RTU no reverse TCP (A01/A02): OK")
