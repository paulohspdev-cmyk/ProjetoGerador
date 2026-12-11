"""RCG-07 Setor 4 (4) / N01-M04-I3 (H08): SQLite e status fora do event loop.

Achado N01 (FAB-0085): com outro processo segurando a escrita do SQLite por 3 s, o accept de um
modem parava o loop por 3,04 s (teto 15 s). H08: segurar a escrita por 3 s e 15 s e medir o
atraso do loop com sonda a cada 50 ms: p95 < 20 ms e máximo < 150 ms, inclusive nas injeções;
0 interrupções em portas saudáveis; fila limitada sem perda silenciosa de resultado de comando.

Durante cada injeção (lock EXCLUSIVO numa conexão separada), o loop executa: leituras Rapid numa
porta saudável, accepts de modem (registro de peer), admissão (registro/touch), reconciliação com
publicação de status e um evento de comando. Também: fila de prioridade cheia avisa o chamador;
observações coalescidas/descartadas contadas; falha ao gravar o status não interrompe a passada.
"""

import asyncio
import os
import sqlite3
import statistics
import struct
import tempfile
import threading
import time
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-persist-", ignore_cleanup_errors=True)
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "persist.db")
os.environ["RC_BRIDGE_STATUS_FILE"] = str(Path(tmp.name) / "bridge-status.json")
os.environ["RC_RAPID_REQUIRE_ALLOWLIST"] = "0"
os.environ["RC_RAPID_CONNECT_RATE_LIMIT"] = "1000"
for _name in [k for k in os.environ if k.startswith("RC_RAPID_REMOTE_ALLOWED_CIDRS")]:
    os.environ.pop(_name)  # ambiente próprio, independente de quem encadeia o teste

from app import bridge, bridge_runtime as rt, db  # noqa: E402

db.init_db()
READ_1 = bridge.read_holding_pdu(100, 1)


def hold_write_lock(seconds: float, ready: threading.Event) -> None:
    conn = sqlite3.connect(db.DB_FILE, timeout=1, isolation_level=None)
    conn.execute("BEGIN EXCLUSIVE")
    ready.set()
    time.sleep(seconds)
    conn.execute("COMMIT")
    conn.close()


class Modem:
    def __init__(self, ip="10.0.0.20"):
        self.reader = asyncio.StreamReader()
        self.closed = False
        self.ip = ip

    def write(self, data):
        tid, _p, _l, unit = struct.unpack(">HHHB", data[:7])
        asyncio.get_running_loop().call_later(
            0.005, self.reader.feed_data, bridge.mbap(tid, unit, bytes([3, 2, 0, 42]))
        )

    async def drain(self):
        return None

    def is_closing(self):
        return self.closed

    def close(self):
        self.closed = True
        self.reader.feed_eof()

    async def wait_closed(self):
        while not self.closed:
            await asyncio.sleep(0.01)

    def get_extra_info(self, name, default=None):
        return (self.ip, 40000) if name == "peername" else default


async def injection(seconds: float) -> dict:
    port = rt.HardenedBridgePort(17001)
    # Fora de bridge.bridges: a reconciliação (sem geradores) não deve remover a porta saudável.
    modem = Modem()
    accept_task = asyncio.create_task(port.accept_remote(modem.reader, modem))
    adm = rt.ModemAdmissionPort(17002)
    await asyncio.sleep(0.05)

    lags: list[float] = []
    reads = {"ok": 0, "fail": 0}
    stop = asyncio.Event()

    async def probe():
        loop = asyncio.get_running_loop()
        while not stop.is_set():
            start = loop.time()
            await asyncio.sleep(0.05)
            lags.append((loop.time() - start - 0.05) * 1000)

    async def rapid():
        while not stop.is_set():
            out = await port.transact(1, 1, READ_1)
            reads["ok" if out == bytes([3, 2, 0, 42]) else "fail"] += 1
            await asyncio.sleep(0.1)

    async def peers():
        i = 0
        while not stop.is_set():
            i += 1
            port._record_peer((f"10.9.{i % 200}.{i % 250}", 1), accepted=True, reason="conexão aceita")
            adm._persist(rt.traffic_store.touch_bridge_peer, f"10.8.0.{i % 50}",
                         reason="admission_waiting", now=int(time.time()))
            await asyncio.sleep(0.02)

    async def reconciler():
        while not stop.is_set():
            await rt.reconcile_once()
            # sd_notify (integração f23dbba): portas configuradas lidas do banco numa thread.
            rt.sd_notify_stats["ready"] = True
            await rt.sd_report_degraded_async()
            await asyncio.sleep(0.5)

    ready = threading.Event()
    holder = threading.Thread(target=hold_write_lock, args=(seconds, ready), daemon=True)
    holder.start()
    await asyncio.to_thread(ready.wait, 5)
    tasks = [asyncio.create_task(t()) for t in (probe, rapid, peers, reconciler)]
    command = asyncio.create_task(
        bridge.persist_priority(db.add_event, None, "INFO", f"evento de comando durante lock {seconds}s")
    )
    await asyncio.sleep(seconds + 0.5)
    stop.set()
    await asyncio.gather(*tasks, return_exceptions=True)
    command_result = await asyncio.wait_for(asyncio.gather(command, return_exceptions=True), 30)
    await asyncio.to_thread(holder.join, 30)
    accept_task.cancel()
    await asyncio.gather(accept_task, return_exceptions=True)
    lags.sort()
    return {
        "p95": lags[int(len(lags) * 0.95) - 1],
        "max": lags[-1],
        "median": statistics.median(lags),
        "samples": len(lags),
        "reads": reads,
        "command": command_result[0],
    }


async def main():
    for seconds in (3.0, 15.0):
        r = await injection(seconds)
        assert r["p95"] < 20 and r["max"] < 150, r
        assert r["reads"]["fail"] == 0 and r["reads"]["ok"] >= seconds * 5, r["reads"]
        # O evento de comando NÃO se perde: grava após o lock (3 s) ou volta como erro explícito
        # ao chamador (15 s = timeout do SQLite); nunca descartado em silêncio.
        if seconds < 15:
            assert isinstance(r["command"], int), r["command"]
        else:
            assert isinstance(r["command"], (int, sqlite3.OperationalError)), r["command"]
        print(f"Lock de escrita SQLite {seconds:g}s: atraso do loop p95={r['p95']:.1f} ms "
              f"máx={r['max']:.1f} ms ({r['samples']} sondas de 50 ms); leituras Rapid "
              f"{r['reads']['ok']} ok / 0 falhas; evento de comando: "
              f"{'gravado' if isinstance(r['command'], int) else 'erro explícito ao chamador'}: OK")

    # Fila de prioridade cheia: o chamador recebe PersistenceQueueFull (sem perda silenciosa).
    worker = bridge.PersistenceWorker(priority_limit=2, observation_limit=3)
    gate = threading.Event()
    worker.submit_priority(gate.wait, 5)
    await asyncio.sleep(0.05)  # a thread pega o 1º e fica presa
    worker.submit_priority(lambda: 1)
    worker.submit_priority(lambda: 2)
    try:
        worker.submit_priority(lambda: 3)
        raise AssertionError("fila de prioridade cheia deveria avisar o chamador")
    except bridge.PersistenceQueueFull:
        pass
    # Observações: mesma chave coalesce; além do limite, descarte contado.
    for i in range(10):
        worker.submit_observation(("k", 1), lambda: None)
    for i in range(5):
        worker.submit_observation(("k", i + 2), lambda: None)
    snap = worker.snapshot()
    assert snap["priorityRejected"] == 1 and snap["coalesced"] == 9 and snap["droppedObservations"] == 3, snap
    gate.set()
    print("Fila de prioridade cheia avisa o chamador; observações coalescidas (9) e descartadas "
          "contadas (3): OK")

    # Falha ao gravar o status não interrompe a passada; fica visível em statusPublisher.
    real_file = rt.STATUS_FILE
    blocker = Path(tmp.name) / "arquivo"
    blocker.write_text("x")
    rt.STATUS_FILE = blocker / "status.json"
    errors_before = rt.status_stats["errors"]
    await rt.reconcile_once()
    rt.STATUS_FILE = real_file
    assert rt.status_stats["errors"] == errors_before + 1
    await rt.reconcile_once()
    import json
    published = json.loads(real_file.read_text(encoding="utf-8"))
    assert published["statusPublisher"]["errors"] >= 1 and "persistence" in published
    print("Falha ao gravar o status: passada segue, erro visível em statusPublisher; publicação "
          "volta na passada seguinte: OK")


asyncio.run(main())
print("RC Geradores SQLite e status fora do event loop (RCG-07 Setor 4.4 / H08): OK")

# PersistenceWorker.close drena a fila no fim do processo (FAB-0109): teste encadeado (processo separado, returncode checado).
import subprocess as _fab0109_subprocess  # noqa: E402
import sys as _fab0109_sys  # noqa: E402

_fab0109 = _fab0109_subprocess.run(
    [_fab0109_sys.executable, str(Path(__file__).resolve().parent / "bridge_persistence_close.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_fab0109_subprocess.PIPE,
    stderr=_fab0109_subprocess.STDOUT, text=True, timeout=300, check=False,
)
assert _fab0109.returncode == 0, _fab0109.stdout
print("PersistenceWorker.close drena a fila no fim do processo (FAB-0109): OK")
