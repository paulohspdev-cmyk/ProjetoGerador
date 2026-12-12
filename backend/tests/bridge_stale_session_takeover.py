"""FAB-0114: sessão meio-morta de outro IP não bloqueia a reconexão legítima do modem.

Incidente (FAB-0113, porta 15002, G-152/153/154/167): o modem02 trocou de IP público
(200.233.216.1 -> 187.32.97.126). A sessão antiga estava morta, mas tinha RX recente; a proteção
anti-sequestro recusou 2 reconexões e o modem desistiu do TCP reverso.

Decisão M01 (Q01 rev 81): a conexão nova de outro IP fica EM ESPERA (sem frame, sem recusa)
enquanto a bridge faz uma SONDA ATIVA DE LEITURA na antiga: reenvia a última leitura FC03 que o
Rapid leu com sucesso (mesmo Unit/registrador), ignorando o backoff da Unit; resposta = viva ->
fecha a nova; sem resposta em 2x o prazo (até 2 tentativas) ou erro de socket = morta -> fecha a
antiga e promove a nova. Sem tráfego não é prova. Uma em espera por porta.

Modem MBAP simulado em memória contra HardenedBridgePort, poller Rapid a cada 0,2 s:
  A) antiga saudável e OCIOSA (Rapid parado): 1 leitura de sonda, resposta -> nova fechada;
  B) antiga morta com Unit em backoff de 30 s: sonda sai mesmo assim, 2 sem resposta -> promove;
  C) erro de socket na sonda -> promove na hora;
  D) 1 em espera por porta: outro IP recusado; o mesmo IP substitui a espera;
  E) nenhum frame de escrita sai em nenhum cenário; PDU de escrita na sonda é recusada sem envio;
  F) sem leitura conhecida -> inconclusiva, recusa (nada é tomado sem prova);
  G) RTU: nada enviado (Unit bloqueada) tenta outra Unit; nada enviado em todas -> inconclusiva.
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
        self.reset = False

    def write(self, data: bytes) -> None:
        self.frames.append(bytes(data))
        if self.reset:
            raise ConnectionResetError("RST simulado")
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
    base = {"probed": 0, "replacedDead": 0, "keptAlive": 0, "candidateGone": 0, "heldReplaced": 0,
            "heldRejected": 0, "inconclusive": 0}
    return {**base, **values}


WRITE_FUNCTIONS = {5, 6, 15, 16, 22, 23}
ALL_MODEMS: list = []


def tracked(modem):
    ALL_MODEMS.append(modem)
    return modem


async def main():
    T = rt.bridge.TIMEOUT
    # A) antiga saudável e ociosa: Rapid parado há 1 s, nenhum tráfego.
    h = Harness(15994)
    tracked(h.old)
    await h.start()
    h.stop.set()
    await h.poll_task
    await asyncio.sleep(1.0)
    rapid_pdu = h.old.frames[-1][7:]
    before = len(h.old.frames)
    new = tracked(Modem(0x2222, NEW_IP))
    h.connect(new)
    took = await h.wait(lambda: new.closed, 3)
    assert took is not None and not h.old.closed and h.port.remote_writer is h.old, took
    probe = h.old.frames[before:]
    assert len(probe) == 1 and probe[0][6] == 1 and probe[0][7:] == rapid_pdu, probe
    assert new.frames == []
    assert h.stats()["staleTakeover"] == takeover(probed=1, keptAlive=1), h.stats()
    assert h.stats()["rejected"]["activeProtected"] == 1 and h.stats()["replaced"] == 0
    assert h.port.metrics_snapshot()[0]["requests"]["total"] == len([r for r in h.results]), "sonda contada como pedido do Rapid"
    await h.finish()
    print(f"A) antiga saudável ociosa: 1 leitura FC03 de sonda (mesmo Unit/registrador), resposta -> nova fechada em {took:.2f}s: OK")

    # B) antiga morta com Unit em backoff de 30 s.
    h = Harness(15995)
    tracked(h.old)
    await h.start()
    h.old.alive = False
    h.port._unit_backoff_until[1] = asyncio.get_running_loop().time() + 30.0
    await asyncio.sleep(0.5)
    before = len(h.old.frames)
    new = tracked(Modem(0x2222, NEW_IP))
    h.connect(new)
    took = await h.wait(lambda: h.port.remote_writer is new, 4 * T + 2)
    assert took is not None and h.old.closed and not new.closed, took
    assert took <= 2 * 2 * T + 0.6, took
    probe = h.old.frames[before:]
    assert len(probe) == 2 and all(f[7] == 3 for f in probe), probe  # sonda ignorou o backoff
    await asyncio.sleep(0.6)
    assert h.results[-1][1] == fc03(0x2222, 0x2222), h.results[-1:]
    assert h.stats()["staleTakeover"] == takeover(probed=1, replacedDead=1), h.stats()
    assert h.stats()["rejected"]["activeProtected"] == 0
    await h.finish()
    print(f"B) antiga morta, Unit em backoff de 30 s: 2 leituras de sonda sem resposta -> nova promovida em {took:.2f}s: OK")

    # C) erro de socket na sonda.
    h = Harness(15996)
    tracked(h.old)
    await h.start()
    h.stop.set()
    await h.poll_task
    h.old.reset = True
    new = tracked(Modem(0x2222, NEW_IP))
    h.connect(new)
    took = await h.wait(lambda: h.port.remote_writer is new, 2)
    assert took is not None and took < 0.5 and not new.closed, took
    assert h.stats()["staleTakeover"] == takeover(probed=1, replacedDead=1), h.stats()
    await h.finish()
    print(f"C) erro de socket na sonda: nova promovida em {took:.2f}s: OK")

    # D) 1 em espera por porta.
    h = Harness(15997)
    tracked(h.old)
    await h.start()
    h.old.alive = False
    first = tracked(Modem(0x2222, NEW_IP))
    h.connect(first)
    await asyncio.sleep(0.2)
    intruder = tracked(Modem(0x3333, OTHER_IP))
    h.connect(intruder)
    assert await h.wait(lambda: intruder.closed, 2) is not None, "segunda conexão de outro IP não recusada"
    retry = tracked(Modem(0x2222, NEW_IP))
    h.connect(retry)
    assert await h.wait(lambda: first.closed, 2) is not None, "espera antiga do mesmo IP não substituída"
    assert await h.wait(lambda: h.port.remote_writer is retry, 4 * T + 3) is not None
    st = h.stats()["staleTakeover"]
    assert st["heldRejected"] == 1 and st["heldReplaced"] == 1 and st["replacedDead"] == 1, st
    assert intruder.frames == [] and first.frames == []
    await h.finish()
    print("D) 1 em espera por porta: outro IP recusado; o mesmo IP substitui a espera e é promovido: OK")

    # F) sem leitura conhecida: inconclusiva, recusa (antes de E para contar seus frames também).
    port = rt.HardenedBridgePort(15998)
    old = tracked(Modem(0x1111, OLD_IP))
    task = asyncio.create_task(port.accept_remote(old.reader, old))
    await asyncio.sleep(0.05)
    new = tracked(Modem(0x2222, NEW_IP))
    task2 = asyncio.create_task(port.accept_remote(new.reader, new))
    await asyncio.sleep(0.3)
    assert new.closed and not old.closed and old.frames == []
    assert port.metrics_snapshot()[0]["sessions"]["staleTakeover"] == takeover(probed=1, inconclusive=1)
    for t in (task, task2):
        t.cancel()
    await asyncio.gather(task, task2, return_exceptions=True)
    print("F) sem leitura conhecida: inconclusiva, nada enviado, recusa mantida: OK")

    # E) nenhum frame de escrita saiu; PDU de escrita na sonda é recusada sem envio.
    frames = [f for m in ALL_MODEMS for f in m.frames]
    assert frames and all(f[7] in rt.bridge.READ_FUNCTIONS for f in frames), {f[7] for f in frames}
    assert not any(f[7] in WRITE_FUNCTIONS for f in frames)
    h = Harness(15999)
    await h.start()
    h.stop.set()
    await h.poll_task
    h.port._probe_reads = {1: (bytes([6, 0, 1, 0, 1]), time.monotonic())}
    sent = len(h.old.frames)
    try:
        await h.port._probe_protected_session(Modem(0, NEW_IP))
    except PermissionError:
        pass
    else:
        raise AssertionError("sonda aceitou PDU de escrita")
    assert len(h.old.frames) == sent and not h.port.remote_lock.locked()
    await h.finish()
    print(f"E) {len(frames)} frames enviados aos modems, todos de leitura (FC03/04); PDU de escrita na sonda recusada sem envio: OK")

    # G) RTU: Unit bloqueada (nada enviado) não conta como falha.
    rtu = rt.HardenedRtuBridgePort(16000)
    rtu.remote_writer = Modem(0, OLD_IP)
    rtu.rtu_timeout = 0.3
    now = time.monotonic()
    rtu._probe_reads = {1: (READ_2, now), 2: (READ_2, now - 5)}
    calls = []

    async def blocked_then_dead(unit, pdu):
        calls.append(unit)
        if unit == 1:
            raise rt.RtuUnitBlocked("bloqueada")  # nada enviado
        rtu.bytes_tx += 8
        await asyncio.sleep(10)

    rtu.request_locked = blocked_then_dead
    verdict, detail = await rtu._probe_protected_session(Modem(0, NEW_IP))
    assert verdict == "dead" and calls == [1, 1, 2], (verdict, detail, calls)

    async def always_blocked(unit, pdu):
        raise rt.RtuUnitBlocked("bloqueada")

    rtu.request_locked = always_blocked
    verdict, detail = await rtu._probe_protected_session(Modem(0, NEW_IP))
    assert verdict == "inconclusive", (verdict, detail)

    async def late_garbage(unit, pdu):
        rtu.bytes_tx += 8
        rtu.bytes_rx += 3
        raise rt.RtuCrcError("CRC")

    rtu.request_locked = late_garbage
    verdict, _ = await rtu._probe_protected_session(Modem(0, NEW_IP))
    assert verdict == "alive", verdict
    print("G) RTU: Unit bloqueada tenta a próxima; sem envio -> inconclusiva; bytes de volta -> viva: OK")


asyncio.run(main())
print("RC Geradores sessão meio-morta não bloqueia reconexão do modem (FAB-0114): OK")
