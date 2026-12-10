"""Observabilidade RTU para o ensaio de campo do #285 (FAB-0073).

Só logs e snapshot: geração da sessão, classe pendente no timeout, classe de cada frame
descartado na sonda e na drenagem (com horário) e primeira resposta válida pós-reconexão
com latência. O comportamento é coberto, inalterado, por tests/rtu_session.py.
"""

import asyncio
import os
import re
import struct
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-rtu-obs-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "rtu-obs.db")
os.environ["RC_RAPID_BRIDGE_TIMEOUT_15990"] = "0.6"
os.environ["RC_RAPID_RTU_QUIET_MS"] = "150"

from app import bridge, bridge_runtime  # noqa: E402

LOGS: list[str] = []
bridge.log = LOGS.append  # captura (bridge_runtime chama bridge.log em tempo de execução)


def rtu(unit: int, pdu: bytes) -> bytes:
    return bridge_runtime._rtu_frame(unit, pdu)


def fc03_response(unit: int, *registers: int) -> bytes:
    data = b"".join(struct.pack(">H", r) for r in registers)
    return rtu(unit, bytes([3, len(data)]) + data)


READ_2 = bytes([3]) + struct.pack(">HH", 100, 2)
A = fc03_response(3, 0xAAAA, 0xAAAA)


class FakeModem:
    def __init__(self, reader):
        self.reader = reader
        self.sent: list[bytes] = []
        self.script: list = []

    def write(self, data):
        self.sent.append(bytes(data))
        step = self.script.pop(0) if self.script else None
        if callable(step):
            step = step(bytes(data))
        if step is not None:
            delay, payload = step
            asyncio.get_running_loop().call_later(delay, self.reader.feed_data, payload)

    async def drain(self):
        return None

    def is_closing(self):
        return False

    def close(self):
        return None

    async def wait_closed(self):
        return None

    def get_extra_info(self, _name, default=None):
        return default


def new_session(port):
    reader = asyncio.StreamReader()
    modem = FakeModem(reader)
    port.remote_reader, port.remote_writer = reader, modem
    port.remote_peer = ("127.0.0.1", 50000)
    port._unit_backoff_until.clear()
    return modem


def answer_probe(prefix=b""):
    def step(request):
        unit, function = request[0], request[1]
        quantity = struct.unpack(">H", request[4:6])[0]
        data = b"".join(struct.pack(">H", 0x5050) for _ in range(quantity))
        return 0.05, prefix + rtu(unit, bytes([function, len(data)]) + data)

    return step


def logs_matching(pattern: str) -> list[str]:
    return [line for line in LOGS if re.search(pattern, line)]


TAG = r"sess=(\d+) t\+\d+ms utc=\d\d:\d\d:\d\d\.\d{3}Z"


async def main():
    port = bridge_runtime.HardenedRtuBridgePort(15990)
    modem = new_session(port)

    # 1) Sessão nova + primeira resposta válida com latência (só uma vez por Unit/sessão).
    modem.script = [(0.05, fc03_response(3, 1, 2)), (0.05, fc03_response(3, 1, 2))]
    assert await port.transact(1, 3, READ_2) == bytes([3, 4, 0, 1, 0, 2])
    assert await port.transact(2, 3, READ_2) == bytes([3, 4, 0, 1, 0, 2])
    started = logs_matching(r"porta 15990: sessão RTU iniciada " + TAG)
    assert len(started) == 1 and "sess=1" in started[0], LOGS
    first = logs_matching(r"primeira resposta válida da sessão Unit 3 FC03 latência=(\d+)ms " + TAG)
    assert len(first) == 1, LOGS
    latency = int(re.search(r"latência=(\d+)ms", first[0]).group(1))
    assert latency >= 40, first[0]
    snap = port.snapshot()
    assert snap["rtuSessionGeneration"] == 1 and snap["rtuSessionAgeSeconds"] is not None
    assert snap["rtuFirstResponses"][0]["unit"] == 3 and snap["rtuFirstResponses"][0]["latencyMs"] == latency
    print("OBS sessão iniciada (sess=1) e 1ª resposta válida com latência, uma vez por Unit: OK")

    # 2) Timeout: classe pendente (Unit/FC/endereço/qtd/bc) com sessão e horário.
    modem.script = [None]
    assert await port.transact(3, 3, READ_2) == bridge.exception_pdu(3, 11)
    pending = logs_matching(r"timeout RTU classe pendente Unit 3 FC03 endereço=100 qtd=2 bc=4 " + TAG)
    assert len(pending) == 1 and "sess=1" in pending[0], LOGS
    print("OBS timeout registra a classe pendente com sessão e horário: OK")

    # 3) Sonda: A tardia descartada com classe + barreira com sessão.
    port._unit_backoff_until.clear()
    old_reader = modem.reader
    modem.script = [answer_probe(prefix=A)]
    assert await port.transact(4, 3, READ_2) == bridge.exception_pdu(3, 11)
    discarded = logs_matching(
        r"descartando frame RTU \(resposta antiga de Unit bloqueado\) Unit 3 FC03 byte_count=4 " + TAG
    )
    assert len(discarded) == 1 and "sess=1" in discarded[0], LOGS
    barrier = logs_matching(r"fechando sessão TCP sem entregar dados \(barreira RCG-06 A01\) " + TAG)
    assert len(barrier) == 1 and "sess=1" in barrier[0], LOGS
    assert port.remote_writer is None
    del old_reader
    print("OBS sonda: classe do frame antigo descartado e barreira com sessão: OK")

    # 4) Sessão nova: A tardia drenada com classe; 1ª resposta pós-reconexão com latência.
    fresh = new_session(port)
    fresh.reader.feed_data(A)
    fresh.script = [(0.05, fc03_response(3, 0x0B0B, 0x0B0B))]
    assert await port.transact(5, 3, READ_2) == bytes([3, 4, 0x0B, 0x0B, 0x0B, 0x0B])
    drained = logs_matching(
        r"9 bytes RTU antigos descartados antes do envio \[Unit 3 FC03 bc=4 crc=ok\] " + TAG
    )
    assert len(drained) == 1 and "sess=2" in drained[0], LOGS
    first2 = logs_matching(r"primeira resposta válida da sessão Unit 3 FC03 latência=\d+ms sess=2 ")
    assert len(first2) == 1, LOGS
    assert port.snapshot()["rtuSessionGeneration"] == 2
    assert port.snapshot()["rtuLastFirstResponse"]["session"] == 2
    print("OBS drenagem com classe do frame (sess=2) e 1ª resposta pós-reconexão com latência: OK")

    # 5) Sonda expirada: evento com sessão.
    fresh.script = [None]
    assert await port.transact(6, 3, READ_2) == bridge.exception_pdu(3, 11)  # timeout -> bloqueado
    port._unit_backoff_until.clear()
    fresh.script = [None]
    assert await port.transact(7, 3, READ_2) == bridge.exception_pdu(3, 11)  # sonda expira
    expired = logs_matching(r"EVENTO sonda RTU expirada " + TAG + r" Unit 3 FC04")
    assert len(expired) == 1 and "sess=2" in expired[0], LOGS
    print("OBS sonda expirada registrada com sessão e horário: OK")


def describe_cases():
    d = bridge_runtime._describe_rtu_frames
    assert d(A) == ["Unit 3 FC03 bc=4 crc=ok"]
    assert d(rtu(4, bytes([0x83, 0x0B]))) == ["Unit 4 FC83 crc=ok"]
    bad = bytearray(A)
    bad[-1] ^= 0xFF
    assert d(bytes(bad)) == ["Unit 3 FC03 bc=4 crc=inválido"]
    assert d(A + b"\x00\x10\x07") == ["Unit 3 FC03 bc=4 crc=ok", "3 bytes não delimitáveis"]
    assert d(A[:4]) == ["4 bytes não delimitáveis"]
    print("OBS descrição best-effort de frames drenados (ok, exceção, CRC inválido, lixo): OK")


describe_cases()
asyncio.run(main())
print("RC Geradores observabilidade RTU para o ensaio FAB-0073: OK")
