"""RCG-07 Setor 4 (7) / I4 (H09): parada dos sockets de controle sem depender dos clientes.

Achado I4 (FAB-0088): o encerramento geral fazia server.close() + server.wait_closed() nos
sockets Unix de controle ANTES do stop das portas; com Python >= 3.12.1 o wait_closed espera
todas as conexões ativas, então um cliente preso segurava o SIGTERM. H09: SIGTERM limpa
listeners, sockets de controle e status em <= 10 s, 0 sockets órfãos.

A lógica de parada é genérica (servidor asyncio); no Windows é exercitada com um servidor TCP
local usando o handler REAL do controle; o socket AF_UNIX real roda no CI Linux.
"""

import asyncio
import json
import os
import socket
import sys
import tempfile
import time
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-ctlstop-", ignore_cleanup_errors=True)
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "ctl.db")
os.environ["RC_RAPID_CONTROL_SOCKET"] = str(Path(tmp.name) / "control.sock")
os.environ["RC_BRIDGE_CONTROL_STOP_TIMEOUT"] = "2"

from app import bridge, db  # noqa: E402

db.init_db()
assert bridge.CONTROL_STOP_TIMEOUT == 2.0


async def tcp_server(name, handler):
    server = await asyncio.start_server(bridge.tracked_control_handler(name, handler), "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def main():
    # (0) Referência do problema: close + wait_closed com cliente preso (handler real, que espera
    #     a linha por 5 s) só termina quando o cliente/handler desiste.
    server, port = await tcp_server("ref", bridge.handle_control)
    _r, w = await asyncio.open_connection("127.0.0.1", port)
    await asyncio.sleep(0.1)
    started = time.monotonic()
    server.close()
    await server.wait_closed()
    old_s = time.monotonic() - started
    w.close()
    print(f"Referência (close + wait_closed, cliente preso): {old_s:.2f} s")

    # (1) Cliente preso no handler REAL do controle: parada com prazo, cliente abortado.
    server, port = await tcp_server("controle-t1", bridge.handle_control)
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    await asyncio.sleep(0.1)
    result = await bridge.stop_control_listener(server, "controle-t1")
    assert result["clientsAtStop"] == 1 and result["aborted"] == 1, result
    assert result["elapsedMs"] <= 2000 + 150, result
    got = await asyncio.wait_for(reader.read(), 2)  # EOF/RST: o cliente não fica pendurado
    writer.close()
    if sys.version_info >= (3, 12, 1):
        assert old_s >= 4.0, old_s  # o comportamento antigo realmente dependia do cliente
    print(f"Cliente preso no socket de controle: parada em {result['elapsedMs']:.0f} ms "
          f"(prazo 2000 ms), {result['aborted']} abortado, cliente recebe EOF ({len(got)} B): OK")

    # (2) Cliente terminando um comando: recebe o desfecho dentro da folga (não é abortado).
    async def finishing(reader, writer):
        await reader.readline()
        await asyncio.sleep(0.3)  # executor terminando
        writer.write(b'{"state":"confirmed"}\n')
        await bridge.drain_with_deadline(writer, "teste")
        writer.close()

    server, port = await tcp_server("controle-t2", finishing)
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    writer.write(b"{}\n")
    await writer.drain()
    await asyncio.sleep(0.05)
    result = await bridge.stop_control_listener(server, "controle-t2")
    line = await asyncio.wait_for(reader.readline(), 2)
    writer.close()
    assert json.loads(line) == {"state": "confirmed"}, line
    assert result["finishedInGrace"] == 1 and result["aborted"] == 0, result
    print(f"Cliente terminando comando: desfecho entregue na folga, 0 abortados, "
          f"{result['elapsedMs']:.0f} ms: OK")

    # (3) Handler preso FORA do socket (await eterno) + vários clientes: prazo respeitado.
    forever = asyncio.Event()

    async def stuck(reader, writer):
        await forever.wait()

    server, port = await tcp_server("ig4-lab-t3", stuck)
    conns = [await asyncio.open_connection("127.0.0.1", port) for _ in range(5)]
    await asyncio.sleep(0.1)
    result = await bridge.stop_control_listener(server, "ig4-lab-t3")
    assert result["aborted"] == 5 and result["elapsedMs"] <= 2000 + 150, result
    for _r, w in conns:
        w.close()
    forever.set()
    await asyncio.sleep(0.05)
    print(f"5 clientes com handler preso fora do socket: {result['aborted']} abortados, "
          f"parada em {result['elapsedMs']:.0f} ms: OK")

    # (4) Socket Unix real (Linux/CI): stop_control_server com cliente preso, arquivo removido.
    if hasattr(socket, "AF_UNIX") and hasattr(asyncio, "start_unix_server") and os.name != "nt":
        await bridge.start_control_server()
        path = os.environ["RC_RAPID_CONTROL_SOCKET"]
        _r, w = await asyncio.open_unix_connection(path)
        await asyncio.sleep(0.1)
        started = time.monotonic()
        await bridge.stop_control_server()
        elapsed = time.monotonic() - started
        w.close()
        assert elapsed <= 2.15 and not Path(path).exists(), elapsed
        assert bridge.control_stop_stats["controle"]["aborted"] == 1
        print(f"Socket Unix real: parada em {elapsed * 1000:.0f} ms com cliente preso, arquivo removido: OK")
    else:
        print("SKIP: socket AF_UNIX real (plataforma sem start_unix_server; executa no CI Linux)")


asyncio.run(main())
print("RC Geradores parada dos sockets de controle com prazo (RCG-07 Setor 4.7 / I4): OK")
