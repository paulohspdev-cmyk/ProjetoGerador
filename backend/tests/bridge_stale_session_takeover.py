"""FAB-0114: sessão meio-morta de outro IP não bloqueia a reconexão legítima do modem.

Incidente (FAB-0113, porta 15002, G-152/153/154/167): o modem02 trocou de IP público
(200.233.216.1 -> 187.32.97.126). A sessão antiga estava morta, mas tinha RX recente; a proteção
anti-sequestro recusou 2 reconexões e o modem desistiu do TCP reverso.

Decisão M01 (Q01 rev 81): a conexão nova de outro IP fica EM ESPERA (sem frame, sem recusa)
enquanto a bridge faz uma SONDA ATIVA DE LEITURA na antiga: reenvia a última leitura FC03 que o
Rapid leu com sucesso (mesmo Unit/registrador), ignorando o backoff da Unit; resposta = viva ->
fecha a nova; sem resposta em 2x o prazo (até 2 tentativas) ou erro de socket = morta -> fecha a
antiga e promove a nova. Sem tráfego não é prova. Uma em espera por porta.
Q01 rev 82: correlação/barreira RTU = viva (só erro REAL de socket = morta); sem leitura
conhecida ou Unit RTU bloqueada NÃO recusa: espera a 1ª leitura do Rapid / a liberação dentro de
RC_BRIDGE_TAKEOVER_WINDOW (120 s); só ao fim da janela sem prova a nova é fechada.
Q01 rev 83: barreira/correlação RTU que LIMPA a antiga = morta; leituras do próprio Rapid que
expiram sem nenhum byte contam como prova (mesma regra das 2); a candidata é revalidada antes da
promoção. Limite aceito: sem autenticação do peer (mitigação = allowlist + sonda).
Q01 rev 84: QUALQUER byte que chegue na sessão antiga desde a chegada da candidata (parcial, de
qualquer Unit) = viva; a prova de morta exige timeouts consecutivos com zero bytes na sessão.
Q01 rev 85: com a sessão antiga aberta, TODA conexão de outro IP passa pela sonda (sem o atalho
pré-existente na main de substituir direto quando o último RX tinha mais de 30 s).

Modem MBAP simulado em memória contra HardenedBridgePort, poller Rapid a cada 0,2 s:
  A) antiga saudável e OCIOSA (Rapid parado): 1 leitura de sonda, resposta -> nova fechada;
  B) antiga morta com Unit em backoff de 30 s: sonda sai mesmo assim, 2 sem resposta -> promove;
  C) erro de socket na sonda -> promove na hora;
  D) 1 em espera por porta: outro IP recusado; o mesmo IP substitui a espera;
  E) nenhum frame de escrita sai em nenhum cenário; PDU de escrita na sonda é recusada sem envio;
  F) bridge recém-iniciada (sem leitura conhecida): a nova espera sem recusa; a 1ª leitura do
     Rapid vira sonda -> saudável fecha a nova / morta promove; sem leitura até o fim da janela ->
     só então a nova é fechada;
  G) RTU: correlação/barreira = viva; SocketSessionLost/RST = morta; ConnectionError genérico com
     socket aberto não é prova; Unit bloqueada espera a liberação dentro da janela;
  H) rev 83: barreira que limpa a antiga = morta; leituras do Rapid sem byte (sem cache e sem
     sonda possível) promovem; candidata que fecha antes da promoção não derruba a antiga;
  I) rev 84: Unit A morta + Unit B respondendo = viva (2 timeouts da A não derrubam); MBAP
     parcial (bytes no buffer sem frame completo) = viva;
  J) rev 85: Rapid parado > 30 s (último RX velho) + antiga saudável = candidata fechada.
"""

import asyncio
import os
import struct
import tempfile
import time
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-takeover-", ignore_cleanup_errors=True)
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "takeover.db")
os.environ["RC_RAPID_BRIDGE_TIMEOUT"] = "0.8"
for _name in ("RC_RAPID_REMOTE_ALLOWED_NETWORKS", "RC_GATEWAY_ALLOWED_NETWORKS", "RC_RAPID_UNIT_BACKOFF_MAX"):
    os.environ.pop(_name, None)

from app import bridge, bridge_runtime as rt, db  # noqa: E402

db.init_db()
READ_2 = bridge.read_holding_pdu(100, 2)
OLD_IP, NEW_IP, OTHER_IP = "200.233.216.1", "187.32.97.126", "187.32.1.9"


def fc03(*registers: int) -> bytes:
    return bytes([3, 2 * len(registers)]) + b"".join(struct.pack(">H", r) for r in registers)


class Modem:
    def __init__(self, value: int, ip: str):
        self.reader = asyncio.StreamReader()
        self.value = value
        self.alive = True
        self.closed = False
        self.ip = ip
        self.frames: list[bytes] = []
        self.reset = False

    def write(self, data: bytes) -> None:
        self.frames.append(bytes(data))
        if self.reset:
            raise ConnectionResetError("RST simulado")
        if self.closed or not self.alive:
            return
        tid, _p, _l, unit = struct.unpack(">HHHB", data[:7])
        payload = bridge.mbap(tid, unit, fc03(self.value, self.value))
        asyncio.get_running_loop().call_later(0.02, self._feed, payload)

    def _feed(self, payload: bytes) -> None:
        if not self.closed:
            self.reader.feed_data(payload)

    async def drain(self) -> None:
        return None

    def is_closing(self) -> bool:
        return self.closed

    def close(self) -> None:
        if not self.closed:
            self.closed = True
            self.reader.feed_eof()

    async def wait_closed(self) -> None:
        while not self.closed:
            await asyncio.sleep(0.01)

    def get_extra_info(self, name, default=None):
        return (self.ip, 40000) if name == "peername" else default


class Harness:
    def __init__(self, port_number: int, poll: bool = True):
        self.port = rt.HardenedBridgePort(port_number)
        self.old = Modem(0x1111, OLD_IP)
        self.tasks = []
        self.results: list[tuple[float, bytes]] = []
        self.stop = asyncio.Event()
        self.poll = poll

    async def start(self):
        self.tasks.append(asyncio.create_task(self.port.accept_remote(self.old.reader, self.old)))
        await asyncio.sleep(0.05)
        self.poll_task = asyncio.create_task(self._poller())
        await asyncio.sleep(0.6)
        assert self.results and self.results[-1][1] == fc03(0x1111, 0x1111), self.results[-1:]
        if not self.poll:
            self.stop.set()
            await self.poll_task

    async def _poller(self):
        while not self.stop.is_set():
            try:
                self.results.append((time.monotonic(), await self.port.transact(1, 1, READ_2)))
            except Exception as exc:  # noqa: BLE001
                self.results.append((time.monotonic(), repr(exc).encode()))
            await asyncio.sleep(0.2)

    def connect(self, modem):
        self.tasks.append(asyncio.create_task(self.port.accept_remote(modem.reader, modem)))

    async def wait(self, predicate, limit):
        started = time.monotonic()
        while time.monotonic() - started < limit:
            if predicate():
                return time.monotonic() - started
            await asyncio.sleep(0.05)
        return None

    def stats(self):
        return self.port.metrics_snapshot()[0]["sessions"]

    async def finish(self):
        self.stop.set()
        if not self.poll_task.done():
            await self.poll_task
        for task in self.tasks:
            task.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)


def takeover(**values):
    base = {"probed": 0, "replacedDead": 0, "keptAlive": 0, "candidateGone": 0, "heldReplaced": 0,
            "heldRejected": 0, "inconclusive": 0}
    return {**base, **values}


WRITE_FUNCTIONS = {5, 6, 15, 16, 22, 23}
ALL_MODEMS: list = []


def tracked(modem):
    ALL_MODEMS.append(modem)
    return modem


async def main():
    T = rt.bridge.TIMEOUT
    assert getattr(rt, "TAKEOVER_WINDOW_SECONDS", None) == 120.0  # janela padrão (Q01 rev 82)
    # A) antiga saudável e ociosa: Rapid parado há 1 s, nenhum tráfego.
    h = Harness(15994)
    tracked(h.old)
    await h.start()
    h.stop.set()
    await h.poll_task
    await asyncio.sleep(1.0)
    rapid_pdu = h.old.frames[-1][7:]
    before = len(h.old.frames)
    new = tracked(Modem(0x2222, NEW_IP))
    h.connect(new)
    took = await h.wait(lambda: new.closed, 3)
    assert took is not None and not h.old.closed and h.port.remote_writer is h.old, took
    probe = h.old.frames[before:]
    assert len(probe) == 1 and probe[0][6] == 1 and probe[0][7:] == rapid_pdu, probe
    assert new.frames == []
    assert h.stats()["staleTakeover"] == takeover(probed=1, keptAlive=1), h.stats()
    assert h.stats()["rejected"]["activeProtected"] == 1 and h.stats()["replaced"] == 0
    assert h.port.metrics_snapshot()[0]["requests"]["total"] == len([r for r in h.results]), "sonda contada como pedido do Rapid"
    await h.finish()
    print(f"A) antiga saudável ociosa: 1 leitura FC03 de sonda (mesmo Unit/registrador), resposta -> nova fechada em {took:.2f}s: OK")

    # B) antiga morta com Unit em backoff de 30 s.
    h = Harness(15995)
    tracked(h.old)
    await h.start()
    h.old.alive = False
    h.port._unit_backoff_until[1] = asyncio.get_running_loop().time() + 30.0
    await asyncio.sleep(0.5)
    before = len(h.old.frames)
    new = tracked(Modem(0x2222, NEW_IP))
    h.connect(new)
    took = await h.wait(lambda: h.port.remote_writer is new, 4 * T + 2)
    assert took is not None and h.old.closed and not new.closed, took
    assert took <= 2 * 2 * T + 0.6, took
    probe = h.old.frames[before:]
    assert len(probe) == 2 and all(f[7] == 3 for f in probe), probe  # sonda ignorou o backoff
    await asyncio.sleep(0.6)
    assert h.results[-1][1] == fc03(0x2222, 0x2222), h.results[-1:]
    assert h.stats()["staleTakeover"] == takeover(probed=1, replacedDead=1), h.stats()
    assert h.stats()["rejected"]["activeProtected"] == 0
    await h.finish()
    print(f"B) antiga morta, Unit em backoff de 30 s: 2 leituras de sonda sem resposta -> nova promovida em {took:.2f}s: OK")

    # C) erro de socket na sonda.
    h = Harness(15996)
    tracked(h.old)
    await h.start()
    h.stop.set()
    await h.poll_task
    h.old.reset = True
    new = tracked(Modem(0x2222, NEW_IP))
    h.connect(new)
    took = await h.wait(lambda: h.port.remote_writer is new, 2)
    assert took is not None and took < 0.5 and not new.closed, took
    assert h.stats()["staleTakeover"] == takeover(probed=1, replacedDead=1), h.stats()
    await h.finish()
    print(f"C) erro de socket na sonda: nova promovida em {took:.2f}s: OK")

    # D) 1 em espera por porta.
    h = Harness(15997)
    tracked(h.old)
    await h.start()
    h.old.alive = False
    first = tracked(Modem(0x2222, NEW_IP))
    h.connect(first)
    await asyncio.sleep(0.2)
    intruder = tracked(Modem(0x3333, OTHER_IP))
    h.connect(intruder)
    assert await h.wait(lambda: intruder.closed, 2) is not None, "segunda conexão de outro IP não recusada"
    retry = tracked(Modem(0x2222, NEW_IP))
    h.connect(retry)
    assert await h.wait(lambda: first.closed, 2) is not None, "espera antiga do mesmo IP não substituída"
    assert await h.wait(lambda: h.port.remote_writer is retry, 4 * T + 3) is not None
    st = h.stats()["staleTakeover"]
    assert st["heldRejected"] == 1 and st["heldReplaced"] == 1 and st["replacedDead"] == 1, st
    assert intruder.frames == [] and first.frames == []
    await h.finish()
    print("D) 1 em espera por porta: outro IP recusado; o mesmo IP substitui a espera e é promovido: OK")

    # F) bridge recém-iniciada: sem leitura conhecida, a nova espera a 1ª leitura do Rapid.
    for label, alive, port_number in (("saudável", True, 15998), ("morta", False, 16001)):
        h = Harness(port_number)
        tracked(h.old)
        h.tasks.append(asyncio.create_task(h.port.accept_remote(h.old.reader, h.old)))
        await asyncio.sleep(0.05)
        h.port.last_rx_at = int(time.time())  # RX recente de antes do restart: sessão protegida
        h.old.alive = alive
        new = tracked(Modem(0x2222, NEW_IP))
        h.connect(new)
        await asyncio.sleep(1.0)
        assert not new.closed and h.port.remote_writer is h.old and h.old.frames == [], "recusou/agiu sem prova"
        assert h.stats()["rejected"]["activeProtected"] == 0
        h.poll_task = asyncio.create_task(h._poller())  # o Rapid começa a consultar
        if alive:
            assert await h.wait(lambda: new.closed, 3) is not None and h.port.remote_writer is h.old
            assert h.stats()["staleTakeover"] == takeover(probed=1, keptAlive=1), h.stats()
        else:
            assert await h.wait(lambda: h.port.remote_writer is new, 4 * T + 3) is not None and h.old.closed
            assert h.stats()["staleTakeover"] == takeover(probed=1, replacedDead=1), h.stats()
        assert all(f[7] == 3 for f in h.old.frames)
        await h.finish()
    saved = rt.TAKEOVER_WINDOW_SECONDS
    rt.TAKEOVER_WINDOW_SECONDS = 1.5
    try:
        port = rt.HardenedBridgePort(16002)
        old = tracked(Modem(0x1111, OLD_IP))
        task = asyncio.create_task(port.accept_remote(old.reader, old))
        await asyncio.sleep(0.05)
        new = tracked(Modem(0x2222, NEW_IP))
        started = time.monotonic()
        task2 = asyncio.create_task(port.accept_remote(new.reader, new))
        await asyncio.sleep(1.0)
        assert not new.closed
        while not new.closed and time.monotonic() - started < 4:
            await asyncio.sleep(0.05)
        took = time.monotonic() - started
        assert new.closed and not old.closed and old.frames == [] and 1.5 <= took <= 2.2, took
        assert port.metrics_snapshot()[0]["sessions"]["staleTakeover"] == takeover(probed=1, inconclusive=1)
        for t in (task, task2):
            t.cancel()
        await asyncio.gather(task, task2, return_exceptions=True)
    finally:
        rt.TAKEOVER_WINDOW_SECONDS = saved
    print("F) recém-iniciada: nova espera sem recusa; 1ª leitura do Rapid vira sonda (saudável fecha a nova, morta promove); "
          f"sem leitura nenhuma, fechada só ao fim da janela ({took:.1f}s): OK")

    # E) nenhum frame de escrita saiu; PDU de escrita na sonda é recusada sem envio.
    frames = [f for m in ALL_MODEMS for f in m.frames]
    assert frames and all(f[7] in rt.bridge.READ_FUNCTIONS for f in frames), {f[7] for f in frames}
    assert not any(f[7] in WRITE_FUNCTIONS for f in frames)
    h = Harness(15999)
    await h.start()
    h.stop.set()
    await h.poll_task
    h.port._probe_reads = {1: (bytes([6, 0, 1, 0, 1]), time.monotonic())}
    sent = len(h.old.frames)
    try:
        await h.port._probe_protected_session(Modem(0, NEW_IP))
    except PermissionError:
        pass
    else:
        raise AssertionError("sonda aceitou PDU de escrita")
    assert len(h.old.frames) == sent and not h.port.remote_lock.locked()
    await h.finish()
    print(f"E) {len(frames)} frames enviados aos modems, todos de leitura (FC03/04); PDU de escrita na sonda recusada sem envio: OK")

    # G) RTU: classificação de erros e Unit bloqueada.
    rtu = rt.HardenedRtuBridgePort(16000)
    rtu.remote_writer = Modem(0, OLD_IP)
    rtu.rtu_timeout = 0.3
    now = time.monotonic()
    rtu._probe_reads = {1: (READ_2, now), 2: (READ_2, now - 5)}

    def raising(exc, *, tx=8, rx=0):
        async def fake(unit, pdu):
            rtu.bytes_tx += tx
            rtu.bytes_rx += rx
            raise exc
        return fake

    cases = [
        (rt.RtuCorrelationLost("enlace não silenciou"), "alive"),
        (rt.RtuSessionBarrier("Unit voltou a responder"), "alive"),
        (rt.bridge.SocketSessionLost("ETIMEDOUT"), "dead"),
        (ConnectionResetError("RST"), "dead"),
        (asyncio.IncompleteReadError(b"", 5), "dead"),
    ]
    for exc, expected in cases:
        rtu.request_locked = raising(exc)
        verdict, detail = await rtu._probe_protected_session(Modem(0, NEW_IP))
        assert verdict == expected, (type(exc).__name__, verdict, detail)
    saved = rt.TAKEOVER_WINDOW_SECONDS
    rt.TAKEOVER_WINDOW_SECONDS = 1.0
    try:
        rtu.request_locked = raising(ConnectionError("genérico"))  # socket aberto, nada de volta
        verdict, detail = await rtu._probe_protected_session(Modem(0, NEW_IP))
        assert verdict == "inconclusive", (verdict, detail)

        async def always_blocked(unit, pdu):
            raise rt.RtuUnitBlocked("bloqueada")  # nada enviado

        rtu.request_locked = always_blocked
        verdict, detail = await rtu._probe_protected_session(Modem(0, NEW_IP))
        assert verdict == "inconclusive", (verdict, detail)
    finally:
        rt.TAKEOVER_WINDOW_SECONDS = saved
    calls = []
    released_at = time.monotonic() + 0.8

    async def blocked_until_release(unit, pdu):
        calls.append(unit)
        if time.monotonic() < released_at:
            raise rt.RtuUnitBlocked("bloqueada")
        rtu.bytes_tx += 8
        rtu.bytes_rx += 9
        return bytes([3, 4, 0, 0, 0, 0])

    rtu.request_locked = blocked_until_release
    started = time.monotonic()
    verdict, detail = await rtu._probe_protected_session(Modem(0, NEW_IP))
    assert verdict == "alive" and time.monotonic() - started >= 0.8 and len(calls) > 2, (verdict, detail, calls)
    print("G) RTU: correlação/barreira = viva; SocketSessionLost/RST/EOF = morta; ConnectionError genérico "
          "e Unit bloqueada não são prova (esperam a janela); Unit liberada é sondada: OK")

    # H1) barreira/correlação que LIMPA a sessão antiga = morta; mantendo a sessão = viva.
    for exc_type in (rt.RtuSessionBarrier, rt.RtuCorrelationLost):
        rtu = rt.HardenedRtuBridgePort(16003)
        old_writer = Modem(0, OLD_IP)
        rtu.remote_writer = old_writer
        rtu.rtu_timeout = 0.3
        rtu._probe_reads = {1: (READ_2, time.monotonic())}

        async def clears(unit, pdu, rtu=rtu, old_writer=old_writer, exc_type=exc_type):
            rtu.bytes_tx += 8
            rtu.bytes_rx += 9
            old_writer.close()  # a própria bridge encerra a sessão (barreira)
            raise exc_type("Unit voltou a responder após timeout")

        rtu.request_locked = clears
        verdict, detail = await rtu._probe_protected_session(Modem(0, NEW_IP))
        assert verdict == "dead", (exc_type.__name__, verdict, detail)

    # H2) sem cache e sem sonda possível: leituras do Rapid que expiram sem byte promovem.
    port = rt.HardenedBridgePort(16004)
    old = Modem(0x1111, OLD_IP)
    old.alive = False
    port.remote_writer = old
    port.remote_peer = (OLD_IP, 40000)
    candidate = Modem(0, NEW_IP)
    probe_task = asyncio.create_task(port._probe_protected_session(candidate))
    await asyncio.sleep(0.3)
    assert not probe_task.done()  # sem prova ainda: espera, não recusa
    for _ in range(2):  # o Rapid tenta ler na antiga; nenhum byte volta
        port.bytes_tx += 12
        port._silent_read_timeouts += 1
        await asyncio.sleep(0.3)
    verdict, detail = await asyncio.wait_for(probe_task, 2)
    assert verdict == "dead" and "do Rapid" in detail, (verdict, detail)
    h = Harness(16005)  # e de ponta a ponta: leituras reais do Rapid na antiga morta contam
    await h.start()
    h.old.alive = False
    await asyncio.sleep(2 * T + 0.5)
    silent = h.port._silent_read_timeouts
    assert silent >= 1, silent
    await h.finish()

    # H3) candidata fecha entre o veredito e a promoção: nada promovido, antiga intocada.
    h = Harness(16006)
    await h.start()
    h.stop.set()
    await h.poll_task
    new = Modem(0x2222, NEW_IP)

    async def dead_but_candidate_left(candidate, candidate_ip=None):
        candidate.close()
        return "dead", "simulado"

    h.port._probe_protected_session = dead_but_candidate_left
    h.connect(new)
    await asyncio.sleep(0.3)
    assert h.port.remote_writer is h.old and not h.old.closed
    assert h.stats()["staleTakeover"] == takeover(probed=1, candidateGone=1), h.stats()
    assert h.stats()["replaced"] == 0
    await h.finish()
    print("H) rev 83: barreira/correlação que limpa a antiga = morta; leituras do Rapid sem byte promovem "
          "sem cache; candidata fechada antes da promoção não derruba a antiga: OK")

    # I1) Unit A morta (controlador desligado) + Unit B respondendo: sessão viva, candidata fechada.
    h = Harness(16007)
    await h.start()
    h.stop.set()
    await h.poll_task
    unit_a = bridge.read_holding_pdu(100, 2)
    h.port._probe_reads = {9: (unit_a, time.monotonic())}  # a sonda insiste na Unit A (morta)
    real_write = h.old.write

    def write_dead_unit_9(data, real_write=real_write):
        if data[6] == 9:
            h.old.frames.append(bytes(data))  # Unit 9 morta: nada volta
            return
        real_write(data)

    h.old.write = write_dead_unit_9
    new = Modem(0x2222, NEW_IP)
    h.connect(new)

    async def rapid_reads_unit_b():
        for _ in range(12):  # o Rapid segue lendo a Unit 1 (B), que responde
            await h.port.transact(1, 1, READ_2)
            await asyncio.sleep(0.15)

    rapid = asyncio.create_task(rapid_reads_unit_b())
    took = await h.wait(lambda: new.closed or h.port.remote_writer is new, 4 * T + 2)
    rapid.cancel()
    await asyncio.gather(rapid, return_exceptions=True)
    assert took is not None and new.closed and h.port.remote_writer is h.old and not h.old.closed, \
        (took, new.closed, h.port.remote_writer is new)
    assert h.stats()["staleTakeover"]["keptAlive"] == 1 and h.stats()["replaced"] == 0, h.stats()
    await h.finish()

    # I1b) contador do Rapid: timeouts da Unit A intercalados com RX da B não são "silenciosos".
    port = rt.HardenedBridgePort(16008)
    old = Modem(0x1111, OLD_IP)
    port.remote_writer, port.remote_peer = old, (OLD_IP, 40000)
    port._probe_reads = {}
    candidate = Modem(0, NEW_IP)
    probe_task = asyncio.create_task(port._probe_protected_session(candidate))
    await asyncio.sleep(0.2)
    port.bytes_tx += 12
    port._silent_read_timeouts += 1  # Unit A: timeout sem byte
    await asyncio.sleep(0.2)
    port.bytes_tx += 12
    port.bytes_rx += 9               # Unit B: resposta no meio
    verdict, detail = await asyncio.wait_for(probe_task, 2)
    assert verdict == "alive", (verdict, detail)

    # I2) MBAP parcial: bytes no buffer do reader sem frame completo = viva.
    port = rt.HardenedBridgePort(16009)
    old = Modem(0x1111, OLD_IP)
    port.remote_reader, port.remote_writer, port.remote_peer = old.reader, old, (OLD_IP, 40000)
    port._probe_reads = {}
    probe_task = asyncio.create_task(port._probe_protected_session(Modem(0, NEW_IP)))
    await asyncio.sleep(0.2)
    old.reader.feed_data(b"\x00\x07\x00")  # 3 de 7 bytes do cabeçalho MBAP
    verdict, detail = await asyncio.wait_for(probe_task, 2)
    assert verdict == "alive" and "3 B" in detail, (verdict, detail)
    assert port.bytes_rx == 0  # não consumido: só o marcador de chegada viu
    print("I) rev 84: Unit A morta + Unit B respondendo = viva (timeouts não consecutivos); MBAP parcial "
          "(3 B no buffer) = viva: OK")

    # J) Rapid parado > 30 s: último RX velho, socket antigo saudável. Antes, outro IP substituía direto.
    h = Harness(16010)
    await h.start()
    h.stop.set()
    await h.poll_task
    old_rx = int(time.time()) - 60
    h.port.last_rx_at = h.port.connected_at = old_rx  # nada recebido há 60 s (> REPLACE_ACTIVE_AFTER)
    assert not h.port._active_peer_is_protected(rt.ipaddress.ip_address(NEW_IP), int(time.time()))
    before = len(h.old.frames)
    new = Modem(0x2222, NEW_IP)
    h.connect(new)
    took = await h.wait(lambda: new.closed or h.port.remote_writer is new, 3)
    assert took is not None and new.closed and h.port.remote_writer is h.old and not h.old.closed, \
        (took, new.closed, h.port.remote_writer is new)
    assert len(h.old.frames) - before == 1 and h.old.frames[-1][7] == 3, h.old.frames[before:]  # 1 leitura de sonda
    assert h.stats()["staleTakeover"] == takeover(probed=1, keptAlive=1) and h.stats()["replaced"] == 0, h.stats()
    await h.finish()
    print(f"J) rev 85: Rapid parado há 60 s + antiga saudável: sonda de leitura respondida, candidata fechada "
          f"em {took:.2f}s (antes: substituição direta): OK")

asyncio.run(main())
print("RC Geradores sessão meio-morta não bloqueia reconexão do modem (FAB-0114): OK")
