"""Regressão RCG-06 B01/A06: parada de listener com cliente conectado e falha isolada por porta.

B01: no Python >= 3.12.1, Server.wait_closed() espera todas as conexões caírem. A parada de
uma porta com modem (ou Rapid) conectado não pode bloquear a reconciliação inteira.
A06: uma porta que falha ao abrir (EADDRINUSE etc.) não pode derrubar as demais.

Teste isolado: sockets em 127.0.0.1, banco temporário, sem modem/VM de produção.
"""

import asyncio
import os
import socket
import tempfile
import time
from pathlib import Path

temporary = tempfile.TemporaryDirectory(prefix="rc-bridge-stop-")
data_dir = Path(temporary.name)
os.environ["RC_DATA_DIR"] = str(data_dir)
os.environ["RC_DB_FILE"] = str(data_dir / "bridge-stop.db")
os.environ["RC_RAPID_REMOTE_BIND"] = "127.0.0.1"
os.environ["RC_RAPID_LOCAL_BIND"] = "127.0.0.1"
os.environ["RC_RAPID_LOCAL_OFFSET"] = "1"
os.environ["RC_RAPID_REQUIRE_ALLOWLIST"] = "1"
os.environ["RC_RAPID_REMOTE_ALLOWED_CIDRS"] = "127.0.0.1/32"
os.environ["RC_RAPID_BRIDGE_STOP_TIMEOUT"] = "2"
os.environ.pop("RC_MODEM_ADMISSION_PORTS", None)

from app import bridge, bridge_runtime as runtime, db, platform_store  # noqa: E402

db.init_db()
platform_store.init_platform_db()

STOP_BUDGET = 6.0  # segundos; antes da correção a parada não terminava enquanto o cliente vivesse


def free_port_pair() -> int:
    """Porta P livre com P+1 também livre (offset local = 1)."""
    for _ in range(200):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        if port >= 65535:
            continue
        try:
            with socket.socket() as a, socket.socket() as b:
                a.bind(("127.0.0.1", port))
                b.bind(("127.0.0.1", port + 1))
            return port
        except OSError:
            continue
    raise RuntimeError("sem par de portas livres")


async def connect(port: int):
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    return reader, writer


async def wait_until(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return False


async def timed_stop(item, label: str) -> float:
    started = time.monotonic()
    try:
        await asyncio.wait_for(item.stop(), STOP_BUDGET)
    except TimeoutError:
        raise AssertionError(f"{label}: stop() travou com cliente conectado (B01)") from None
    return time.monotonic() - started


async def b01_bridge_port_with_modem_and_rapid():
    port = free_port_pair()
    item = runtime.HardenedBridgePort(port)
    await item.start()
    modem_reader, modem_writer = await connect(port)
    rapid_reader, rapid_writer = await connect(item.local_port)
    assert await wait_until(lambda: item.remote_writer is not None), "modem não foi aceito"
    await asyncio.sleep(0.1)  # sessão local do Rapid entra em accept_local
    elapsed = await timed_stop(item, "HardenedBridgePort")
    assert item.remote_server is None and item.local_server is None
    assert item.remote_writer is None
    # Os clientes devem ver o fim da conexão (EOF ou reset), sem ficarem órfãos.
    for reader in (modem_reader, rapid_reader):
        try:
            data = await asyncio.wait_for(reader.read(1), 2.0)
        except ConnectionError:
            data = b""
        assert data == b"", "cliente continuou conectado após stop()"
    for writer in (modem_writer, rapid_writer):
        writer.close()
    # A porta tem de poder ser reaberta (troca de framing reabre a mesma porta).
    again = runtime.HardenedBridgePort(port)
    await again.start()
    await again.stop()
    print(f"B01 bridge com modem+Rapid conectados: stop em {elapsed:.2f}s")


async def b01_admission_port_with_modem():
    port = free_port_pair()
    item = runtime.ModemAdmissionPort(port)
    await item.start()
    _reader, writer = await connect(port)
    assert await wait_until(lambda: len(item._writers) == 1), "modem não entrou na admissão"
    elapsed = await timed_stop(item, "ModemAdmissionPort")
    assert item.server is None and not item._writers
    writer.close()
    print(f"B01 admissão com modem conectado: stop em {elapsed:.2f}s")


async def a06_reconcile_isolates_failed_port():
    busy_port = free_port_pair()
    ok_port = free_port_pair()
    while ok_port in (busy_port, busy_port + 1) or ok_port + 1 == busy_port:
        ok_port = free_port_pair()
    blocker = socket.socket()
    blocker.bind(("127.0.0.1", busy_port))
    blocker.listen()

    generators = [
        {"id": "g-busy", "tag": "BUSY", "unit": 1, "enabled": 1,
         "transport": "reverse_tcp", "listen_port": busy_port},
        {"id": "g-ok", "tag": "OK", "unit": 1, "enabled": 1,
         "transport": "reverse_tcp", "listen_port": ok_port},
    ]
    original_list = db.list_generators
    original_framing = runtime._remote_framing_for_generator
    original_status = runtime.write_status
    db.list_generators = lambda: [dict(g) for g in generators]
    runtime._remote_framing_for_generator = lambda _g: runtime.FRAMING_MODBUS_TCP
    runtime.write_status = lambda _enabled: None
    try:
        await runtime.reconcile_once()  # antes da correção: OSError propagava e matava a bridge
        assert ok_port in bridge.bridges, "porta saudável não subiu por causa da porta ocupada"
        assert busy_port not in bridge.bridges, "porta ocupada não pode constar como ativa"
        await runtime.reconcile_once()  # segunda passada continua tolerante (retentativa)
        assert ok_port in bridge.bridges and busy_port not in bridge.bridges
        blocker.close()
        await runtime.reconcile_once()  # porta liberada: retentativa sobe sem restart
        assert busy_port in bridge.bridges, "porta liberada não foi retomada"
    finally:
        blocker.close()
        db.list_generators = original_list
        runtime._remote_framing_for_generator = original_framing
        runtime.write_status = original_status
        for port in list(bridge.bridges):
            await bridge.bridges.pop(port).stop()
    print("A06 porta ocupada isolada; demais portas sobem; retomada após liberar: OK")


async def main():
    await b01_bridge_port_with_modem_and_rapid()
    await b01_admission_port_with_modem()
    await a06_reconcile_isolates_failed_port()


asyncio.run(main())
print("RC Geradores bridge stop/isolamento por porta (B01/A06): OK")
