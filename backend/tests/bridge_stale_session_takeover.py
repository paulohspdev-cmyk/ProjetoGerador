"""FAB-0114: sessão meio-morta de outro IP não bloqueia a reconexão legítima do modem.

Incidente (FAB-0113, porta 15002, G-152/153/154/167): o modem02 trocou de IP público
(200.233.216.1 -> 187.32.97.126). A sessão antiga estava morta, mas tinha RX recente (de antes da
troca); a proteção anti-sequestro recusou 2 reconexões ("sessão legítima de outro peer ainda está
ativa") e o modem desistiu do TCP reverso. A bridge só perdeu a antiga ~60 s depois.

Modem MBAP simulado em memória contra HardenedBridgePort, com poller Rapid a cada 0,2 s:
  A) antiga morta (para de responder) e nova de outro IP: a sonda vê pedidos sem resposta além
     do prazo, fecha a antiga e aceita a nova; dado da nova chega ao Rapid;
  B) antiga saudável e nova de outro IP: recusa mantida, antiga segue servindo (anti-sequestro);
  C) antiga sem tráfego do Rapid (inconclusivo): recusa mantida;
  D) nenhuma sonda envia frame extra ao gerador: só os pedidos do Rapid chegam ao modem.
"""

import asyncio
import os
import struct
import tempfile
import time
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-takeover-", ignore_cleanup_errors=True)
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "takeover.db")
os.environ["RC_RAPID_BRIDGE_TIMEOUT"] = "0.8"
os.environ["RC_BRIDGE_TAKEOVER_PROBE"] = "2"
for _name in ("RC_RAPID_REMOTE_ALLOWED_NETWORKS", "RC_GATEWAY_ALLOWED_NETWORKS"):
    os.environ.pop(_name, None)

from app import bridge, bridge_runtime as rt, db  # noqa: E402

db.init_db()
READ_2 = bridge.read_holding_pdu(100, 2)
OLD_IP, NEW_IP = "200.233.216.1", "187.32.97.126"


def fc03(*registers: int) -> bytes:
    return bytes([3, 2 * len(registers)]) + b"".join(struct.pack(">H", r) for r in registers)


class Modem:
    def __init__(self, value: int, ip: str):
        self.reader = asyncio.StreamReader()
        self.value = value
        self.alive = True
        self.closed = False
        self.ip = ip
        self.frames: list[bytes] = []

    def write(self, data: bytes) -> None:
        self.frames.append(bytes(data))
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


async def run(label, *, old_alive: bool, poll: bool, port_number: int):
    port = rt.HardenedBridgePort(port_number)
    old = Modem(0x1111, OLD_IP)
    tasks = [asyncio.create_task(port.accept_remote(old.reader, old))]
    await asyncio.sleep(0.05)
    results: list[tuple[float, bytes]] = []
    stop = asyncio.Event()

    async def poller():
        while not stop.is_set():
            try:
                results.append((time.monotonic(), await port.transact(1, 1, READ_2)))
            except Exception as exc:  # noqa: BLE001 - erro do Rapid durante a troca
                results.append((time.monotonic(), repr(exc).encode()))
            await asyncio.sleep(0.2)

    poll_task = asyncio.create_task(poller())
    await asyncio.sleep(0.6)
    assert results and results[-1][1] == fc03(0x1111, 0x1111), results[-1:]
    if not poll:
        stop.set()
        await poll_task
    old.alive = old_alive
    assert port._active_peer_is_protected(rt.ipaddress.ip_address(NEW_IP), int(time.time()))
    new = Modem(0x2222, NEW_IP)
    started = time.monotonic()
    new_task = asyncio.create_task(port.accept_remote(new.reader, new))
    tasks.append(new_task)
    decided_at = None
    while time.monotonic() - started < 8:
        await asyncio.sleep(0.05)
        if port.remote_writer is new or new.closed:
            decided_at = time.monotonic()
            break
    if poll:
        await asyncio.sleep(0.8)
        stop.set()
        await poll_task
    stats = port.metrics_snapshot()[0]["sessions"]
    stats["_current_is_old"] = port.remote_writer is old
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    return port, old, new, results, started, decided_at, stats


async def main():
    # A) antiga morta.
    port, old, new, results, started, decided_at, stats = await run("A", old_alive=False, poll=True, port_number=15994)
    assert decided_at is not None and not new.closed and old.closed, (new.closed, old.closed)
    assert stats.pop("_current_is_old") is False
    took = decided_at - started
    assert took <= 0.8 + 0.5 + 0.6, took  # prazo da requisição + 0,5 s + folga de polling
    assert stats["staleTakeover"] == {"probed": 1, "replacedDead": 1, "keptAlive": 0, "inconclusive": 0}, stats
    assert stats["rejected"]["activeProtected"] == 0 and stats["replaced"] == 1, stats
    assert any(t >= decided_at and r == fc03(0x2222, 0x2222) for t, r in results), results[-5:]
    print(f"A) sessão antiga morta: substituída em {took:.2f}s, dado da nova entregue ao Rapid: OK")

    # B) antiga saudável.
    port, old, new, results, started, decided_at, stats = await run("B", old_alive=True, poll=True, port_number=15995)
    assert new.closed and not old.closed and stats.pop("_current_is_old"), (new.closed, old.closed)
    assert decided_at - started < 1.0, decided_at - started  # RX da antiga decide rápido
    assert stats["staleTakeover"] == {"probed": 1, "replacedDead": 0, "keptAlive": 1, "inconclusive": 0}, stats
    assert stats["rejected"]["activeProtected"] == 1 and stats["replaced"] == 0, stats
    assert results[-1][1] == fc03(0x1111, 0x1111), results[-1:]
    assert new.frames == [], new.frames  # nada foi enviado ao peer recusado
    print("B) sessão antiga saudável: nova de outro IP recusada, antiga segue servindo: OK")

    # C) sem tráfego do Rapid: inconclusivo.
    port, old, new, results, started, decided_at, stats = await run("C", old_alive=True, poll=False, port_number=15996)
    assert new.closed and not old.closed and stats.pop("_current_is_old")
    assert stats["staleTakeover"] == {"probed": 1, "replacedDead": 0, "keptAlive": 0, "inconclusive": 1}, stats
    assert stats["rejected"]["activeProtected"] == 1, stats
    sent_during_probe = [f for f in old.frames]
    print(f"C) sem pedidos do Rapid na janela ({decided_at - started:.1f}s): inconclusivo, recusa mantida: OK")

    # D) a sonda é passiva: todo frame que chegou ao modem antigo é pedido FC03 do Rapid.
    assert all(f[7] == 3 for f in sent_during_probe), sent_during_probe
    print("D) nenhuma sonda envia frame ao gerador (só pedidos do Rapid): OK")

    # E) RTU: a mesma sonda usa os contadores da porta RTU e o prazo RTU da porta.
    rtu = rt.HardenedRtuBridgePort(15997)
    fake = Modem(0, OLD_IP)
    rtu.remote_writer = fake
    rtu.rtu_timeout = 0.6

    async def rapid_tx_only():
        for _ in range(10):
            rtu.bytes_tx += 8  # pedidos do Rapid saindo, nenhum byte voltando
            await asyncio.sleep(0.15)

    feeder = asyncio.create_task(rapid_tx_only())
    started = time.monotonic()
    verdict, detail = await rtu._probe_protected_session()
    took = time.monotonic() - started
    feeder.cancel()
    assert verdict == "dead" and 1.0 <= took <= 1.6, (verdict, detail, took)  # 0,6 + 0,5 de prazo

    async def rtu_reply():
        await asyncio.sleep(0.3)
        rtu.bytes_tx += 8
        await asyncio.sleep(0.05)
        rtu.bytes_rx += 9

    feeder = asyncio.create_task(rtu_reply())
    verdict, detail = await rtu._probe_protected_session()
    await feeder
    assert verdict == "alive", (verdict, detail)
    print(f"E) RTU: pedidos sem resposta -> morta em {took:.2f}s (prazo RTU 0,6 + 0,5); resposta -> viva: OK")


asyncio.run(main())
print("RC Geradores sessão meio-morta não bloqueia reconexão do modem (FAB-0114): OK")
