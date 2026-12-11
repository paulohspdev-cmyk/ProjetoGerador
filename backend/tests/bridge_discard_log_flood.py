"""FAB-0106 A3 (auditoria FAB-0105): frames descartados não inundam o log nem prendem o loop.

Antes, cada frame MBAP com tid/Unit de outra requisição (bridge.py) e cada frame RTU de outro
Unit/função (bridge_runtime.py) gerava uma linha de log com flush. O ritmo é do PEER: 40 KB de
frames viravam 5000 linhas numa transação e a sessão continuava até o timeout.

Agora: log agregado (1ª ocorrência e no máximo 1 linha por intervalo, com o total) e, no MBAP,
mais de MAX_DISCARDED_FRAMES_PER_TRANSACTION descartes numa transação = perda de enquadramento
(sessão encerrada, como um cabeçalho inválido). O descarte ocasional segue sem derrubar nada.
"""

import asyncio
import os
import struct
import tempfile
import time
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-discard-flood-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "discard-flood.db")
os.environ["RC_RAPID_REQUIRE_ALLOWLIST"] = "0"
os.environ["RC_RAPID_CONNECT_RATE_LIMIT"] = "1000"
os.environ["RC_RAPID_BRIDGE_TIMEOUT"] = "0.6"
os.environ["RC_RAPID_RTU_QUIET_MS"] = "100"
for _name in [k for k in os.environ if k.startswith("RC_RAPID_REMOTE_ALLOWED_CIDRS")]:
    os.environ.pop(_name)

from app import bridge, bridge_runtime as rt, db  # noqa: E402

db.init_db()
READ_1 = bridge.read_holding_pdu(100, 1)
FLOOD = 5000

logs: list[str] = []
_real_log = bridge.log
bridge.log = logs.append  # DiscardLog e bridge_runtime usam bridge.log em tempo de chamada


def discard_lines(marker: str) -> int:
    return sum(marker in line for line in logs)


class Modem:
    """Modem simulado; ``on_write(frame)`` devolve os bytes que o modem "responde"."""

    def __init__(self, on_write):
        self.reader = asyncio.StreamReader()
        self.on_write = on_write
        self.closed = False

    def write(self, data: bytes) -> None:
        reply = self.on_write(bytes(data))
        if reply:
            asyncio.get_running_loop().call_soon(self.reader.feed_data, reply)

    async def drain(self) -> None:
        return None

    def is_closing(self) -> bool:
        return self.closed

    def close(self) -> None:
        self.closed = True

    async def wait_closed(self) -> None:
        while not self.closed:
            await asyncio.sleep(0.01)

    def get_extra_info(self, name, default=None):
        return ("10.50.1.11", 40000) if name == "peername" else default


def fc03(*registers: int) -> bytes:
    data = b"".join(struct.pack(">H", r) for r in registers)
    return bytes([3, len(data)]) + data


async def mbap_session(on_write):
    port = rt.HardenedBridgePort(15990)
    modem = Modem(on_write)
    session = asyncio.create_task(port.accept_remote(modem.reader, modem))
    await asyncio.sleep(0.05)
    assert port.remote_reader is modem.reader
    return port, modem, session


async def main():
    # 1) MBAP: inundação de frames de outra requisição -> poucas linhas e sessão encerrada.
    logs.clear()
    bogus = b"".join(bridge.mbap(9999, 1, fc03(0)) for _ in range(FLOOD))
    port, modem, session = await mbap_session(lambda frame: bogus)
    started = time.monotonic()
    result = await port.transact(1, 1, READ_1)
    elapsed = time.monotonic() - started
    lines = discard_lines("descartado frame atrasado")
    print(f"MBAP: {lines} linhas de descarte para {FLOOD} frames; {elapsed:.2f}s")
    assert lines <= 2, f"log por frame descartado: {lines} linhas"
    assert result == bridge.exception_pdu(3, 11), result
    assert port.framing_losses == 1, port.framing_losses
    assert port.remote_reader is None and modem.closed, "inundação deveria encerrar a sessão"
    assert port.discarded_frames == bridge.MAX_DISCARDED_FRAMES_PER_TRANSACTION
    session.cancel()
    await asyncio.gather(session, return_exceptions=True)

    # 2) MBAP: descarte ocasional (resposta atrasada) segue funcionando sem derrubar a sessão.
    logs.clear()

    def late_then_right(frame: bytes) -> bytes:
        tid = struct.unpack(">H", frame[:2])[0]
        late = b"".join(bridge.mbap((tid - 1) & 0xFFFF, 1, fc03(7)) for _ in range(3))
        return late + bridge.mbap(tid, 1, fc03(42))

    port, modem, session = await mbap_session(late_then_right)
    result = await port.transact(1, 1, READ_1)
    assert result == fc03(42), result
    assert port.remote_reader is modem.reader and not modem.closed, "descarte ocasional derrubou a sessão"
    assert discard_lines("descartado frame atrasado") == 1, logs
    assert port.discarded_frames == 3 and port.framing_losses == 0
    session.cancel()
    await asyncio.gather(session, return_exceptions=True)
    print("MBAP: descarte ocasional entrega a resposta certa e mantém a sessão: OK")

    # 3) RTU: inundação de frames de outro Unit antes da resposta -> poucas linhas, resposta certa.
    logs.clear()
    rtu_port = rt.HardenedRtuBridgePort(15991)
    modem = Modem(lambda frame: b"")
    rtu_port.remote_reader, rtu_port.remote_writer = modem.reader, modem
    rtu_port.remote_peer = ("10.50.1.11", 40000)
    rtu_port.session_generation += 1
    rtu_port._rtu_session_state()
    modem.reader.feed_data(b"".join(rt._rtu_frame(2, fc03(5)) for _ in range(FLOOD))
                           + rt._rtu_frame(1, fc03(77)))
    response = await rtu_port._read_rtu_response(1, 3, 2, reader=modem.reader)
    lines = discard_lines("descartando frame RTU")
    print(f"RTU: {lines} linhas de descarte para {FLOOD} frames")
    assert response == fc03(77), response
    assert lines <= 2, f"log por frame RTU descartado: {lines} linhas"
    assert rtu_port.rtu_discarded_frames == FLOOD, rtu_port.rtu_discarded_frames

    # 4) Agregação: passado o intervalo, uma linha com o total e quantos foram omitidos.
    logs.clear()
    agg = bridge.DiscardLog(interval=0.05)
    for _ in range(10):
        agg.record("x")
    await asyncio.sleep(0.06)
    agg.record("x")
    assert len(logs) == 2, logs
    assert "total 1)" in logs[0] and "total 11" in logs[1] and "9 omitidos" in logs[1], logs
    print("log agregado com total e omitidos: OK")

    bridge.log = _real_log
    print("FAB-0106 A3 frames descartados sem inundar o log: OK")


asyncio.run(main())
