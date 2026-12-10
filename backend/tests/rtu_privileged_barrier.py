"""RCG-07 B2/N06: etapas de comando RTU (ICNT/IG4 LAB) dentro da barreira A01.

Achado B2 (FAB-0088): o caminho RTU privilegiado relia o reader corrente, correlacionava por
Unit/FC/tamanho e não usava o bloqueio por Unit nem a drenagem da rotina normal; uma resposta
antiga de mesma classe (AAAA) podia ser entregue no lugar da atual (BBBB). Aqui, com modem
simulado em memória (sem rede, sem comando real):
  1) resposta antiga no buffer: drenada antes do envio; a etapa recebe BBBB;
  2) Unit bloqueado (timeout anterior): recusa antes de enviar;
  3) leitura privilegiada expirada: Unit bloqueado também para o Rapid (mesma barreira);
  4) troca de sessão durante a leitura: nada entregue, sessão nova intacta;
  5) eco FC06 com valor diferente / FC16 com quantidade diferente: sessão encerrada;
  6) eco de escrita que não chega: sessão encerrada (nova sessão drena);
  7) mesmo Unit com forma de outra requisição: sessão encerrada; outro Unit: descartado.
"""

import asyncio
import os
import struct
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-rtu-priv-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "priv.db")
os.environ["RC_RAPID_BRIDGE_TIMEOUT_15992"] = "0.6"
os.environ["RC_RAPID_RTU_QUIET_MS"] = "100"

from app import bridge, bridge_runtime as rt  # noqa: E402

READ_1 = bridge.read_holding_pdu(100, 1)
WRITE6 = bridge.write_single_pdu(4207, 1)
WRITE16 = bridge.write_multiple_u32_pdu(4207, 0x01FE0000)


def rtu(unit: int, pdu: bytes) -> bytes:
    return rt._rtu_frame(unit, pdu)


def fc03(*registers: int) -> bytes:
    data = b"".join(struct.pack(">H", r) for r in registers)
    return bytes([3, len(data)]) + data


class FakeModem:
    def __init__(self, reader):
        self.reader = reader
        self.sent: list[bytes] = []
        self.script: list = []  # por envio: (atraso, bytes) ou None
        self.closed = False

    def write(self, data: bytes) -> None:
        self.sent.append(bytes(data))
        step = self.script.pop(0) if self.script else None
        if step is not None:
            delay, payload = step
            asyncio.get_running_loop().call_later(delay, self.reader.feed_data, payload)

    async def drain(self) -> None:
        return None

    def is_closing(self) -> bool:
        return self.closed

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.reader.feed_eof()

    async def wait_closed(self) -> None:
        return None

    def get_extra_info(self, name, default=None):
        return ("10.0.0.2", 40001) if name == "peername" else default


def attach(port):
    reader = asyncio.StreamReader()
    modem = FakeModem(reader)
    port.remote_reader, port.remote_writer = reader, modem
    port.remote_peer = ("10.0.0.2", 40001)
    port.session_generation += 1
    return reader, modem


async def expect(exc_types, coro, label):
    try:
        await coro
    except exc_types as exc:
        return exc
    raise AssertionError(f"{label}: deveria levantar {exc_types}")


async def main():
    port = rt.HardenedRtuBridgePort(15992)

    # 1) AAAA antiga (mesma classe) no buffer antes do envio: drenada; a etapa recebe BBBB.
    reader, modem = attach(port)
    reader.feed_data(rtu(1, fc03(0xAAAA)))
    modem.script = [(0.05, rtu(1, fc03(0xBBBB)))]
    async with port.remote_lock:
        out = await port._icnt_privileged_request_locked(1, READ_1)
    assert out == fc03(0xBBBB), out
    assert port.rtu_drained_bytes >= 7 and len(modem.sent) == 1
    print("Resposta antiga AAAA no buffer drenada antes do envio; etapa recebe BBBB: OK")

    # 2) Unit bloqueado (classe antiga após timeout): recusa sem enviar, para ICNT e IG4 LAB.
    port._rtu_stale[1] = {(3, 2)}
    sent_before = len(modem.sent)
    for call in (port._icnt_privileged_request_locked, port._ig4_lab_request_locked):
        async with port.remote_lock:
            await expect(rt.RtuUnitBlocked, call(1, WRITE6), "Unit bloqueado")
    assert len(modem.sent) == sent_before, "nada pode ser enviado a Unit bloqueado"
    port._rtu_stale.clear()
    print("Unit bloqueado: ICNT e IG4 LAB recusados sem nenhum envio: OK")

    # 3) Leitura privilegiada expirada: Unit fica bloqueado também para a leitura Rapid.
    modem.script = [None]
    async with port.remote_lock:
        await expect(asyncio.TimeoutError, port._icnt_privileged_request_locked(1, READ_1), "timeout")
    assert 1 in port._rtu_stale, port._rtu_stale
    sent_before = len(modem.sent)
    rapid = await port.transact(1, 1, READ_1)  # sonda distinguível; não entrega dado
    assert rapid == bridge.exception_pdu(3, 11), rapid
    print("Leitura privilegiada expirada bloqueia o Unit também para o Rapid (mesma barreira): OK")

    # 4) Troca de sessão durante a leitura privilegiada: nada entregue; sessão nova intacta.
    port._rtu_stale.clear()
    port._clear_unit_backoff()
    reader, modem = attach(port)
    port._rtu_session_state()
    port._rtu_dirty = False
    modem.script = [None]

    async def swap():
        await asyncio.sleep(0.1)
        old = port.remote_writer
        attach(port)
        old.close()

    swapper = asyncio.create_task(swap())
    async with port.remote_lock:
        await expect(rt.RtuSessionChanged, port._icnt_privileged_request_locked(1, READ_1), "troca")
    await swapper
    assert port.remote_writer is not modem and not port.remote_writer.closed
    print("Troca de sessão durante a leitura privilegiada: nada entregue, sessão nova intacta: OK")

    # 5) Eco divergente (valor FC06, quantidade FC16): sessão encerrada, nada entregue.
    for request, echo, label in (
        (WRITE6, struct.pack(">BHH", 6, 4207, 2), "FC06 valor"),
        (WRITE16, struct.pack(">BHH", 16, 4207, 1), "FC16 quantidade"),
    ):
        reader, modem = attach(port)
        port._rtu_session_state()
        port._rtu_dirty = False
        modem.script = [(0.02, rtu(1, echo))]
        async with port.remote_lock:
            await expect(rt.RtuCorrelationLost, port._ig4_lab_request_locked(1, request), label)
        assert modem.closed and port.remote_writer is None, label
    reader, modem = attach(port)
    port._rtu_session_state()
    port._rtu_dirty = False
    modem.script = [(0.02, rtu(1, WRITE6))]
    async with port.remote_lock:
        assert await port._ig4_lab_request_locked(1, WRITE6) == WRITE6
    print("Eco FC06 com valor diferente / FC16 com quantidade diferente: sessão encerrada; eco "
          "idêntico aceito: OK")

    # 6) Eco de escrita que não chega: sessão encerrada (eco tardio não vira resposta de nada).
    modem.script = [None]
    async with port.remote_lock:
        await expect(asyncio.TimeoutError, port._icnt_privileged_request_locked(1, WRITE16), "eco")
    assert modem.closed and port.remote_writer is None
    print("Eco de escrita expirado: sessão encerrada (a nova drena antes do 1º envio): OK")

    # 7) Outro Unit é descartado; mesmo Unit com forma de outra requisição encerra a sessão.
    reader, modem = attach(port)
    port._rtu_session_state()
    port._rtu_dirty = False
    modem.script = [(0.02, rtu(2, fc03(0x0202)) + rtu(1, fc03(0x0101)))]
    async with port.remote_lock:
        assert await port._icnt_privileged_request_locked(1, READ_1) == fc03(0x0101)
    modem.script = [(0.02, rtu(1, fc03(0x0101, 0x0102)))]
    async with port.remote_lock:
        await expect(rt.RtuCorrelationLost, port._icnt_privileged_request_locked(1, READ_1), "forma")
    assert modem.closed and port.remote_writer is None
    print("Outro Unit descartado; mesmo Unit com 2 registradores para pedido de 1: sessão "
          "encerrada, nada entregue: OK")


    # 8) Q01 rev.24 (1): frame com função desconhecida = enquadramento perdido -> sessão fechada.
    reader, modem = attach(port)
    port._rtu_session_state()
    port._rtu_dirty = False
    modem.script = [(0.02, bytes([1, 0x2B, 0x0E, 0x01]))]
    async with port.remote_lock:
        await expect(rt.RtuCorrelationLost, port._icnt_privileged_request_locked(1, READ_1), "FC 0x2B")
    assert modem.closed and port.remote_writer is None
    print("Função RTU desconhecida no caminho privilegiado: sessão encerrada: OK")

    # 9) Q01 rev.24 (2): eco FC06 tardio da chamada anterior não pode ser aceito por um novo envio
    #    IGUAL. A escrita cancelada por um wait_for externo deixa a sessão suja; o próximo envio
    #    (igual) fecha a sessão SEM enviar nada, mesmo com o eco tardio já no buffer.
    reader, modem = attach(port)
    port._rtu_session_state()
    port._rtu_dirty = False
    modem.script = [(0.3, rtu(1, WRITE6))]  # eco chega depois do cancelamento
    async with port.remote_lock:
        await expect(asyncio.TimeoutError,
                     asyncio.wait_for(port._ig4_lab_request_locked(1, WRITE6), 0.1), "cancelado")
    await asyncio.sleep(0.4)  # eco tardio já está no buffer desta sessão
    sent_before = len(modem.sent)
    modem.script = [(0.02, rtu(1, WRITE6))]
    async with port.remote_lock:
        await expect(rt.RtuCorrelationLost, port._ig4_lab_request_locked(1, WRITE6), "reenvio igual")
    assert len(modem.sent) == sent_before, "escrita idêntica não pode ser reenviada na mesma sessão"
    assert modem.closed and port.remote_writer is None and port.rtu_pending_write_closes == 1
    print("Escrita cancelada sem eco: reenvio IGUAL na mesma sessão recusado sem envio e sessão "
          "encerrada (eco tardio nunca aceito): OK")

    # 10) A leitura Rapid depois de escrita sem eco também fecha a sessão antes de enviar.
    reader, modem = attach(port)
    port._rtu_session_state()
    port._rtu_dirty = False
    port._clear_unit_backoff()
    modem.script = [None]
    async with port.remote_lock:
        await expect(asyncio.TimeoutError,
                     asyncio.wait_for(port._icnt_privileged_request_locked(1, WRITE16), 0.1), "cancelado")
    sent_before = len(modem.sent)
    assert await port.transact(1, 1, READ_1) == bridge.exception_pdu(3, 11)
    assert len(modem.sent) == sent_before and modem.closed and port.remote_writer is None
    print("Leitura Rapid após escrita sem eco: sessão encerrada antes de enviar: OK")


asyncio.run(main())
print("RC Geradores caminho RTU privilegiado dentro da barreira A01 (RCG-07 B2/N06): OK")
