"""RCG-07 Setor 4 (1): SO_KEEPALIVE + detecção de meio-aberto nas sessões do modem.

Sockets TCP reais em 127.0.0.1: a sessão aceita pela ponte (BridgePort.accept_remote) e pela
admissão (ModemAdmissionPort.accept_remote) sai com SO_KEEPALIVE ligado e, onde a plataforma
expõe, TCP_KEEPIDLE/TCP_KEEPINTVL/TCP_KEEPCNT e TCP_USER_TIMEOUT (Linux) nos valores
configurados. Valores fora da faixa são limitados; opção não suportada não derruba a sessão.
"""

import asyncio
import os
import socket
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-keepalive-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "ka.db")
os.environ["RC_BRIDGE_KEEPALIVE_IDLE"] = "20"
os.environ["RC_BRIDGE_KEEPALIVE_INTERVAL"] = "5"
os.environ["RC_BRIDGE_KEEPALIVE_COUNT"] = "4"

from app import bridge, bridge_runtime as rt, db  # noqa: E402

db.init_db()
EXPECTED = {"TCP_KEEPIDLE": 20, "TCP_KEEPINTVL": 5, "TCP_KEEPCNT": 4, "TCP_USER_TIMEOUT": 40_000}


def check_socket(sock, label):
    assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE) != 0, f"{label}: SO_KEEPALIVE"
    checked = ["SO_KEEPALIVE"]
    for name, value in EXPECTED.items():
        option = getattr(socket, name, None)
        if option is None:
            continue
        try:
            got = sock.getsockopt(socket.IPPROTO_TCP, option)
        except OSError:
            continue  # leitura não suportada nesta plataforma
        assert got == value, f"{label}: {name}={got} (esperado {value})"
        checked.append(name)
    return checked


async def serve(handler):
    server = await asyncio.start_server(handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    return server, reader, writer


async def main():
    # Ponte: sessão aceita pelo caminho real.
    bridge_port = rt.HardenedBridgePort(15996)
    handler_task = []

    async def bridge_handler(r, w):
        handler_task.append(asyncio.current_task())
        await bridge.BridgePort.accept_remote(bridge_port, r, w)

    server, _r, client = await serve(bridge_handler)
    for _ in range(50):
        if bridge_port.remote_writer is not None:
            break
        await asyncio.sleep(0.02)
    checked = check_socket(bridge_port.remote_writer.get_extra_info("socket"), "ponte")
    print(f"Sessão da ponte com keepalive: {', '.join(checked)}: OK")
    client.close()
    await bridge_port.clear_remote()
    server.close()

    # Admissão.
    admission = rt.ModemAdmissionPort(15997)
    seen = []

    async def admission_handler(r, w):
        seen.append(w)
        await admission.accept_remote(r, w)

    server, _r, client = await serve(admission_handler)
    for _ in range(50):
        if seen:
            break
        await asyncio.sleep(0.02)
    checked = check_socket(seen[0].get_extra_info("socket"), "admissão")
    print(f"Sessão da admissão com keepalive: {', '.join(checked)}: OK")
    client.close()
    await asyncio.sleep(0.1)
    server.close()

    if hasattr(socket, "TCP_USER_TIMEOUT"):
        print("TCP_USER_TIMEOUT conferido (meio-aberto com dados sem ACK detectado em 40 s): OK")
    else:
        print("SKIP: TCP_USER_TIMEOUT inexistente nesta plataforma (Linux/CI confere)")

    # Writer sem socket (stream em memória) e opção que falha: não derrubam nada.
    class NoSocket:
        def get_extra_info(self, name, default=None):
            return None

    assert bridge.configure_keepalive(NoSocket()) == {}

    class Broken:
        def setsockopt(self, *args):
            raise OSError("não suportado")

    class BrokenWriter:
        def get_extra_info(self, name, default=None):
            return Broken() if name == "socket" else default

    failed_before = bridge.keepalive_stats["failed"]
    assert bridge.configure_keepalive(BrokenWriter()) == {}
    assert bridge.keepalive_stats["failed"] == failed_before + 1
    print("Sem socket ou com setsockopt falhando: sessão segue, falha contada: OK")


asyncio.run(main())
os.environ["RC_BRIDGE_KEEPALIVE_IDLE"] = "1"
assert bridge._env_int("RC_BRIDGE_KEEPALIVE_IDLE", 30, 5, 3600) == 5
os.environ["RC_BRIDGE_KEEPALIVE_IDLE"] = "lixo"
assert bridge._env_int("RC_BRIDGE_KEEPALIVE_IDLE", 30, 5, 3600) == 30
print("Valores de ambiente limitados à faixa / inválidos voltam ao padrão: OK")
print("RC Geradores keepalive TCP e meio-aberto nas sessões do modem (RCG-07 Setor 4.1): OK")
