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


async def b01_second_bind_failure_with_modem_attempt():
    """Q01 #273: falha no SEGUNDO bind (porta local) com modem tentando entrar."""
    port = free_port_pair()
    item = runtime.HardenedBridgePort(port)
    original = asyncio.start_server
    attempts = []

    async def flaky_start_server(callback, host=None, port_arg=None, **kwargs):
        if port_arg == item.local_port:
            # Modem chega entre os dois binds; antes da correção o listener remoto já
            # aceitava e o rollback esperava wait_closed() com o modem conectado.
            try:
                _r, w = await asyncio.wait_for(asyncio.open_connection("127.0.0.1", port), 3.0)
                attempts.append("conectou")
                w.close()
            except (OSError, TimeoutError):
                attempts.append("recusado")
            raise OSError(98, "porta local ocupada (simulada)")
        return await original(callback, host, port_arg, **kwargs)

    asyncio.start_server = flaky_start_server
    try:
        started = time.monotonic()
        try:
            await asyncio.wait_for(item.start(), STOP_BUDGET)
            raise AssertionError("start() deveria falhar no segundo bind")
        except TimeoutError:
            raise AssertionError("start() travou no rollback do segundo bind (Q01 #273)") from None
        except OSError:
            pass
        elapsed = time.monotonic() - started
    finally:
        asyncio.start_server = original
    assert attempts == ["recusado"], f"listener remoto aceitou antes do segundo bind: {attempts}"
    assert item.remote_server is None and item.local_server is None
    again = runtime.HardenedBridgePort(port)  # porta remota foi liberada
    await again.start()
    await again.stop()
    print(f"Q01 falha no segundo bind com modem tentando entrar: erro em {elapsed:.2f}s, nada aceito")


async def deliver_stream_to(handler):
    """Entrega ao handler um stream real (lado servidor) e devolve o lado cliente."""
    delivered = asyncio.get_running_loop().create_future()

    async def on_connect(reader, writer):
        task = asyncio.ensure_future(handler(reader, writer))
        delivered.set_result(task)
        await task

    aux = await asyncio.start_server(on_connect, "127.0.0.1", 0)
    aux_port = aux.sockets[0].getsockname()[1]
    client_reader, client_writer = await asyncio.open_connection("127.0.0.1", aux_port)
    task = await asyncio.wait_for(delivered, 3.0)
    return aux, task, client_reader, client_writer


async def assert_closed_on_entry(item, handler, label, registered):
    aux, task, client_reader, client_writer = await deliver_stream_to(handler)
    try:
        await asyncio.wait_for(task, 3.0)
    except TimeoutError:
        raise AssertionError(f"{label}: handler não retornou após stop()") from None
    try:
        data = await asyncio.wait_for(client_reader.read(1), 2.0)
    except ConnectionError:
        data = b""
    assert data == b"", f"{label}: stream aceito após stop() ficou aberto"
    assert not registered(), f"{label}: stream aceito após stop() foi registrado"
    client_writer.close()
    aux.close()
    await aux.wait_closed()


async def closing_window_streams_are_closed():
    """Q01 #273: stream entregue a handler depois do início do stop() é fechado na entrada."""
    port = free_port_pair()
    item = runtime.HardenedBridgePort(port)
    await item.start()
    await item.stop()
    await assert_closed_on_entry(item, item.accept_remote, "ponte/remoto", lambda: item.remote_writer is not None)
    await assert_closed_on_entry(item, item.accept_local, "ponte/local", lambda: bool(item.local_writers))

    port = free_port_pair()
    admission = runtime.ModemAdmissionPort(port)
    await admission.start()
    await admission.stop()
    await assert_closed_on_entry(admission, admission.accept_remote, "admissão", lambda: bool(admission._writers))
    print("Q01 janela de stop: streams entregues após o stop são fechados e não registrados: OK")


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
    await b01_second_bind_failure_with_modem_attempt()
    await closing_window_streams_are_closed()
    await a06_reconcile_isolates_failed_port()


asyncio.run(main())
print("RC Geradores bridge stop/isolamento por porta (B01/A06): OK")

# RCG-07 Setor 4 (1): keepalive TCP nas sessões do modem (processo separado).
import subprocess as _ka_subprocess  # noqa: E402
import sys as _ka_sys  # noqa: E402

_ka = _ka_subprocess.run(
    [_ka_sys.executable, str(Path(__file__).resolve().parent / "bridge_keepalive.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_ka_subprocess.PIPE,
    stderr=_ka_subprocess.STDOUT, text=True, timeout=180, check=False,
)
assert _ka.returncode == 0, _ka.stdout
print("Keepalive TCP nas sessões do modem (RCG-07 Setor 4.1): OK")

# FAB-0102: socket morto por keepalive (ETIMEDOUT) encerra a sessão sem congelar o loop.
_etimedout = _ka_subprocess.run(
    [_ka_sys.executable, str(Path(__file__).resolve().parent / "bridge_etimedout_keepalive.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_ka_subprocess.PIPE,
    stderr=_ka_subprocess.STDOUT, text=True, timeout=180, check=False,
)
assert _etimedout.returncode == 0, _etimedout.stdout
print("Socket morto (ETIMEDOUT) encerra a sessão sem congelar a bridge (FAB-0102): OK")

# RCG-07 Setor 4 (2) / I1: prazo em drain e na fila da porta (processo separado).
_i1 = _ka_subprocess.run(
    [_ka_sys.executable, str(Path(__file__).resolve().parent / "bridge_drain_deadline.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_ka_subprocess.PIPE,
    stderr=_ka_subprocess.STDOUT, text=True, timeout=180, check=False,
)
assert _i1.returncode == 0, _i1.stdout
print("Prazo em drain e na fila da porta (RCG-07 Setor 4.2 / I1): OK")

# RCG-07 Setor 4 (3) / I2-M03-N09: admissão sem resíduo (processo separado).
_i2 = _ka_subprocess.run(
    [_ka_sys.executable, str(Path(__file__).resolve().parent / "bridge_admission_residue.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_ka_subprocess.PIPE,
    stderr=_ka_subprocess.STDOUT, text=True, timeout=180, check=False,
)
assert _i2.returncode == 0, _i2.stdout
print("Admissão sem resíduo e _attempts com expiração (RCG-07 Setor 4.3): OK")

# RCG-07 Setor 4 (4) / H08: SQLite e status fora do event loop (processo separado).
_h08 = _ka_subprocess.run(
    [_ka_sys.executable, str(Path(__file__).resolve().parent / "bridge_persistence_off_loop.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_ka_subprocess.PIPE,
    stderr=_ka_subprocess.STDOUT, text=True, timeout=300, check=False,
)
assert _h08.returncode == 0, _h08.stdout
print("SQLite e status fora do event loop (RCG-07 Setor 4.4 / H08): OK")

# RCG-07 FAB-0091(d): sd_notify READY/WATCHDOG/STOPPING (processo separado: monkeypatch do main).
import subprocess as _sd_subprocess  # noqa: E402
import sys as _sd_sys  # noqa: E402

_sd = _sd_subprocess.run(
    [_sd_sys.executable, str(Path(__file__).resolve().parent / "bridge_sd_notify.py")],
    cwd=Path(__file__).resolve().parents[1],
    stdout=_sd_subprocess.PIPE,
    stderr=_sd_subprocess.STDOUT,
    text=True,
    timeout=180,
    check=False,
)
assert _sd.returncode == 0, _sd.stdout
print("sd_notify da bridge (RCG-07 FAB-0091 d): OK")

# RCG-07 Setor 4 (6) / L02: erro de um gerador/porta não congela o status (processo separado).
_l02 = _ka_subprocess.run(
    [_ka_sys.executable, str(Path(__file__).resolve().parent / "bridge_status_isolation.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_ka_subprocess.PIPE,
    stderr=_ka_subprocess.STDOUT, text=True, timeout=180, check=False,
)
assert _l02.returncode == 0, _l02.stdout
print("Status isolado por gerador/porta (RCG-07 Setor 4.6 / L02): OK")

# RCG-07 Setor 4 (7) / I4: parada dos sockets de controle com prazo (processo separado).
_i4 = _ka_subprocess.run(
    [_ka_sys.executable, str(Path(__file__).resolve().parent / "bridge_control_stop.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_ka_subprocess.PIPE,
    stderr=_ka_subprocess.STDOUT, text=True, timeout=180, check=False,
)
assert _i4.returncode == 0, _i4.stdout
print("Parada dos sockets de controle com prazo (RCG-07 Setor 4.7 / I4): OK")

# Q01 rev.40: parada com comando em curso responde explicitamente (processo separado).
_i4c = _ka_subprocess.run(
    [_ka_sys.executable, str(Path(__file__).resolve().parent / "bridge_control_stop_command.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_ka_subprocess.PIPE,
    stderr=_ka_subprocess.STDOUT, text=True, timeout=180, check=False,
)
assert _i4c.returncode == 0, _i4c.stdout
print("Parada com comando em curso: indeterminate/notSent explícitos (Q01 rev.40): OK")

# Q01 rev.41: IG4 LAB no mesmo diário de comandos (processo separado).
_lab = _ka_subprocess.run(
    [_ka_sys.executable, str(Path(__file__).resolve().parent / "bridge_ig4_lab_journal.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_ka_subprocess.PIPE,
    stderr=_ka_subprocess.STDOUT, text=True, timeout=180, check=False,
)
assert _lab.returncode == 0, _lab.stdout
print("IG4 LAB no diário de comandos (Q01 rev.41): OK")

# RCG-07 Setor 4 (8) / P4: log de conexão perdida sem repetição (processo separado).
_p4 = _ka_subprocess.run(
    [_ka_sys.executable, str(Path(__file__).resolve().parent / "bridge_loss_log.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_ka_subprocess.PIPE,
    stderr=_ka_subprocess.STDOUT, text=True, timeout=180, check=False,
)
assert _p4.returncode == 0, _p4.stdout
print("Log de conexão perdida sem repetição (RCG-07 Setor 4.8 / P4): OK")

# RCG-07 Setor 4 (9) / RK05: admissão com >= 1000 portas (processo separado).
_rk05 = _ka_subprocess.run(
    [_ka_sys.executable, str(Path(__file__).resolve().parent / "bridge_admission_scale.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_ka_subprocess.PIPE,
    stderr=_ka_subprocess.STDOUT, text=True, timeout=300, check=False,
)
assert _rk05.returncode == 0, _rk05.stdout
print("Admissão com >= 1000 portas (RCG-07 Setor 4.9 / RK05): OK")

# RCG-07 Setor 4 (10): métricas do contrato v1 no status (processo separado).
_mv1 = _ka_subprocess.run(
    [_ka_sys.executable, str(Path(__file__).resolve().parent / "bridge_metrics_v1.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_ka_subprocess.PIPE,
    stderr=_ka_subprocess.STDOUT, text=True, timeout=180, check=False,
)
assert _mv1.returncode == 0, _mv1.stdout
print("Métricas do contrato v1 no status (RCG-07 Setor 4.10): OK")

# FAB-0106 A3: frames descartados não inundam o log nem prendem a sessão (processo separado).
_dlf = _ka_subprocess.run(
    [_ka_sys.executable, str(Path(__file__).resolve().parent / "bridge_discard_log_flood.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_ka_subprocess.PIPE,
    stderr=_ka_subprocess.STDOUT, text=True, timeout=180, check=False,
)
assert _dlf.returncode == 0, _dlf.stdout
print("Frames descartados sem inundar o log (FAB-0106 A3): OK")
