"""Regressão RCG-06 A01/A02: sessão Modbus RTU transparente no reverse TCP.

A01: resposta RTU atrasada (após timeout) era entregue à próxima leitura do mesmo
Unit/FC/tamanho -> valor errado no SCADA sem erro. Desenho R5 (validado pelo Q01): após
timeout o Unit fica BLOQUEADO (nada entregue); uma sonda de vida com classe distinguível só
decide quando reabrir; concluída, a sessão TCP é fechada sem entregar dados e a sessão nova
começa zerada com drenagem até silêncio. Sonda sem resposta: Unit segue bloqueado sem reabrir.
A02: frame de outro Unit (escravo lento no RS485) virava ValueError -> clear_remote()
e backoff de 30 s para TODOS os Units da porta.
Teste isolado: modem simulado com streams em memória, sem rede.
"""

import asyncio
import os
import struct
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-rtu-session-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "rtu.db")
os.environ["RC_RAPID_BRIDGE_TIMEOUT_15990"] = "0.6"
os.environ["RC_RAPID_RTU_QUIET_MS"] = "150"

from app import bridge, bridge_runtime  # noqa: E402


def rtu(unit: int, pdu: bytes) -> bytes:
    return bridge_runtime._rtu_frame(unit, pdu)


def fc03_response(unit: int, *registers: int) -> bytes:
    data = b"".join(struct.pack(">H", r) for r in registers)
    return rtu(unit, bytes([3, len(data)]) + data)


READ_2 = bytes([3]) + struct.pack(">HH", 100, 2)  # FC03, 2 registradores -> byte count 4


class FakeModem:
    """Writer que, a cada requisição, entrega ao reader o que o roteiro mandar."""

    def __init__(self, reader: asyncio.StreamReader):
        self.reader = reader
        self.sent: list[bytes] = []
        self.script: list = []  # por requisição: (atraso_s, bytes) ou None (sem resposta)

    def write(self, data: bytes) -> None:
        self.sent.append(bytes(data))
        step = self.script.pop(0) if self.script else None
        if callable(step):
            step = step(bytes(data))
        if step is not None:
            delay, payload = step
            asyncio.get_running_loop().call_later(delay, self.reader.feed_data, payload)

    async def drain(self) -> None:
        return None

    def is_closing(self) -> bool:
        return False

    def close(self) -> None:
        return None

    async def wait_closed(self) -> None:
        return None

    def get_extra_info(self, _name, default=None):
        return default


def make_port():
    port = bridge_runtime.HardenedRtuBridgePort(15990)
    reader = asyncio.StreamReader()
    modem = FakeModem(reader)
    port.remote_reader = reader
    port.remote_writer = modem
    port.remote_peer = ("127.0.0.1", 50000)
    return port, reader, modem


async def a02_frame_from_other_unit_is_discarded():
    port, _reader, modem = make_port()
    # Unit 4 (lento) responde no meio da requisição para o Unit 3.
    modem.script = [(0.05, fc03_response(4, 0xAAAA, 0xBBBB) + fc03_response(3, 0x0102, 0x0304))]
    response = await port.transact(1, 3, READ_2)
    assert response == bytes([3, 4, 0x01, 0x02, 0x03, 0x04]), response.hex()
    assert port.remote_writer is modem, "frame de outro Unit não pode derrubar a sessão (A02)"
    assert 3 not in port._unit_backoff_until and 4 not in port._unit_backoff_until
    # Exceção Modbus de outro Unit também é descartada.
    exception_other = rtu(4, bytes([0x83, 0x0B]))
    modem.script = [(0.05, exception_other + fc03_response(3, 7, 8))]
    response = await port.transact(2, 3, READ_2)
    assert response == bytes([3, 4, 0, 7, 0, 8]), response.hex()
    assert port.remote_writer is modem
    assert port.rtu_discarded_frames == 2
    print("A02 frame/exceção de outro Unit descartados sem derrubar a porta: OK")


async def a01_stale_buffer_discarded_before_send():
    port, reader, modem = make_port()
    reader.feed_data(fc03_response(3, 0xDEAD, 0xBEEF))  # sobra de requisição anterior
    modem.script = [(0.05, fc03_response(3, 0x0011, 0x0022))]
    response = await port.transact(3, 3, READ_2)
    assert response == bytes([3, 4, 0x00, 0x11, 0x00, 0x22]), (
        f"resposta antiga entregue à requisição nova (A01): {response.hex()}"
    )
    print("A01 bytes residuais descartados antes do envio: OK")


def request_of(frame: bytes):
    return frame[0], frame[1], struct.unpack(">H", frame[4:6])[0]


def answer_probe(delay=0.05, prefix=b"", exception=False):
    """Responde à sonda conforme a função/quantidade que ela pediu (opcionalmente algo antes)."""

    def step(request: bytes):
        unit, function, quantity = request_of(request)
        if exception:
            body = rtu(unit, bytes([function | 0x80, 0x02]))
        else:
            data = b"".join(struct.pack(">H", 0x5050) for _ in range(quantity))
            body = rtu(unit, bytes([function, len(data)]) + data)
        return delay, prefix + body

    return step


def new_session(port):
    """Simula accept_remote(): reader/writer novos e backoff limpo."""
    reader = asyncio.StreamReader()
    modem = FakeModem(reader)
    port.remote_reader, port.remote_writer = reader, modem
    port._unit_backoff_until.clear()
    return modem


async def expire(port, modem, unit=3, tid=90):
    """Requisição (ou sonda) sem resposta dentro do prazo (0,6 s); libera o backoff."""
    modem.script = [None]
    result = await port.transact(tid, unit, READ_2)
    assert result == bridge.exception_pdu(3, 11), result.hex()
    port._unit_backoff_until.pop(unit, None)


A = fc03_response(3, 0xAAAA, 0xAAAA)  # resposta antiga da leitura A (endereço 100, 2 registradores)
B = fc03_response(3, 0xBBBB, 0xBBBB)  # resposta da leitura B (mesmo Unit/FC/quantidade)
OLD_EXC = rtu(3, bytes([0x83, 0x0B]))  # exceção antiga da FC03 de A


async def a01_r3_old_a_alone_in_window_not_delivered():
    """Q01 R3: só A antiga chega depois do timeout -> nada entregue, Unit bloqueado, evento."""
    port, _reader, modem = make_port()
    await expire(port, modem)
    modem.sent.clear()
    modem.script = [(0.05, A)]
    response = await port.transact(5, 3, READ_2)
    assert response == bridge.exception_pdu(3, 11), f"resposta antiga entregue: {response.hex()}"
    assert [request_of(f)[1:] for f in modem.sent] == [(4, 1)], "só a sonda FC04 qtd 1; B não enviado"
    snap = port.snapshot()
    assert snap["rtuBlockedUnits"] == [3] and snap["rtuProbeExpired"] == 1, snap
    assert snap["rtuLastProbeExpired"]["function"] == 4, snap
    assert port.remote_writer is modem and snap["rtuSessionReopens"] == 0
    print("A01 Q01 R3: A antiga sozinha não entregue; sonda expirada registrada; sessão mantida: OK")


async def a01_r4_late_a_after_probe_never_delivered():
    """Q01 R4.1: sonda respondida -> sessão fechada sem entregar; A tardia fica na sessão velha."""
    port, reader, modem = make_port()
    await expire(port, modem)
    modem.sent.clear()
    modem.script = [answer_probe(prefix=A)]  # A durante a sonda + resposta da sonda
    response = await port.transact(6, 3, READ_2)
    assert response == bridge.exception_pdu(3, 11), response.hex()
    assert len(modem.sent) == 1, "B não pode ser enviado na sessão velha"
    assert port.remote_writer is None and port.rtu_session_reopens == 1
    reader.feed_data(A)  # A tardia chega na conexão velha depois da barreira
    fresh = new_session(port)
    fresh.script = [(0.05, B)]
    response = await port.transact(7, 3, READ_2)
    assert response == bytes([3, 4, 0xBB, 0xBB, 0xBB, 0xBB]), f"B errado: {response.hex()}"
    assert port.snapshot()["rtuBlockedUnits"] == []
    print("A01 Q01 R4.1: sonda concluída fecha a sessão; B só na sessão nova com seu valor: OK")


async def a01_r4_old_exception_does_not_conclude_probe():
    """Q01 R4.2: exceção antiga 0x83 sozinha não conclui a sonda FC04."""
    port, _reader, modem = make_port()
    await expire(port, modem)
    modem.script = [(0.05, OLD_EXC)]
    response = await port.transact(8, 3, READ_2)
    assert response == bridge.exception_pdu(3, 11)
    assert port.remote_writer is modem and port.rtu_session_reopens == 0
    assert port.snapshot()["rtuBlockedUnits"] == [3]
    print("A01 Q01 R4.2: exceção antiga 0x83 não conclui a sonda: OK")


async def recovery_after_silent_alternate_function():
    """G-043: a segunda sonda deve voltar à função da leitura sem aceitar A tardia."""
    port, _, modem = make_port()
    await expire(port, modem)
    await expire(port, modem, tid=91)
    modem.script = [answer_probe(prefix=A + OLD_EXC)]
    assert await port.transact(92, 3, READ_2) == bridge.exception_pdu(3, 11)
    assert [request_of(f) for f in modem.sent] == [(3, 3, 2), (3, 4, 1), (3, 3, 1)]
    assert port.rtu_session_reopens == 1 and port.remote_writer is None
    fresh = new_session(port)
    fresh.script = [(0.05, B)]
    assert await port.transact(93, 3, READ_2) == B[1:-2]
    # Também para FC04 e leitura de um registro: não repetir classe expirada.
    for fc in (3, 4):
        other = 7 - fc
        port._rtu_stale[3] = {(fc, 2), (other, 2)}
        pdu = bytes([fc, 0, 7, 0, 1])
        assert port._liveness_probe_class(3, pdu) == (fc, 2, False)
        port._rtu_stale[3].add((fc, 4))
        assert port._liveness_probe_class(3, pdu) == (other, 2, False)


async def a01_ambiguous_class_fails_closed():
    """Ambas as FCs contaminadas: exceção da FC da sonda é ambígua e não conclui."""
    port, _reader, modem = make_port()
    await expire(port, modem)  # (3, 4) antiga
    await expire(port, modem, tid=91)  # sonda FC04 qtd 1 expira -> (4, 2) antiga
    modem.sent.clear()
    modem.script = [answer_probe(exception=True)]
    response = await port.transact(9, 3, READ_2)
    assert response == bridge.exception_pdu(3, 11)
    assert [request_of(f)[1:] for f in modem.sent] == [(3, 1)], modem.sent
    assert port.rtu_session_reopens == 0 and port.remote_writer is modem
    # Sem classe distinguível: nada enviado, nada entregue.
    port._unit_backoff_until.pop(3, None)
    port._rtu_stale[3] = {(f, 2 * q) for f in (3, 4) for q in range(1, 126)}
    modem.sent.clear()
    response = await port.transact(10, 3, READ_2)
    assert response == bridge.exception_pdu(3, 11) and modem.sent == []
    assert port.snapshot()["rtuBlockedWithoutProbe"] == 1
    print("A01 classe ambígua: exceção não conclui; sem sonda distinguível nada é enviado: OK")


async def a01_mute_unit_no_reopen_then_single_reopen():
    port, _reader, modem = make_port()
    for tid in (10, 11, 12, 13, 14):
        await expire(port, modem, tid=tid)
    snap = port.snapshot()
    assert snap["rtuProbeExpired"] == 4 and snap["rtuSessionReopens"] == 0, snap
    assert port.remote_writer is modem, "Unit mudo não reabre a sessão"
    modem.script = [answer_probe()]
    assert await port.transact(15, 3, READ_2) == bridge.exception_pdu(3, 11)
    assert port.rtu_session_reopens == 1
    fresh = new_session(port)
    fresh.script = [(0.05, fc03_response(3, 0x0D0D, 0x0D0D))]
    assert await port.transact(16, 3, READ_2) == bytes([3, 4, 0x0D, 0x0D, 0x0D, 0x0D])
    assert port.rtu_session_reopens == 1, "uma única reabertura por recuperação"
    print("A01 Unit mudo 5x sem reabrir; recuperação com exatamente 1 reabertura: OK")


async def a01_session_change_during_probe_does_not_close_new_modem():
    port, old_reader, modem = make_port()
    await expire(port, modem)
    modem.script = [None]
    task = asyncio.create_task(port.transact(17, 3, READ_2))
    await asyncio.sleep(0.2)  # sonda enviada, aguardando resposta
    fresh = new_session(port)  # modem reconectou durante a sonda
    old_reader.feed_data(rtu(3, bytes([4, 2, 0x50, 0x50])))  # resposta da sonda na conexão velha
    response = await task
    assert response == bridge.exception_pdu(3, 11)
    assert port.remote_writer is fresh, "modem recém-reconectado não pode ser fechado"
    assert port.rtu_session_reopens == 0
    port._unit_backoff_until.clear()
    fresh.script = [(0.05, B)]
    assert await port.transact(18, 3, READ_2) == bytes([3, 4, 0xBB, 0xBB, 0xBB, 0xBB])
    print("A01 sessão trocada durante a sonda: resultado descartado, modem novo preservado: OK")


async def a01_q01_r5_session_change_during_drain():
    """Cenário exato do Q01 R5: sessão troca durante a drenagem e o reader novo já tem um
    frame compatível. Nada é escrito em nenhum writer, nada é entregue; a sessão nova faz a
    própria drenagem na próxima transação."""
    port, _reader, modem = make_port()  # sessão nova: 1º envio drena até silêncio
    task = asyncio.create_task(port.transact(30, 3, READ_2))
    await asyncio.sleep(0.05)  # dentro da drenagem
    fresh = new_session(port)
    fresh.reader.feed_data(A)  # frame compatível com B no reader novo
    response = await task
    assert response == bridge.exception_pdu(3, 11), f"frame da sessão nova entregue: {response.hex()}"
    assert modem.sent == [] and fresh.sent == [], (modem.sent, fresh.sent)
    assert port._unit_backoff_until.get(3) is None, "troca de sessão não aplica backoff"
    fresh.script = [(0.05, B)]
    response = await port.transact(31, 3, READ_2)
    assert response == bytes([3, 4, 0xBB, 0xBB, 0xBB, 0xBB]), response.hex()
    assert len(fresh.sent) == 1 and port.rtu_drained_bytes >= len(A), "sessão nova drena A antes de enviar"
    print("A01 Q01 R5: troca durante a drenagem -> nada escrito nem entregue; sessão nova drena: OK")


async def a01_session_change_during_normal_read():
    port, _reader, modem = make_port()
    modem.script = [(0.05, fc03_response(3, 1, 2))]
    assert await port.transact(32, 3, READ_2) == bytes([3, 4, 0, 1, 0, 2])  # sessão limpa
    modem.script = [None]
    task = asyncio.create_task(port.transact(33, 3, READ_2))
    await asyncio.sleep(0.2)  # B enviado no par antigo, aguardando resposta
    fresh = new_session(port)
    fresh.reader.feed_data(A)  # frame compatível na sessão nova
    modem.reader.feed_data(B)  # resposta de B chega no reader antigo depois da troca
    response = await task
    assert response == bridge.exception_pdu(3, 11), f"entregue após troca: {response.hex()}"
    assert fresh.sent == [] and port.remote_writer is fresh
    fresh.script = [(0.05, fc03_response(3, 0x0E0E, 0x0E0E))]
    assert await port.transact(34, 3, READ_2) == bytes([3, 4, 0x0E, 0x0E, 0x0E, 0x0E])
    print("A01 troca durante a leitura normal -> nada entregue; sessão nova drena e responde: OK")


async def a01_q01_r6_reset_on_old_writer_drain_after_swap():
    """Cenário exato do Q01 R6: a sessão troca e o writer ANTIGO sofre reset em drain().
    Não pode haver backoff de 30 s no Unit na sessão nova nem fechamento do modem novo."""
    port, _reader, modem = make_port()
    modem.script = [(0.05, fc03_response(3, 1, 2))]
    assert await port.transact(40, 3, READ_2) == bytes([3, 4, 0, 1, 0, 2])  # sessão limpa
    holder = {}

    async def drain_swap_then_reset():
        holder["fresh"] = new_session(port)  # modem reconectou enquanto o drain esperava
        raise ConnectionResetError("reset no writer antigo")

    modem.drain = drain_swap_then_reset
    response = await port.transact(41, 3, READ_2)
    fresh = holder["fresh"]
    assert response == bridge.exception_pdu(3, 11), response.hex()
    assert port._unit_backoff_until.get(3) is None, (
        f"backoff aplicado ao Unit na sessão nova: {port._unit_backoff_until}"
    )
    assert port.remote_writer is fresh and fresh.sent == [], "sessão nova não pode ser fechada nem usada"
    fresh.script = [(0.05, B)]
    assert await port.transact(42, 3, READ_2) == bytes([3, 4, 0xBB, 0xBB, 0xBB, 0xBB])
    print("A01 Q01 R6: reset no drain do writer antigo após troca -> sem backoff, sessão nova intacta: OK")


async def a01_other_unit_not_blocked():
    port, _reader, modem = make_port()
    await expire(port, modem)
    modem.sent.clear()
    modem.script = [(0.05, A + fc03_response(4, 5, 6))]
    assert await port.transact(19, 4, READ_2) == bytes([3, 4, 0, 5, 0, 6])
    assert [request_of(f) for f in modem.sent] == [(4, 3, 2)], "outro Unit sem sonda"
    print("A01 outro Unit: sem sonda; A antiga descartada; resposta própria entregue: OK")


async def a01_link_never_quiet_resets_session():
    port, _reader, modem = make_port()
    await expire(port, modem)
    loop = asyncio.get_running_loop()
    stop = loop.time() + 2.5

    def chatter():
        if loop.time() < stop:
            modem.reader.feed_data(b"\x00")
            loop.call_later(0.05, chatter)

    chatter()
    started = loop.time()
    response = await port.transact(20, 3, READ_2)
    assert loop.time() - started < port.rtu_drain_limit + 0.2, "drenagem passou do limite"
    assert response == bridge.exception_pdu(3, 11), response.hex()
    assert port.remote_writer is None and port.rtu_correlation_resets == 1
    await asyncio.sleep(max(0.0, stop - loop.time()) + 0.1)
    print("A01 enlace que não silencia: sessão restabelecida dentro do limite, sem enviar: OK")


async def main():
    await a02_frame_from_other_unit_is_discarded()
    await a01_stale_buffer_discarded_before_send()
    await a01_r3_old_a_alone_in_window_not_delivered()
    await a01_r4_late_a_after_probe_never_delivered()
    await a01_r4_old_exception_does_not_conclude_probe()
    await recovery_after_silent_alternate_function()
    await a01_ambiguous_class_fails_closed()
    await a01_mute_unit_no_reopen_then_single_reopen()
    await a01_session_change_during_probe_does_not_close_new_modem()
    await a01_q01_r5_session_change_during_drain()
    await a01_session_change_during_normal_read()
    await a01_q01_r6_reset_on_old_writer_drain_after_swap()
    await a01_other_unit_not_blocked()
    await a01_link_never_quiet_resets_session()


asyncio.run(main())
print("RC Geradores sessão RTU no reverse TCP (A01/A02): OK")

# RCG-07 B1: resposta MBAP presa à sessão e à forma da requisição (processo separado).
import subprocess as _b1_subprocess  # noqa: E402
import sys as _b1_sys  # noqa: E402

_b1 = _b1_subprocess.run(
    [_b1_sys.executable, str(Path(__file__).resolve().parent / "bridge_mbap_session.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_b1_subprocess.PIPE,
    stderr=_b1_subprocess.STDOUT, text=True, timeout=180, check=False,
)
assert _b1.returncode == 0, _b1.stdout
print("Resposta MBAP presa à sessão/forma (RCG-07 B1): OK")

# RCG-07 B2/N06: caminho RTU privilegiado dentro da barreira A01 (processo separado).
_b2 = _b1_subprocess.run(
    [_b1_sys.executable, str(Path(__file__).resolve().parent / "rtu_privileged_barrier.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_b1_subprocess.PIPE,
    stderr=_b1_subprocess.STDOUT, text=True, timeout=180, check=False,
)
assert _b2.returncode == 0, _b2.stdout
print("Caminho RTU privilegiado na barreira A01 (RCG-07 B2/N06): OK")

# RCG-07 N05/L01: reconexão MBAP sem buraco de telemetria (processo separado).
_n5 = _b1_subprocess.run(
    [_b1_sys.executable, str(Path(__file__).resolve().parent / "mbap_reconnect_latency.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_b1_subprocess.PIPE,
    stderr=_b1_subprocess.STDOUT, text=True, timeout=180, check=False,
)
assert _n5.returncode == 0, _n5.stdout
print("Reconexão MBAP: 1º dado em <= 2 s (RCG-07 N05/L01): OK")

# RCG-07 N03: bytes não solicitados no MBAP (processo separado).
_n3 = _b1_subprocess.run(
    [_b1_sys.executable, str(Path(__file__).resolve().parent / "mbap_unsolicited_bytes.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_b1_subprocess.PIPE,
    stderr=_b1_subprocess.STDOUT, text=True, timeout=180, check=False,
)
assert _n3.returncode == 0, _n3.stdout
print("Bytes não solicitados no MBAP descartados com contador (RCG-07 N03): OK")
