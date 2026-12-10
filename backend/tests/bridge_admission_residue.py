"""RCG-07 Setor 4 (3) / I2-M03-N09: admissão sem resíduo e estado por origem com expiração.

Achados: o registro do peer na admissão ficava fora do try (falha do SQLite deixava writer e
peer registrados para sempre); falha no touch derrubava o modem em espera; a rejeição gravava
antes de fechar; _attempts nunca expirava; o listener local não tinha prazo de ociosidade.
Sockets TCP reais em 127.0.0.1, persistência simulada falhando:
  1) registro falha na entrada: modem segue em espera; ao sair, nada fica registrado;
  2) touch falha a cada ciclo: modem NÃO é derrubado; erros contados;
  3) rejeição com registro falhando: conexão fechada mesmo assim;
  4) limite de modems em espera por porta;
  5) _attempts expira por tempo (admissão e ponte);
  6) cliente Rapid local ocioso é desconectado no prazo.
"""

import asyncio
import os
import tempfile
from collections import deque
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-admission-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "adm.db")
os.environ["RC_BRIDGE_ADMISSION_MAX_PEERS"] = "3"
os.environ["RC_BRIDGE_LOCAL_IDLE_TIMEOUT"] = "10"
# Ambiente próprio (independe de quem encadeia o teste).
os.environ["RC_RAPID_REQUIRE_ALLOWLIST"] = "0"
os.environ["RC_RAPID_CONNECT_RATE_LIMIT"] = "100"
for _name in [k for k in os.environ if k.startswith("RC_RAPID_REMOTE_ALLOWED_CIDRS")]:
    os.environ.pop(_name)

from app import bridge, bridge_runtime as rt, db, traffic_store  # noqa: E402

db.init_db()
rt.ADMISSION_READ_CYCLE = 0.1


def boom(*args, **kwargs):
    raise RuntimeError("database is locked")


async def serve(port_obj):
    server = await asyncio.start_server(port_obj.accept_remote, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1]


async def wait_until(predicate, timeout=2.0):
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return predicate()


async def main():
    real_record, real_touch = traffic_store.record_bridge_peer, traffic_store.touch_bridge_peer

    # 1) + 2) Registro e touch falhando: modem segue em espera e não deixa resíduo ao sair.
    traffic_store.record_bridge_peer = boom
    traffic_store.touch_bridge_peer = boom
    adm = rt.ModemAdmissionPort(16001)
    server, port = await serve(adm)
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    assert await wait_until(lambda: len(adm._writers) == 1)
    await asyncio.sleep(0.5)  # ~5 ciclos de touch falhando
    assert len(adm._writers) == 1 and len(adm._peers) == 1, "modem derrubado por falha de persistência"
    assert adm.persistence_errors >= 3, adm.persistence_errors
    writer.write(b"\x01\x02\x03")
    await writer.drain()
    writer.close()
    assert await wait_until(lambda: not adm._writers and not adm._peers), (adm._writers, adm._peers)
    print(f"Registro/touch falhando: modem mantido em espera ({adm.persistence_errors} erros "
          "contados); ao sair, nenhum writer/peer residual: OK")

    # 3) Rejeição com registro falhando: fecha mesmo assim.
    original_networks = adm.allowed_networks
    adm.allowed_networks = [rt.ipaddress.ip_network("10.99.0.0/16")]  # 127.0.0.1 fora
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    data = await asyncio.wait_for(reader.read(10), 2)
    assert data == b"" and adm.rejected_connections == 1 and not adm._writers
    writer.close()
    adm.allowed_networks = original_networks
    print("Rejeição com registro falhando: conexão fechada, nada registrado em memória: OK")

    # 4) Limite de modems em espera (3 por porta neste teste).
    traffic_store.record_bridge_peer, traffic_store.touch_bridge_peer = real_record, real_touch
    clients = []
    for _ in range(3):
        clients.append(await asyncio.open_connection("127.0.0.1", port))
    assert await wait_until(lambda: len(adm._writers) == 3)
    extra_r, extra_w = await asyncio.open_connection("127.0.0.1", port)
    assert await asyncio.wait_for(extra_r.read(10), 2) == b""
    assert len(adm._writers) == 3 and adm.rejected_connections == 2
    for _r, w in clients:
        w.close()
    extra_w.close()
    assert await wait_until(lambda: not adm._writers)
    print("Limite de modems em espera por porta: 4º recusado e fechado: OK")
    server.close()
    await adm.stop()

    # 5) _attempts com expiração por tempo (admissão e ponte).
    for port_obj in (rt.ModemAdmissionPort(16002), rt.HardenedBridgePort(16003)):
        for i in range(500):
            port_obj._attempts[f"10.1.{i // 250}.{i % 250}"] = deque([1000.0])
        port_obj._attempts_pruned_at = 1000.0
        assert port_obj._rate_allowed(rt.ipaddress.ip_address("10.2.0.1"), 1000.0 + 61)
        assert list(port_obj._attempts) == ["10.2.0.1"], len(port_obj._attempts)
    print("_attempts: 500 origens expiradas após a janela de 60 s (admissão e ponte): OK")

    # 6) Cliente Rapid local ocioso desconectado no prazo.
    bridge.LOCAL_IDLE_TIMEOUT = 0.3
    local_port = rt.HardenedBridgePort(16004)
    server = await asyncio.start_server(local_port.accept_local, "127.0.0.1", 0)
    lp = server.sockets[0].getsockname()[1]
    reader, writer = await asyncio.open_connection("127.0.0.1", lp)
    data = await asyncio.wait_for(reader.read(10), 3)
    assert data == b"" and not local_port.local_writers
    writer.close()
    server.close()
    print("Cliente Rapid local ocioso desconectado no prazo: OK")


asyncio.run(main())
print("RC Geradores admissão sem resíduo e estado por origem com expiração (RCG-07 Setor 4.3): OK")
