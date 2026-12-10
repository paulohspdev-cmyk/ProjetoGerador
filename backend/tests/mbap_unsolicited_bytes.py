"""RCG-07 N03: bytes não solicitados no MBAP são descartados com contador, sem derrubar a sessão.

Achado N03 (FAB-0085): um heartbeat/registro do modem (ou qualquer byte) chegando entre
transações era lido como cabeçalho MBAP da próxima resposta -> ValueError -> sessão derrubada
e backoff (impede identificação por pacote de registro). Aqui, modem simulado em memória:
  1) heartbeat ASCII entre polls: descartado antes do envio; resposta entregue; sessão mantida;
  2) vários pedaços + resposta MBAP atrasada de TID antigo no buffer: tudo descartado;
  3) bytes de formato desconhecido NO MEIO da transação: enquadramento perdido -> só esta
     sessão é encerrada (contador framingLosses); a sessão seguinte funciona;
  4) contadores no snapshot.
"""

import asyncio
import os
import struct
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-mbap-unsolicited-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "uns.db")
os.environ["RC_RAPID_BRIDGE_TIMEOUT"] = "0.8"

from app import bridge, bridge_runtime as rt, db  # noqa: E402

db.init_db()
READ_2 = bridge.read_holding_pdu(100, 2)


def fc03(*registers: int) -> bytes:
    return bytes([3, 2 * len(registers)]) + b"".join(struct.pack(">H", r) for r in registers)


class Modem:
    def __init__(self, value: int):
        self.reader = asyncio.StreamReader()
        self.value = value
        self.closed = False
        self.before_reply = b""  # bytes injetados ANTES da resposta (meio da transação)

    def write(self, data: bytes) -> None:
        tid, _p, _l, unit = struct.unpack(">HHHB", data[:7])
        payload = self.before_reply + bridge.mbap(tid, unit, fc03(self.value, self.value))
        self.before_reply = b""
        asyncio.get_running_loop().call_later(0.02, self.reader.feed_data, payload)

    async def drain(self) -> None:
        return None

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
        return ("10.0.0.7", 40000) if name == "peername" else default


async def main():
    port = rt.HardenedBridgePort(15995)
    modem = Modem(0x1234)
    tasks = [asyncio.create_task(port.accept_remote(modem.reader, modem))]
    await asyncio.sleep(0.05)
    ok = fc03(0x1234, 0x1234)
    assert await port.transact(1, 1, READ_2) == ok

    # 1) Heartbeat ASCII entre polls.
    modem.reader.feed_data(b"www.usr.cn")
    await asyncio.sleep(0.05)
    assert await port.transact(2, 1, READ_2) == ok
    assert port.remote_writer is modem and not modem.closed
    assert port.unsolicited_events == 1 and port.unsolicited_bytes == 10
    print("Heartbeat entre polls descartado antes do envio; resposta entregue; sessão mantida: OK")

    # 2) Pedaços binários + resposta MBAP atrasada de TID antigo no buffer.
    modem.reader.feed_data(b"\x00\x01\x02REG:864000000000000")
    modem.reader.feed_data(bridge.mbap(7, 1, fc03(0xDEAD, 0xBEEF)))
    await asyncio.sleep(0.05)
    assert await port.transact(3, 1, READ_2) == ok
    assert port.remote_writer is modem and port.unsolicited_events == 2
    assert port.timeouts == 0 and port.errors == 0
    print("Registro binário + resposta MBAP atrasada no buffer: descartados; resposta correta: OK")

    # 3) Bytes desconhecidos no MEIO da transação: só esta sessão é invalidada.
    modem.before_reply = b"\xff\xfe\xfd\xfc\xfb\xfa\xf9"
    assert await port.transact(4, 1, READ_2) == bridge.exception_pdu(3, 11)
    assert modem.closed and port.remote_writer is None and port.framing_losses == 1
    modem2 = Modem(0x5678)
    tasks.append(asyncio.create_task(port.accept_remote(modem2.reader, modem2)))
    await asyncio.sleep(0.05)
    assert await port.transact(5, 1, READ_2) == fc03(0x5678, 0x5678)
    print("Bytes desconhecidos no meio da transação: só esta sessão encerrada (framingLosses=1); "
          "sessão seguinte entrega dados: OK")

    # 4) Contadores no snapshot.
    snap = port.snapshot()
    assert snap["unsolicitedEvents"] == 2 and snap["unsolicitedBytes"] > 10 and snap["framingLosses"] == 1, snap
    print("Contadores unsolicitedEvents/unsolicitedBytes/framingLosses no snapshot: OK")
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


asyncio.run(main())
print("RC Geradores bytes não solicitados no MBAP (RCG-07 N03): OK")
