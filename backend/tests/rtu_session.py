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


async def a01_late_response_after_timeout_not_delivered_to_next():
    port, _reader, modem = make_port()
    # Requisição A: a resposta chega DEPOIS do timeout (0,6 s), dentro da janela de graça.
    modem.script = [(0.65, fc03_response(3, 0x0A0A, 0x0A0A))]
    timed_out = await port.transact(4, 3, READ_2)
    assert timed_out == bridge.exception_pdu(3, 11), timed_out.hex()
    port._unit_backoff_until.pop(3, None)  # o teste segue imediatamente para a próxima leitura
    # Requisição B (mesmo Unit/FC/tamanho): tem de receber a SUA resposta, não a de A.
    modem.script = [(0.2, fc03_response(3, 0x0B0B, 0x0B0B))]  # chega depois da atrasada de A
    response = await port.transact(5, 3, READ_2)
    assert response == bytes([3, 4, 0x0B, 0x0B, 0x0B, 0x0B]), (
        f"resposta atrasada de A entregue a B (A01): {response.hex()}"
    )
    assert port.remote_writer is modem
    print("A01 resposta atrasada após timeout não vira resposta da próxima leitura: OK")


async def main():
    await a02_frame_from_other_unit_is_discarded()
    await a01_stale_buffer_discarded_before_send()
    await a01_late_response_after_timeout_not_delivered_to_next()


asyncio.run(main())
print("RC Geradores sessão RTU no reverse TCP (A01/A02): OK")
