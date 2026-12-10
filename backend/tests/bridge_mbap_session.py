"""RCG-07 B1: resposta MBAP presa à sessão (par reader/writer + geração) e à forma da requisição.

Achado B1 (FAB-0088): o envio usava o writer de uma sessão e a leitura voltava a consultar o
reader corrente depois de um await; a aceitação testava só TID/Unit/FC. Reproduções aqui, com
streams em memória e sem rede:
  1) pedido de 2 registradores aceitava PDU de 1 (sessão estável);
  2) troca de sessão durante o drain: a resposta compatível do reader NOVO era entregue;
  3) troca de sessão durante a leitura: erro no par antigo derrubava/backoff na sessão nova;
  4) exceção Modbus com tamanho errado, eco FC06/FC16 de outro endereço, BaseBox/IL4 direto.
"""

import asyncio
import os
import struct
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-mbap-session-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "mbap.db")
os.environ["RC_RAPID_BRIDGE_TIMEOUT_15991"] = "0.6"

from app import bridge, bridge_runtime  # noqa: E402

READ_2 = bridge.read_holding_pdu(100, 2)


def mbap_frame(tid: int, unit: int, pdu: bytes) -> bytes:
    return bridge.mbap(tid, unit, pdu)


def fc03(*registers: int) -> bytes:
    data = b"".join(struct.pack(">H", r) for r in registers)
    return bytes([3, len(data)]) + data


class FakeModem:
    """Writer em memória: responde conforme o roteiro; close() encerra o reader do mesmo par."""

    def __init__(self, reader, peer=("10.0.0.1", 40000)):
        self.reader = reader
        self.peer = peer
        self.sent: list[bytes] = []
        self.script: list = []  # por requisição: função(frame) -> bytes|None
        self.drain_hook = None
        self.closed = False

    def write(self, data: bytes) -> None:
        self.sent.append(bytes(data))
        step = self.script.pop(0) if self.script else None
        payload = step(bytes(data)) if callable(step) else step
        if payload:
            asyncio.get_running_loop().call_soon(self.reader.feed_data, payload)

    async def drain(self) -> None:
        if self.drain_hook is not None:
            hook, self.drain_hook = self.drain_hook, None
            await hook()

    def is_closing(self) -> bool:
        return self.closed

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.reader.feed_eof()

    async def wait_closed(self) -> None:
        while not self.closed:
            await asyncio.sleep(0.01)

    def get_extra_info(self, name, default=None):
        return self.peer if name == "peername" else default


def reply(pdu: bytes, tid_delta: int = 0):
    """Responde ao frame enviado com o mesmo TID (+delta) e Unit."""
    def step(frame: bytes) -> bytes:
        tid, _proto, _length, unit = struct.unpack(">HHHB", frame[:7])
        return mbap_frame((tid + tid_delta) & 0xFFFF, unit, pdu)
    return step


def new_session():
    reader = asyncio.StreamReader()
    return reader, FakeModem(reader)


async def connect(port, reader, modem, *, fresh=False):
    """Aceita a sessão pelo caminho real da classe base (gera nova geração).

    ``fresh``: zera o backoff como o accept endurecido faz; nas TROCAS testadas fica False para
    provar que o abort não gerou backoff.
    """
    if fresh:
        port._clear_unit_backoff()
    task = asyncio.create_task(bridge.BridgePort.accept_remote(port, reader, modem))
    await asyncio.sleep(0)
    return task


async def main():
    port = bridge_runtime.HardenedBridgePort(15991)
    tasks = []

    # 1) Sessão estável: pedido de 2 registradores com resposta de 1 -> nada entregue, sessão fechada.
    r1, m1 = new_session()
    tasks.append(await connect(port, r1, m1))
    gen1 = port.session_generation
    m1.script = [reply(fc03(0x1111))]
    out = await port.transact(1, 1, READ_2)
    assert out == bridge.exception_pdu(3, 11), out
    assert m1.closed and port.remote_writer is None and port.session_generation != gen1
    print("Pedido de 2 registradores com PDU de 1: rejeitado (exceção 11) e sessão encerrada: OK")

    # 2) Resposta correta: entregue; frame atrasado de outro TID antes dela é descartado.
    r2, m2 = new_session()
    tasks.append(await connect(port, r2, m2, fresh=True))
    m2.script = [lambda frame: reply(fc03(9, 9, 9), -1)(frame) + reply(fc03(0x2222, 0x3333))(frame)]
    out = await port.transact(2, 1, READ_2)
    assert out == fc03(0x2222, 0x3333), out
    print("Resposta com a forma pedida entregue; frame atrasado de outro TID descartado: OK")

    # 3) Troca de sessão durante o drain: o pedido foi para o par ANTIGO; a resposta compatível
    #    que chega no reader NOVO não pode ser entregue. Sem backoff, sessão nova intacta.
    r3, m3 = new_session()
    r4, m4 = new_session()

    async def swap_during_drain():
        tasks.append(await connect(port, r4, m4))
        r4.feed_data(mbap_frame(port.next_tid - 1, 1, fc03(0xBAD0, 0xBAD1)))  # "resposta" no novo

    tasks.append(await connect(port, r3, m3))
    m3.drain_hook = swap_during_drain
    out = await port.transact(3, 1, READ_2)
    assert out == bridge.exception_pdu(3, 11), out
    assert port.remote_writer is m4 and not m4.closed, "sessão nova não pode ser fechada"
    assert 1 not in port._unit_backoff_until, port._unit_backoff_until
    assert port.timeouts == 0, port.timeouts
    print("Troca durante o drain: resposta do reader novo NÃO entregue; sem backoff; sessão nova "
          "intacta: OK")

    # Limpa o lixo pré-injetado no reader novo trocando de novo de sessão (operação normal).
    r5, m5 = new_session()
    tasks.append(await connect(port, r5, m5, fresh=True))

    # 4) Troca durante a leitura: o par antigo cai (EOF) e uma sessão nova assume. Nada entregue,
    #    sem backoff do Unit, sessão nova não é fechada; a próxima leitura usa a sessão nova.
    r6, m6 = new_session()
    m5.script = [None]  # o par antigo não responde

    async def swap_later():
        await asyncio.sleep(0.1)
        tasks.append(await connect(port, r6, m6))  # base accept fecha o writer antigo (EOF)

    swapper = asyncio.create_task(swap_later())
    out = await port.transact(4, 1, READ_2)
    await swapper
    assert out == bridge.exception_pdu(3, 11), out
    assert m5.closed and port.remote_writer is m6 and not m6.closed
    assert 1 not in port._unit_backoff_until and port.errors == 1, (port._unit_backoff_until, port.errors)
    m6.script = [reply(fc03(0x4444, 0x5555))]
    out = await port.transact(5, 1, READ_2)
    assert out == fc03(0x4444, 0x5555), out
    print("Troca durante a leitura: nada entregue, sem backoff, sessão nova intacta e usada em "
          "seguida: OK")

    # 5) Exceção Modbus: 2 bytes é entregue; com tamanho errado é rejeitada e fecha a sessão.
    m6.script = [reply(bytes([0x83, 0x02]))]
    assert await port.transact(6, 1, READ_2) == bytes([0x83, 0x02])
    m6.script = [reply(bytes([0x83, 0x02, 0x00]))]
    assert await port.transact(7, 1, READ_2) == bridge.exception_pdu(3, 11)
    assert m6.closed and port.remote_writer is None
    print("Exceção Modbus de 2 bytes entregue; com 3 bytes rejeitada e sessão encerrada: OK")

    # 6) Caminho privilegiado (request_locked): eco FC06/FC16 com outro endereço e tamanho errado.
    r7, m7 = new_session()
    tasks.append(await connect(port, r7, m7, fresh=True))
    write6 = bridge.write_single_pdu(4207, 1)
    write16 = bridge.write_multiple_u32_pdu(4207, 0x01FE0000)
    cases = [
        (write6, struct.pack(">BHH", 6, 4208, 1), "eco FC06"),
        (write16, struct.pack(">BHH", 16, 4208, 2), "eco FC16"),
        (write16, struct.pack(">BHHB", 16, 4207, 2, 0), "16 com 6 bytes"),
        # Q01 rev.22: eco completo (valor no FC06, quantidade no FC16).
        (write6, struct.pack(">BHH", 6, 4207, 2), "eco FC06 com valor diferente"),
        (write16, struct.pack(">BHH", 16, 4207, 1), "eco FC16 com quantidade diferente"),
        (write16, struct.pack(">BHH", 16, 4207, 3), "eco FC16 com quantidade maior"),
        (READ_2, fc03(1, 2, 3), "FC03 com 3 registradores"),
        (READ_2, bytes([3, 4, 0, 1, 0, 2, 0]), "byte count != tamanho"),
    ]
    for request, response, label in cases:
        m7.script = [reply(response)]
        try:
            async with port.remote_lock:
                await port.request_locked(1, request)
            raise AssertionError(f"{label}: deveria rejeitar")
        except ValueError:
            pass
    m7.script = [reply(struct.pack(">BHH", 6, 4207, 1))]
    async with port.remote_lock:
        assert await port.request_locked(1, write6) == struct.pack(">BHH", 6, 4207, 1)
    m7.script = [reply(struct.pack(">BHH", 16, 4207, 2))]
    async with port.remote_lock:
        assert await port.request_locked(1, write16) == struct.pack(">BHH", 16, 4207, 2)
    for request, echo in ((bytes([5]) + struct.pack(">HH", 10, 0xFF00), struct.pack(">BHH", 5, 10, 0x0000)),
                          (bytes([15]) + struct.pack(">HHB", 10, 8, 1) + b"\xff",
                           struct.pack(">BHH", 15, 10, 7))):
        try:
            bridge.validate_response_shape(request, echo)
            raise AssertionError(f"eco FC{request[0]:02d} divergente deveria rejeitar")
        except ValueError:
            pass
    print(f"Caminho privilegiado: {len(cases)} formas erradas rejeitadas; eco correto aceito: OK")

    # 7) BaseBox/IL4 por TCP direto (_ignt_tcp_request): tamanho validado contra o pedido.
    r8, m8 = new_session()
    m8.script = [reply(fc03(7))]
    try:
        await bridge._ignt_tcp_request(r8, m8, 10, 1, READ_2)
        raise AssertionError("BaseBox: 1 registrador para pedido de 2 deveria rejeitar")
    except ValueError:
        pass
    m8.script = [reply(fc03(7, 8))]
    assert await bridge._ignt_tcp_request(r8, m8, 11, 1, READ_2) == fc03(7, 8)
    print("TCP direto BaseBox/IL4: resposta com tamanho errado rejeitada; correta aceita: OK")

    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


asyncio.run(main())
print("RC Geradores resposta MBAP presa à sessão e à forma da requisição (RCG-07 B1): OK")
