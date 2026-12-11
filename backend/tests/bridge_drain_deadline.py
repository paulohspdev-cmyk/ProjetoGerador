"""RCG-07 Setor 4 (2) / I1: prazo em todo drain e na fila do lock da porta.

Achado I1 (FAB-0088): o drain do envio ao modem não tinha prazo; com o primeiro drain retido,
o segundo Unit ficava bloqueado indefinidamente no lock comum da porta. Aqui, sem rede:
  1) drain do modem retido: a transação termina em ~DRAIN_TIMEOUT, só a sessão é abortada,
     e o 2º Unit em fila recebe resposta (não fica pendurado);
  2) lock da porta retido por um comando longo: a leitura Rapid volta com exceção 6 (ocupado)
     em ~QUEUE_TIMEOUT, sem enviar nada;
  3) caminho RTU (leitura Rapid) e caminho privilegiado: drain retido -> DrainTimeout;
  4) cliente Rapid local que não lê: drain com prazo, transport abortado.
"""

import asyncio
import os
import struct
import tempfile
import time
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-drain-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "drain.db")
os.environ["RC_BRIDGE_DRAIN_TIMEOUT"] = "1"
os.environ["RC_BRIDGE_QUEUE_TIMEOUT"] = "1"
os.environ["RC_RAPID_BRIDGE_TIMEOUT"] = "1"
os.environ["RC_RAPID_BRIDGE_TIMEOUT_15999"] = "1"
os.environ["RC_RAPID_RTU_QUIET_MS"] = "50"

from app import bridge, bridge_runtime as rt, db  # noqa: E402

db.init_db()
READ_1 = bridge.read_holding_pdu(100, 1)


class Transport:
    def __init__(self, owner):
        self.owner = owner
        self.aborted = False

    def abort(self):
        self.aborted = True
        self.owner.closed = True
        self.owner.reader.feed_eof()


class StuckModem:
    """Writer cujo drain nunca termina (peer não lê / janela TCP cheia)."""

    def __init__(self):
        self.reader = asyncio.StreamReader()
        self.closed = False
        self.sent = []
        self.transport = Transport(self)

    def write(self, data):
        self.sent.append(bytes(data))

    async def drain(self):
        await asyncio.Event().wait()

    def is_closing(self):
        return self.closed

    def close(self):
        self.transport.abort()

    async def wait_closed(self):
        return None

    def get_extra_info(self, name, default=None):
        return ("10.0.0.5", 40000) if name == "peername" else default


def attach(port, modem):
    port.remote_reader, port.remote_writer = modem.reader, modem
    port.remote_peer = ("10.0.0.5", 40000)
    port.session_generation += 1


async def main():
    # 1) Drain retido: 1º Unit termina no prazo; 2º Unit em fila não fica pendurado.
    port = rt.HardenedBridgePort(15998)
    modem = StuckModem()
    attach(port, modem)
    started = time.monotonic()
    first, second = await asyncio.gather(port.transact(1, 1, READ_1), port.transact(2, 2, READ_1))
    elapsed = time.monotonic() - started
    assert first == bridge.exception_pdu(3, 11), first
    assert second in (bridge.exception_pdu(3, 11), bridge.exception_pdu(3, 6)), second
    assert modem.transport.aborted and port.remote_writer is None
    assert elapsed < 3.0, elapsed
    assert bridge.drain_stats["timeouts"] >= 1
    print(f"Drain retido: 1º Unit encerrado no prazo, sessão abortada, 2º Unit respondido; "
          f"total {elapsed:.2f}s (< 3 s): OK")

    # 2) Lock retido por comando longo: leitura Rapid volta com exceção 6 sem enviar nada.
    modem2 = StuckModem()
    attach(port, modem2)
    port._clear_unit_backoff()
    queued_before = port.queue_timeouts
    await port.remote_lock.acquire()
    started = time.monotonic()
    out = await port.transact(3, 1, READ_1)
    waited = time.monotonic() - started
    port.remote_lock.release()
    assert out == bridge.exception_pdu(3, 6) and modem2.sent == [] and port.queue_timeouts == queued_before + 1, out
    assert 0.9 <= waited < 2.0, waited
    assert port.snapshot()["queueTimeouts"] == port.queue_timeouts
    print(f"Fila do lock retida: exceção 6 (ocupado) em {waited:.2f}s, nada enviado: OK")

    # 2b) Q01 rev.29 / H06: 32 pedidos simultâneos com o lock retido. No máximo 8 esperam; os
    #     outros 24 recebem exceção 6 IMEDIATA, sem entrar na fila e sem envio.
    modem3 = StuckModem()
    attach(port, modem3)
    port._clear_unit_backoff()
    rejected_before = port.queue_full_rejections
    await port.remote_lock.acquire()
    peak = []
    tasks = [asyncio.create_task(port.transact(100 + i, 1, READ_1)) for i in range(32)]
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    peak.append(port.queue_waiters)
    immediate = [t for t in tasks if t.done()]
    assert port.queue_waiters == 8, port.queue_waiters
    assert len(immediate) == 24 and all(t.result() == bridge.exception_pdu(3, 6) for t in immediate)
    assert port.queue_full_rejections == rejected_before + 24
    results = await asyncio.gather(*tasks)
    port.remote_lock.release()
    assert all(r == bridge.exception_pdu(3, 6) for r in results) and modem3.sent == []
    assert port.queue_waiters == 0
    snap = port.snapshot()
    assert snap["queueLimit"] == 8 and snap["queueFullRejections"] == port.queue_full_rejections
    print("32 pedidos simultâneos: 8 na fila, 24 com exceção 6 imediata (sem fila e sem envio); "
          "métrica queueFullRejections=24: OK")

    # 2c) Q01 rev.30 — handoff: 1 em uso + 8 esperando; o dono libera e, ANTES de o 1º waiter
    #     readquirir o lock, chegam 12 pedidos. A ocupação nunca passa de 1 + 8.
    class SlowModem(StuckModem):
        async def drain(self):
            return None

        def write(self, data):
            self.sent.append(bytes(data))
            tid, _p, _l, unit = struct.unpack(">HHHB", data[:7])
            payload = bridge.mbap(tid, unit, bytes([3, 2, 0, 7]))
            asyncio.get_running_loop().call_later(0.05, self.reader.feed_data, payload)

    modem4 = SlowModem()
    attach(port, modem4)
    port._clear_unit_backoff()
    rejected_before = port.queue_full_rejections
    peak = [0]

    async def watch():
        while True:
            peak[0] = max(peak[0], port.queue_occupancy)
            await asyncio.sleep(0)

    watcher = asyncio.create_task(watch())
    first_wave = [asyncio.create_task(port.transact(200 + i, 1, READ_1)) for i in range(9)]
    for _ in range(3):
        await asyncio.sleep(0)
    assert port.queue_occupancy == 9 and port.queue_waiters == 8, (port.queue_occupancy, port.queue_waiters)
    # As 12 chegadas são criadas DENTRO do release do dono: rodam antes de o 1º waiter acordar e
    # readquirir o lock (janela do handoff em que lock.locked() é False).
    second_wave = []
    real_release = port.remote_lock.release

    def release_and_flood():
        del port.remote_lock.release  # volta ao método da classe
        second_wave.extend(asyncio.create_task(port.transact(300 + i, 1, READ_1)) for i in range(12))
        real_release()

    port.remote_lock.release = release_and_flood
    while len(second_wave) < 12:
        await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert port.queue_occupancy <= 9, port.queue_occupancy
    results = await asyncio.gather(*first_wave, *second_wave)
    watcher.cancel()
    assert peak[0] <= 9, f"ocupação chegou a {peak[0]} (limite 1 + 8)"
    rejected = port.queue_full_rejections - rejected_before
    assert rejected >= 11, rejected  # só cabe 1 vaga liberada pelo 1º
    assert results.count(bytes([3, 2, 0, 7])) == 21 - rejected
    print(f"Handoff com 12 chegadas: ocupação máxima {peak[0]} (<= 1 + 8), {rejected} rejeitados "
          "com exceção 6 imediata, os admitidos entregues: OK")

    # 2d) Comando segurando o lock (fora do transact): no máximo 8 leituras Rapid esperando.
    await port.remote_lock.acquire()
    rejected_before = port.queue_full_rejections
    held = [asyncio.create_task(port.transact(400 + i, 1, READ_1)) for i in range(12)]
    for _ in range(3):
        await asyncio.sleep(0)
    assert port.queue_waiters == 8 and port.queue_full_rejections - rejected_before == 4
    port.remote_lock.release()
    await asyncio.gather(*held)
    print("Comando segurando o lock: 8 leituras na fila, 4 rejeitadas: OK")

    # 3) RTU: leitura Rapid e caminho privilegiado com drain retido -> DrainTimeout, sessão abortada.
    rtu_port = rt.HardenedRtuBridgePort(15999)
    for label, call in (
        ("leitura RTU", lambda: rtu_port.request_locked(1, READ_1)),
        ("privilegiado RTU", lambda: rtu_port._icnt_privileged_request_locked(1, READ_1)),
    ):
        stuck = StuckModem()
        attach(rtu_port, stuck)
        rtu_port._rtu_session_state()
        rtu_port._rtu_dirty = False
        started = time.monotonic()
        try:
            async with rtu_port.remote_lock:
                await call()
            raise AssertionError(f"{label}: deveria expirar")
        except bridge.DrainTimeout:
            pass
        assert stuck.transport.aborted and time.monotonic() - started < 2.0, label
    print("RTU (leitura e privilegiado): drain retido -> DrainTimeout no prazo, sessão abortada: OK")

    # 4) Cliente Rapid local que não lê: drain do envio com prazo, transport abortado.
    client = StuckModem()
    started = time.monotonic()
    try:
        await bridge.drain_with_deadline(client, "porta local teste")
        raise AssertionError("drain local deveria expirar")
    except bridge.DrainTimeout:
        pass
    assert client.transport.aborted and time.monotonic() - started < 2.0
    print("Cliente local que não lê: drain com prazo e transport abortado: OK")


asyncio.run(main())
print("RC Geradores prazo em drain e na fila da porta (RCG-07 Setor 4.2 / I1): OK")
