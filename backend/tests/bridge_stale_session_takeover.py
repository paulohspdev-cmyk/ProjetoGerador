"""FAB-0114: sessão meio-morta de outro IP não bloqueia a reconexão legítima do modem.

Incidente (FAB-0113, porta 15002, G-152/153/154/167): o modem02 trocou de IP público
(200.233.216.1 -> 187.32.97.126). A sessão antiga estava morta, mas tinha RX recente; a proteção
anti-sequestro recusou 2 reconexões e o modem desistiu do TCP reverso.

Decisão M01 (Q01 rev 80): a conexão nova de outro IP fica EM ESPERA (sem frame, sem recusa)
enquanto a antiga é observada; RX na antiga -> a nova é fechada; pedidos sem resposta, nenhum RX
há mais que RC_BRIDGE_TAKEOVER_IDLE ou fim de RC_BRIDGE_TAKEOVER_HOLD -> antiga fechada, nova
promovida. Uma conexão em espera por porta.

Modem MBAP simulado em memória contra HardenedBridgePort, poller Rapid a cada 0,2 s
(HOLD=10 s e IDLE=5 s aqui para o teste ser rápido; padrões 45/30):
  A) antiga morta com o Rapid consultando: promovida após pedidos sem resposta;
  B) antiga morta com o Unit em backoff de 30 s (nenhum pedido sai): a nova fica em espera, sem
     recusa e sem frame, e é promovida quando a antiga passa de IDLE sem RX (antes: recusada);
  C) antiga saudável: a nova é fechada, a antiga segue servindo;
  D) limite de 1 em espera: outro IP é recusado; o mesmo IP substitui a espera;
  E) a nova desiste durante a espera: nada muda na antiga;
  F) RTU usa o prazo da porta; G) padrões 45/30 cobrem o backoff máximo padrão (30 s).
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
os.environ["RC_BRIDGE_TAKEOVER_HOLD"] = "10"
os.environ["RC_BRIDGE_TAKEOVER_IDLE"] = "5"
for _name in ("RC_RAPID_REMOTE_ALLOWED_NETWORKS", "RC_GATEWAY_ALLOWED_NETWORKS", "RC_RAPID_UNIT_BACKOFF_MAX"):
    os.environ.pop(_name, None)

from app import bridge, bridge_runtime as rt, db  # noqa: E402

db.init_db()
READ_2 = bridge.read_holding_pdu(100, 2)
OLD_IP, NEW_IP, OTHER_IP = "200.233.216.1", "187.32.97.126", "187.32.1.9"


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


class Harness:
    def __init__(self, port_number: int, poll: bool = True):
        self.port = rt.HardenedBridgePort(port_number)
        self.old = Modem(0x1111, OLD_IP)
        self.tasks = []
        self.results: list[tuple[float, bytes]] = []
        self.stop = asyncio.Event()
        self.poll = poll

    async def start(self):
        self.tasks.append(asyncio.create_task(self.port.accept_remote(self.old.reader, self.old)))
        await asyncio.sleep(0.05)
        self.poll_task = asyncio.create_task(self._poller())
        await asyncio.sleep(0.6)
        assert self.results and self.results[-1][1] == fc03(0x1111, 0x1111), self.results[-1:]
        if not self.poll:
            self.stop.set()
            await self.poll_task

    async def _poller(self):
        while not self.stop.is_set():
            try:
                self.results.append((time.monotonic(), await self.port.transact(1, 1, READ_2)))
            except Exception as exc:  # noqa: BLE001
                self.results.append((time.monotonic(), repr(exc).encode()))
            await asyncio.sleep(0.2)

    def connect(self, modem):
        self.tasks.append(asyncio.create_task(self.port.accept_remote(modem.reader, modem)))

    async def wait(self, predicate, limit):
        started = time.monotonic()
        while time.monotonic() - started < limit:
            if predicate():
                return time.monotonic() - started
            await asyncio.sleep(0.05)
        return None

    def stats(self):
        return self.port.metrics_snapshot()[0]["sessions"]

    async def finish(self):
        self.stop.set()
        if not self.poll_task.done():
            await self.poll_task
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)


def takeover(**values):
    base = {"probed": 0, "replacedDead": 0, "keptAlive": 0, "candidateGone": 0, "heldReplaced": 0, "heldRejected": 0}
    return {**base, **values}


async def main():
    # A) antiga morta, Rapid consultando.
    h = Harness(15994)
    await h.start()
    h.old.alive = False
    new = Modem(0x2222, NEW_IP)
    h.connect(new)
    took = await h.wait(lambda: h.port.remote_writer is new, 5)
    assert took is not None and took <= 0.8 + 0.5 + 0.6 and h.old.closed and not new.closed, (took, h.old.closed)
    await asyncio.sleep(0.6)
    assert h.results[-1][1] == fc03(0x2222, 0x2222), h.results[-1:]
    assert h.stats()["staleTakeover"] == takeover(probed=1, replacedDead=1), h.stats()
    assert h.stats()["rejected"]["activeProtected"] == 0
    await h.finish()
    print(f"A) antiga morta com o Rapid consultando: nova promovida em {took:.2f}s, dado da nova entregue: OK")

    # B) antiga morta e Unit em backoff de 30 s: nenhum pedido sai durante a espera.
    h = Harness(15995)
    await h.start()
    h.old.alive = False
    h.port._unit_backoff_until[1] = asyncio.get_running_loop().time() + 30.0
    sent_before = len(h.old.frames)
    last_rx = h.port.last_rx_at
    new = Modem(0x2222, NEW_IP)
    h.connect(new)
    await asyncio.sleep(3.0)
    assert not new.closed and h.port.remote_writer is h.old, "nova recusada/promovida cedo demais"
    assert new.frames == [] and len(h.old.frames) == sent_before, (new.frames, len(h.old.frames) - sent_before)
    assert h.stats()["rejected"]["activeProtected"] == 0
    took = await h.wait(lambda: h.port.remote_writer is new, 6)
    assert took is not None and h.old.closed, took
    idle_at_promotion = time.time() - last_rx
    assert 5 <= idle_at_promotion <= 7.5, idle_at_promotion  # IDLE=5 s + granularidade de 1 s
    await asyncio.sleep(0.6)
    assert h.results[-1][1] == fc03(0x2222, 0x2222), h.results[-1:]  # aceite limpa o backoff
    assert h.stats()["staleTakeover"] == takeover(probed=1, replacedDead=1), h.stats()
    await h.finish()
    print(f"B) Unit em backoff de 30 s: nova em espera sem recusa nem frame, promovida com {idle_at_promotion:.1f}s sem RX: OK")

    # C) antiga saudável.
    h = Harness(15996)
    await h.start()
    new = Modem(0x2222, NEW_IP)
    h.connect(new)
    took = await h.wait(lambda: new.closed, 3)
    assert took is not None and took < 1.0 and not h.old.closed and h.port.remote_writer is h.old, took
    assert new.frames == []
    await asyncio.sleep(0.5)
    assert h.results[-1][1] == fc03(0x1111, 0x1111), h.results[-1:]
    assert h.stats()["staleTakeover"] == takeover(probed=1, keptAlive=1), h.stats()
    assert h.stats()["rejected"]["activeProtected"] == 1 and h.stats()["replaced"] == 0
    await h.finish()
    print(f"C) antiga saudável: nova fechada em {took:.2f}s, antiga segue servindo: OK")

    # D) limite de 1 em espera.
    h = Harness(15997)
    await h.start()
    h.old.alive = False
    h.port._unit_backoff_until[1] = asyncio.get_running_loop().time() + 30.0
    first = Modem(0x2222, NEW_IP)
    h.connect(first)
    await asyncio.sleep(0.5)
    intruder = Modem(0x3333, OTHER_IP)
    h.connect(intruder)
    assert await h.wait(lambda: intruder.closed, 2) is not None, "segunda conexão de outro IP não recusada"
    retry = Modem(0x2222, NEW_IP)
    h.connect(retry)
    assert await h.wait(lambda: first.closed, 2) is not None, "espera antiga do mesmo IP não substituída"
    assert await h.wait(lambda: h.port.remote_writer is retry, 8) is not None
    s = h.stats()["staleTakeover"]
    assert s["heldRejected"] == 1 and s["heldReplaced"] == 1 and s["replacedDead"] == 1, s
    assert intruder.frames == [] and first.frames == []
    await h.finish()
    print("D) 1 em espera por porta: outro IP recusado; o mesmo IP substitui a espera e é promovido: OK")

    # E) a nova desiste durante a espera.
    h = Harness(15998)
    await h.start()
    h.port._unit_backoff_until[1] = asyncio.get_running_loop().time() + 30.0
    h.old.alive = False
    new = Modem(0x2222, NEW_IP)
    h.connect(new)
    await asyncio.sleep(0.5)
    new.close()
    assert await h.wait(lambda: h.stats()["staleTakeover"]["candidateGone"] == 1, 2) is not None, h.stats()
    assert h.port.remote_writer is h.old and not h.old.closed
    await h.finish()
    print("E) nova desiste durante a espera: sessão antiga intocada: OK")

    # F) RTU: pedidos sem resposta usam o prazo RTU da porta; RX = viva.
    rtu = rt.HardenedRtuBridgePort(15999)
    rtu.remote_writer = Modem(0, OLD_IP)
    rtu.last_rx_at = int(time.time())
    rtu.rtu_timeout = 0.6
    candidate = Modem(0, NEW_IP)

    async def tx_only():
        for _ in range(10):
            rtu.bytes_tx += 8
            await asyncio.sleep(0.15)

    feeder = asyncio.create_task(tx_only())
    started = time.monotonic()
    verdict, detail = await rtu._probe_protected_session(candidate)
    took = time.monotonic() - started
    feeder.cancel()
    assert verdict == "dead" and 1.0 <= took <= 1.6, (verdict, detail, took)

    async def reply():
        await asyncio.sleep(0.3)
        rtu.bytes_rx += 9

    feeder = asyncio.create_task(reply())
    verdict, _detail = await rtu._probe_protected_session(candidate)
    await feeder
    assert verdict == "alive", verdict
    print(f"F) RTU: pedidos sem resposta -> morta em {took:.2f}s (prazo 0,6 + 0,5); RX -> viva: OK")


asyncio.run(main())

# G) padrões: janela de 45 s cobre o backoff máximo padrão (30 s); IDLE padrão 30 s.
import subprocess  # noqa: E402
import sys  # noqa: E402

_env = {k: v for k, v in os.environ.items() if not k.startswith("RC_BRIDGE_TAKEOVER") and k != "RC_RAPID_UNIT_BACKOFF_MAX"}
_proc = subprocess.run(
    [sys.executable, "-c", "from app import bridge_runtime as r; print(r.TAKEOVER_HOLD_SECONDS, r.TAKEOVER_IDLE_SECONDS, r.UNIT_BACKOFF_MAX)"],
    cwd=Path(__file__).resolve().parents[1], env=_env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120,
)
hold, idle, backoff = (float(x) for x in _proc.stdout.strip().splitlines()[-1].split())
assert (hold, idle, backoff) == (45.0, 30.0, 30.0) and hold > backoff, _proc.stdout
print("G) padrões: espera 45 s > backoff máximo 30 s; sem RX por 30 s = morta: OK")
print("RC Geradores sessão meio-morta não bloqueia reconexão do modem (FAB-0114): OK")
