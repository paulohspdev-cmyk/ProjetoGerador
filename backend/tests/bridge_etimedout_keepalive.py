"""FAB-0102: socket morto por keepalive (ETIMEDOUT) não pode congelar a bridge (watchdog 10:48).

Causa-raiz (FAB-0100 §9): no Python 3.11+ ``OSError(ETIMEDOUT)`` é ``TimeoutError``, a mesma classe
de ``asyncio.TimeoutError``. O ``except TimeoutError`` da admissão tratava o socket morto como
"ciclo sem dados" e repetia; o StreamReader guarda a exceção e a relevanta na hora, sem ceder o
loop: ~100k voltas/s, watchdog sem WATCHDOG=1 e ~3 GB em 30 s (traceback crescendo no reader).

Aqui o reader de cada ponto recebe ``TimeoutError(ETIMEDOUT)`` como o kernel entrega
(``connection_lost`` -> ``set_exception``). Para cada ponto: a sessão é encerrada em < 0,5 s,
o loop segue respondendo (tick a cada 10 ms, maior lacuna medida), memória estável e o
traceback guardado no reader não cresce. Pontos:
  1) admissão (bridge_runtime accept_remote), modem em espera e modem já morto ao entrar;
  2) drenagem RTU (_drain_rtu_until_quiet);
  3) leitura de frame RTU (_read_rtu_frame: base de resposta, sonda e privilegiado);
  4) transação RTU do Rapid (HardenedRtuBridgePort.transact): sessão fechada, não "timeout";
  5) sonda de Unit bloqueado (_rtu_liveness_probe);
  6) etapa RTU privilegiada (ICNT/IG4 LAB);
  7) transação MBAP (HardenedBridgePort) e 8) BridgePort base (bridge.py);
  9) cliente BaseBox (_ignt_tcp_request_raw);
 10) prazo comum do wait_for continua sendo timeout (sem regressão).
Loop congelado por > 3 s: o watchdog do teste encerra o processo com falha (código antigo).
"""

import asyncio
import errno
import gc
import os
import struct
import tempfile
import threading
import time
import tracemalloc
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-etimedout-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "etimedout.db")
os.environ["RC_RAPID_REQUIRE_ALLOWLIST"] = "0"
os.environ["RC_RAPID_CONNECT_RATE_LIMIT"] = "1000"
os.environ["RC_RAPID_BRIDGE_TIMEOUT"] = "0.6"
os.environ["RC_RAPID_RTU_QUIET_MS"] = "100"
for _name in [k for k in os.environ if k.startswith("RC_RAPID_REMOTE_ALLOWED_CIDRS")]:
    os.environ.pop(_name)

from app import bridge, bridge_runtime as rt, db  # noqa: E402

db.init_db()
READ_1 = bridge.read_holding_pdu(100, 1)
FREEZE_LIMIT = 3.0


def etimedout() -> TimeoutError:
    return TimeoutError(errno.ETIMEDOUT, "Connection timed out")


def rtu(unit: int, pdu: bytes) -> bytes:
    return rt._rtu_frame(unit, pdu)


def fc03(*registers: int) -> bytes:
    data = b"".join(struct.pack(">H", r) for r in registers)
    return bytes([3, len(data)]) + data


class Modem:
    """Modem simulado. ``die_on_write``: o socket morre (ETIMEDOUT) logo após o envio."""

    def __init__(self, ip="10.50.1.11", die_on_write=False):
        self.reader = asyncio.StreamReader()
        self.ip = ip
        self.die_on_write = die_on_write
        self.sent: list[bytes] = []
        self.closed = False

    def die(self):
        self.reader.set_exception(etimedout())

    def write(self, data: bytes) -> None:
        self.sent.append(bytes(data))
        if self.die_on_write:
            asyncio.get_running_loop().call_later(0.02, self.die)

    async def drain(self) -> None:
        return None

    def is_closing(self) -> bool:
        return self.closed

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        while not self.closed:  # como um socket real: só volta quando fechado
            await asyncio.sleep(0.01)

    def get_extra_info(self, name, default=None):
        return (self.ip, 40000) if name == "peername" else default


def tb_len(exc) -> int:
    n, tb = 0, getattr(exc, "__traceback__", None)
    while tb is not None:
        n, tb = n + 1, tb.tb_next
    return n


def attach_rtu(port, modem):
    port.remote_reader, port.remote_writer = modem.reader, modem
    port.remote_peer = (modem.ip, 40000)
    port.session_generation += 1
    port._rtu_session_state()


state = {"tick": time.monotonic(), "max_gap": 0.0}


def freeze_watchdog():
    while True:
        time.sleep(0.2)
        gap = time.monotonic() - state["tick"]
        if gap > FREEZE_LIMIT:
            traced = tracemalloc.get_traced_memory()[0] / 1e6 if tracemalloc.is_tracing() else 0.0
            print(f"FALHA: event loop congelado há {gap:.1f}s (laço sem yield); memória rastreada "
                  f"{traced:.0f} MB", flush=True)
            os._exit(3)


async def ticker():
    last = time.monotonic()
    while True:
        await asyncio.sleep(0.01)
        now = time.monotonic()
        state["max_gap"] = max(state["max_gap"], now - last)
        state["tick"] = last = now


async def measured(label, coro, *, expect=None):
    """Roda um ponto; exige fim rápido, loop responsivo e memória estável."""
    gc.collect()
    state["max_gap"] = 0.0
    mem0 = tracemalloc.get_traced_memory()[0]
    started = time.monotonic()
    result = exc = None
    try:
        result = await asyncio.wait_for(coro, 5)
    except Exception as error:  # noqa: BLE001 - classificado abaixo
        exc = error
    elapsed = time.monotonic() - started
    gc.collect()
    grown = (tracemalloc.get_traced_memory()[0] - mem0) / 1e6
    if expect is not None:
        assert isinstance(exc, expect), f"{label}: esperado {expect.__name__}, veio {exc!r}"
    elif exc is not None:
        raise AssertionError(f"{label}: exceção inesperada {exc!r}") from exc
    assert elapsed < 0.5, f"{label}: {elapsed:.2f}s para encerrar"
    assert state["max_gap"] < 0.5, f"{label}: loop parado {state['max_gap']:.2f}s"
    assert grown < 2.0, f"{label}: memória cresceu {grown:.1f} MB"
    print(f"{label}: encerrado em {elapsed * 1000:.0f} ms, maior lacuna do loop "
          f"{state['max_gap'] * 1000:.0f} ms, memória {grown:+.2f} MB: OK")
    return result, exc


async def main():
    tracemalloc.start()
    threading.Thread(target=freeze_watchdog, daemon=True).start()
    tick_task = asyncio.create_task(ticker())

    # 1) Admissão: modem em espera morre por keepalive; e modem já morto ao entrar.
    for already_dead in (False, True):
        adm = rt.ModemAdmissionPort(16101)
        modem = Modem()
        if already_dead:
            modem.die()

        async def admission():
            task = asyncio.create_task(adm.accept_remote(modem.reader, modem))
            await asyncio.sleep(0.05)
            if not already_dead:
                assert len(adm._writers) == 1, "modem deveria estar em espera"
                modem.die()
            await task

        await measured(f"Admissão ({'já morto' if already_dead else 'em espera'})", admission())
        assert modem.closed and not adm._writers and not adm._peers, (adm._writers, adm._peers)
        assert tb_len(modem.reader.exception()) <= 10, tb_len(modem.reader.exception())

    # 2) Drenagem RTU.
    port = rt.HardenedRtuBridgePort(15995)
    modem = Modem()
    attach_rtu(port, modem)
    modem.die()
    await measured("Drenagem RTU", port._drain_rtu_until_quiet(modem.reader, modem),
                   expect=bridge.SocketSessionLost)

    # 3) Leitura de frame RTU (base da resposta, da sonda e do privilegiado).
    deadline = asyncio.get_running_loop().time() + 0.6
    await measured("Frame RTU", port._read_rtu_frame(modem.reader, deadline),
                   expect=bridge.SocketSessionLost)
    assert tb_len(modem.reader.exception()) <= 10

    # 4) Transação RTU do Rapid: socket morre após o envio -> sessão fechada, não "timeout".
    port = rt.HardenedRtuBridgePort(15996)
    modem = Modem(die_on_write=True)
    attach_rtu(port, modem)
    result, _ = await measured("Transação RTU (Rapid)", port.transact(1, 1, READ_1))
    assert result == bridge.exception_pdu(3, 11), result
    assert port.remote_reader is None and modem.closed, "sessão morta deveria ser encerrada"
    assert port.timeouts == 0, f"socket morto contado como timeout ({port.timeouts})"
    assert 1 not in port._rtu_stale, "socket morto não pode bloquear o Unit como 'sem resposta'"

    # 5) Sonda de Unit bloqueado.
    port = rt.HardenedRtuBridgePort(15997)
    modem = Modem(die_on_write=True)
    attach_rtu(port, modem)
    port._rtu_stale[1] = {(3, 2)}
    result, _ = await measured("Sonda RTU de Unit bloqueado", port.transact(1, 1, READ_1))
    assert port.rtu_liveness_probes == 1 and result == bridge.exception_pdu(3, 11), result
    assert port.remote_reader is None and port.rtu_probe_expired == 0

    # 6) Etapa RTU privilegiada (ICNT / IG4 LAB).
    port = rt.HardenedRtuBridgePort(15998)
    modem = Modem(die_on_write=True)
    attach_rtu(port, modem)

    async def privileged():
        async with port.remote_lock:
            return await port._icnt_privileged_request_locked(1, READ_1)

    await measured("Etapa RTU privilegiada", privileged(), expect=bridge.SocketSessionLost)
    assert port.remote_reader is None and modem.closed

    # 7) MBAP (HardenedBridgePort) e 8) BridgePort base.
    for label, cls in (("Transação MBAP (HardenedBridgePort)", rt.HardenedBridgePort),
                       ("Transação MBAP (BridgePort base)", bridge.BridgePort)):
        port = cls(15999)
        modem = Modem(die_on_write=True)
        session = asyncio.create_task(port.accept_remote(modem.reader, modem))
        await asyncio.sleep(0.05)
        assert port.remote_reader is modem.reader
        result, _ = await measured(label, port.transact(1, 1, READ_1))
        assert result == bridge.exception_pdu(3, 11), result
        assert port.remote_reader is None and modem.closed, f"{label}: sessão morta mantida"
        assert port.timeouts == 0, f"{label}: socket morto contado como timeout"
        session.cancel()
        await asyncio.gather(session, return_exceptions=True)

    # 9) Cliente BaseBox.
    modem = Modem()
    modem.die()
    await measured("Cliente BaseBox", bridge._ignt_tcp_request_raw(modem.reader, modem, 7, 1, READ_1),
                   expect=ConnectionError)

    # 10) Prazo comum continua timeout: reader vivo e mudo.
    quiet = asyncio.StreamReader()
    try:
        await bridge.read_with_deadline(quiet, 0.05, quiet.read, 10)
    except bridge.SocketSessionLost as exc:
        raise AssertionError("prazo comum virou socket morto") from exc
    except TimeoutError:
        pass
    else:
        raise AssertionError("deveria expirar")
    print("Prazo comum do wait_for (reader vivo e mudo) continua timeout: OK")

    tick_task.cancel()
    await asyncio.gather(tick_task, return_exceptions=True)


asyncio.run(main())
tmp.cleanup()
print("RC Geradores bridge: socket morto (ETIMEDOUT) encerra a sessão sem congelar o loop (FAB-0102): OK")
