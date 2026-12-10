"""RCG-07 N05/L01: reconexão do modem MBAP não deixa o Unit sem dado (critério H01: <= 2 s).

Achado N05 (FAB-0085): reconexão durante uma leitura em voo deixava o Unit em backoff de 30 s
na sessão nova (medido 30,1 s e 59 exceções 11). Aqui um poller Rapid (a cada 0,2 s) roda
contra o HardenedBridgePort com modem simulado em memória, nas três formas de reconexão:
  A) sessão nova assume com leitura em voo na antiga (mesmo IP, troca durante a leitura);
  B) a antiga cai (EOF) sem substituta; polls dão erro; depois a nova conecta;
  C) a antiga para de responder (timeouts/backoff exponencial); depois a nova conecta.
Medida: do aceite do peer novo ao primeiro dado íntegro entregue ao Rapid: <= 2 s.
Também: referências ao reader antigo soltas ao encerrar a sessão (Q01 rev.25).
"""

import asyncio
import os
import struct
import tempfile
import time
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-mbap-reconnect-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "rec.db")
os.environ["RC_RAPID_BRIDGE_TIMEOUT"] = "0.8"

from app import bridge, bridge_runtime as rt, db  # noqa: E402

db.init_db()
READ_2 = bridge.read_holding_pdu(100, 2)
POLL = 0.2
LIMIT = 2.0


def fc03(*registers: int) -> bytes:
    return bytes([3, 2 * len(registers)]) + b"".join(struct.pack(">H", r) for r in registers)


class Modem:
    """Modem MBAP simulado: responde ao TID recebido enquanto ``alive``."""

    def __init__(self, value: int, ip: str = "10.0.0.9"):
        self.reader = asyncio.StreamReader()
        self.value = value
        self.alive = True
        self.closed = False
        self.ip = ip

    def write(self, data: bytes) -> None:
        if self.closed or not self.alive:
            return
        tid, _p, _l, unit = struct.unpack(">HHHB", data[:7])
        payload = bridge.mbap(tid, unit, fc03(self.value, self.value))
        asyncio.get_running_loop().call_later(0.02, self._feed, payload)

    def _feed(self, payload: bytes) -> None:
        if not self.closed:
            self.reader.feed_data(payload)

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
        return (self.ip, 40000) if name == "peername" else default


async def scenario(label: str, before_new) -> float:
    port = rt.HardenedBridgePort(15993)
    old = Modem(0x1111)
    tasks = [asyncio.create_task(port.accept_remote(old.reader, old))]
    await asyncio.sleep(0.05)
    results: list[tuple[float, bytes]] = []
    stop = asyncio.Event()

    async def poller():
        while not stop.is_set():
            results.append((time.monotonic(), await port.transact(1, 1, READ_2)))
            await asyncio.sleep(POLL)

    poll_task = asyncio.create_task(poller())
    await asyncio.sleep(0.5)
    assert results and results[-1][1] == fc03(0x1111, 0x1111), results[-1]
    await before_new(port, old)
    new = Modem(0x2222)
    accepted_at = time.monotonic()
    tasks.append(asyncio.create_task(port.accept_remote(new.reader, new)))
    deadline = accepted_at + 10
    first_ok = None
    while time.monotonic() < deadline and first_ok is None:
        await asyncio.sleep(0.05)
        first_ok = next((t for t, r in results if t >= accepted_at and r == fc03(0x2222, 0x2222)), None)
    stop.set()
    await poll_task
    assert first_ok is not None, f"{label}: nenhum dado da sessão nova em 10 s"
    latency = first_ok - accepted_at
    wrong = [r for t, r in results if t >= accepted_at and r == fc03(0x1111, 0x1111)]
    assert not wrong, f"{label}: dado da sessão antiga entregue após o aceite da nova"
    assert latency <= LIMIT, f"{label}: 1º dado em {latency:.2f}s (> {LIMIT}s)"
    assert 1 not in port._unit_backoff_until or port._unit_backoff_until[1] <= time.monotonic()
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    print(f"{label}: 1º dado íntegro {latency:.2f}s após o aceite (limite {LIMIT}s): OK")
    return latency


async def swap_in_flight(port, old):
    old.alive = False  # a leitura seguinte fica em voo na sessão antiga
    await asyncio.sleep(POLL + 0.1)


async def drop_first(port, old):
    old.close()  # EOF: sem substituta por 1 s
    await asyncio.sleep(1.0)


async def silent_first(port, old):
    old.alive = False  # timeouts e backoff exponencial na sessão antiga
    await asyncio.sleep(2.0)


async def forget_refs():
    port = rt.HardenedRtuBridgePort(15994)
    modem = Modem(1)
    port.remote_reader, port.remote_writer = modem.reader, modem
    port._rtu_state_reader = modem.reader
    port._rtu_pending_write_reader = modem.reader
    port._rtu_stale = {1: {(3, 2)}}
    await port.clear_remote()
    assert port._rtu_state_reader is None and port._rtu_pending_write_reader is None
    assert port._rtu_stale == {}
    print("Sessão RTU encerrada: referências ao reader antigo soltas: OK")


async def main():
    await scenario("A) troca com leitura em voo na sessão antiga", swap_in_flight)
    await scenario("B) sessão antiga cai (EOF) e a nova conecta 1 s depois", drop_first)
    await scenario("C) sessão antiga muda (timeouts) e a nova conecta", silent_first)
    await forget_refs()


asyncio.run(main())
print("RC Geradores reconexão MBAP sem buraco de telemetria (RCG-07 N05/L01): OK")
