"""Regressão RCG-06 A01/A02: sessão Modbus RTU transparente no reverse TCP.

A01: resposta RTU atrasada (após timeout) era entregue à próxima leitura do mesmo
Unit/FC/tamanho -> valor errado no SCADA sem erro.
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


async def expire(port, modem, unit=3, tid=90):
    """Requisição sem resposta dentro do prazo (0,6 s); libera o backoff para o teste seguir."""
    modem.script = [None]
    result = await port.transact(tid, unit, READ_2)
    assert result == bridge.exception_pdu(3, 11), result.hex()
    port._unit_backoff_until.pop(unit, None)


async def a01_late_response_after_new_send_not_delivered():
    """Reprodução do Q01 (#285): A expira, B (mesmo Unit/FC/tamanho) é enviado e só DEPOIS
    chega a resposta de A, seguida da de B. B tem de receber a sua."""
    port, _reader, modem = make_port()
    await expire(port, modem)
    assert port.snapshot()["rtuPendingLateResponses"] == 1
    await asyncio.sleep(1.2)  # além de qualquer janela de graça
    modem.script = [(0.05, fc03_response(3, 0xAAAA, 0xAAAA) + fc03_response(3, 0xBBBB, 0xBBBB))]
    response = await port.transact(5, 3, READ_2)
    assert response == bytes([3, 4, 0xBB, 0xBB, 0xBB, 0xBB]), (
        f"resposta atrasada de A entregue a B (A01): {response.hex()}"
    )
    assert port.remote_writer is modem and port.rtu_correlation_resets == 0
    assert port.snapshot()["rtuPendingLateResponses"] == 0
    print("A01 resposta de A chegando depois do envio de B: B recebe a sua: OK")


async def a01_lost_late_response_resets_session_without_delivering():
    """A expira e sua resposta nunca chega; B recebe um único frame: ambíguo (A ou B?).
    Nada é entregue e a sessão é restabelecida; na nova sessão a leitura volta a funcionar."""
    port, _reader, modem = make_port()
    await expire(port, modem)
    modem.script = [(0.05, fc03_response(3, 0xCCCC, 0xCCCC))]
    response = await port.transact(6, 3, READ_2)
    assert response == bridge.exception_pdu(3, 11), f"frame ambíguo entregue: {response.hex()}"
    assert port.remote_writer is None, "sessão deveria ser restabelecida"
    assert port.rtu_correlation_resets == 1
    reader = asyncio.StreamReader()
    fresh = FakeModem(reader)
    port.remote_reader, port.remote_writer = reader, fresh
    port._unit_backoff_until.clear()  # accept_remote() limpa o backoff na nova sessão
    fresh.script = [(0.05, fc03_response(3, 0x0D0D, 0x0D0D))]
    response = await port.transact(7, 3, READ_2)
    assert response == bytes([3, 4, 0x0D, 0x0D, 0x0D, 0x0D]), response.hex()
    print("A01 resposta antiga perdida: nada ambíguo entregue, sessão restabelecida: OK")


async def a01_offline_unit_does_not_drop_port():
    port, _reader, modem = make_port()
    for tid in (10, 11, 12):
        await expire(port, modem, tid=tid)
    assert port.remote_writer is modem and port.rtu_correlation_resets == 0
    assert port.snapshot()["rtuPendingLateResponses"] == 3
    modem.script = [(0.05, fc03_response(4, 1, 2))]
    assert await port.transact(13, 4, READ_2) == bytes([3, 4, 0, 1, 0, 2])
    print("A01 Unit offline: timeouts acumulados sem derrubar a porta; outro Unit segue: OK")


async def a01_late_response_consumed_while_reading_other_unit():
    port, _reader, modem = make_port()
    await expire(port, modem)
    modem.script = [(0.05, fc03_response(3, 0xAAAA, 0xAAAA) + fc03_response(4, 5, 6))]
    assert await port.transact(14, 4, READ_2) == bytes([3, 4, 0, 5, 0, 6])
    assert port.snapshot()["rtuPendingLateResponses"] == 0, "resposta de A já foi contabilizada"
    modem.script = [(0.05, fc03_response(3, 0x0E0E, 0x0E0E))]
    assert await port.transact(15, 3, READ_2) == bytes([3, 4, 0x0E, 0x0E, 0x0E, 0x0E])
    print("A01 resposta atrasada consumida durante leitura de outro Unit: OK")


async def main():
    await a02_frame_from_other_unit_is_discarded()
    await a01_stale_buffer_discarded_before_send()
    await a01_late_response_after_new_send_not_delivered()
    await a01_lost_late_response_resets_session_without_delivering()
    await a01_offline_unit_does_not_drop_port()
    await a01_late_response_consumed_while_reading_other_unit()


asyncio.run(main())
print("RC Geradores sessão RTU no reverse TCP (A01/A02): OK")
