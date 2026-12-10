"""Regressão do incidente FAB-0071 (IB-COM web): CPU ociosa, prazo total por requisição,
fechamento de socket, uma conexão por controladora, "ocupado" != falha, backoff saturado.

Fixtures reais (FAB-0076, curl na VM, só GET, nonce mascarado): tela de login do G-204 e do
G-127 e a página "Too many other clients connected". NÃO há captura autenticada de página de
valores: o AccessCode não foi lido, por ordem. A equivalência de valores usa a página de
valores sintética deste teste, o diferencial aleatório e as páginas reais disponíveis.
"""

import os
import random
import re
import html as html_lib
import socket
import tempfile
import threading
import time
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-ibcom-cpu-")
os.environ["RC_IBCOM_WEB_STATUS_FILE"] = str(Path(tmp.name) / "ibcom-status.json")
os.environ["RC_IBCOM_ACCESS_CODE_G1"] = "0"
os.environ["RC_IBCOM_ACCESS_CODE_G2"] = "0"

from app import ibcom_web  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "ibcom"
REAL_PAGES = {p.name: p.read_bytes().decode("latin1") for p in sorted(FIXTURES.glob("*.htm"))}
VALUES_PAGE = (
    "<html><body><table>"
    "<tr><th>Scada</th><th>x</th></tr>"
    '<tr class="a"><td><b>RPM</b></td><td> 1500 </td></tr>'
    "<TR><TD>Gen freq</TD><TD>60,0</TD></TR>"
    "<tr><td>Engine state</td><td>Running&nbsp;</td><td>extra</td></tr>"
    "<tr><td>only</td></tr>"
    "<tr><td>Ubat</td><td>27.1</td></tr>"
    "</table></body></html>"
)
TRUNCATED = "<html><table>" + "<tr><td>a" * 20000  # ~180 KB, nenhuma linha fechada


def old_rows(page):
    """Implementação anterior (referência exata de equivalência)."""
    def strip(cell):
        value = re.sub(r"<[^>]+>", " ", cell)
        value = html_lib.unescape(value)
        return re.sub(r"\s+", " ", value).strip()
    out = {}
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page, flags=re.I | re.S):
        cells = [strip(c) for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, flags=re.I | re.S)]
        cells = [c for c in cells if c]
        if len(cells) >= 2 and cells[0] not in {"Scada", "Groups"}:
            out[cells[0]] = cells[1]
    return out


# 1) Equivalência: páginas reais (login com tabelas aninhadas e "too many"), página de valores
#    do teste e diferencial aleatório (aninhamento, tags sem fechar, <thead>, maiúsculas).
assert len(REAL_PAGES) == 3, sorted(REAL_PAGES)
for name, page in REAL_PAGES.items():
    assert ibcom_web._rows(page) == old_rows(page), (name, ibcom_web._rows(page), old_rows(page))
assert ibcom_web._Session._needs_login(REAL_PAGES["g204_login_values5.htm"])
assert ibcom_web._Session._needs_login(REAL_PAGES["g127_login_values5.htm"])
assert "Too many other clients connected" in REAL_PAGES["no_slot.htm"]
assert ibcom_web._rows(VALUES_PAGE) == old_rows(VALUES_PAGE)
assert ibcom_web._rows(VALUES_PAGE)["RPM"] == "1500"
TOKENS = ["<tr>", "</tr>", "<TR class=x>", "<td>", "</td>", "<TD>", "</TD>", "<th>", "</th>",
          "<thead>", "</thead>", "<table>", "</table>", "<b>", "</b>", "RPM", "1500", "Ubat",
          " ", "&nbsp;", "a", "<tdx>", "<track>", "</ tr>", "Scada", "x<y", "<br/>"]
rng = random.Random(20261210)
for _ in range(4000):
    page = "".join(rng.choice(TOKENS) for _ in range(rng.randint(0, 40)))
    assert ibcom_web._rows(page) == old_rows(page), page
print(f"Parser IB-COM equivalente ao anterior: 3 páginas reais FAB-0076 (login aninhado, "
      f"'too many'), página de valores do teste e 4000 casos aleatórios: OK")

# 2) Linear: página truncada de ~180 KB (proteção; a hipótese não foi confirmada no FAB-0076).
started = time.process_time()
assert ibcom_web._rows(TRUNCATED) == {}
parse_cpu = time.process_time() - started
assert parse_cpu < 0.5, f"parser quadrático: {parse_cpu:.2f}s de CPU"
for _ in range(20000):
    cell = "".join(rng.choice(["<", ">", "a", "<>", "<b>", " ", "x<y", ">>"]) for _ in range(rng.randint(0, 30)))
    assert ibcom_web._strip_tags(cell) == re.sub(r"<[^>]+>", " ", cell), cell
started = time.process_time()
ibcom_web._rows("<tr><td>" + "<" * 200000 + "</td><td>1</td></tr>")
assert time.process_time() - started < 0.5, "limpeza de tags quadrática"
print(f"Parser IB-COM em página truncada (180 KB): {parse_cpu * 1000:.0f} ms de CPU: OK")

# Servidor IB-COM falso (loopback) com os comportamentos medidos no FAB-0076 e os do Q01.
mode = {"value": "values"}
active = {"now": 0, "max": 0, "accepted": 0, "closed_by_client": 0, "ttfb_now": 0, "ttfb_max": 0}
lock = threading.Lock()
srv = socket.socket()
srv.bind(("127.0.0.1", 0))
srv.listen(64)
port = srv.getsockname()[1]


def body_for(kind):
    return {
        "values": VALUES_PAGE,
        "trunc": TRUNCATED,
        "busy": REAL_PAGES["no_slot.htm"],
        "login": REAL_PAGES["g204_login_values5.htm"],
    }[kind].encode("latin1")


def serve(conn):
    with lock:
        active["now"] += 1
        active["accepted"] += 1
        active["max"] = max(active["max"], active["now"])
    try:
        conn.settimeout(15)
        req = b""
        while b"\r\n\r\n" not in req:
            data = conn.recv(4096)
            if not data:
                return
            req += data
        kind = mode["value"]
        if kind == "hang":
            time.sleep(12)
            return
        if kind == "slow_headers":  # cabeçalhos gotejados: progresso dentro de cada recv
            conn.sendall(b"HTTP/1.0 200 OK\r\n")
            for i in range(30):
                conn.sendall(b"X-Slow-%d: 1\r\n" % i)
                time.sleep(0.15)
            conn.sendall(b"\r\n" + body_for("values"))
            return
        if kind in {"redirect307", "redirect302"}:
            # Lê o corpo do POST antes de responder: fechar com dado não lido gera RST.
            head, _, body = req.partition(b"\r\n\r\n")
            length = int(re.search(rb"(?i)content-length:\s*(\d+)", head).group(1)) if b"ength" in head else 0
            while len(body) < length:
                chunk = conn.recv(4096)
                if not chunk:
                    break
                body += chunk
            code = b"307 Temporary Redirect" if kind == "redirect307" else b"302 Found"
            conn.sendall(b"HTTP/1.0 " + code + b"\r\nLocation: http://127.0.0.1:%d/STEAL.HTM\r\n\r\n" % other_port)
            return
        if kind == "eof":  # cabeçalhos e corpo vazio, fecha
            conn.sendall(b"HTTP/1.0 200 OK\r\n\r\n")
            return
        if kind == "drip":
            conn.sendall(b"HTTP/1.0 200 OK\r\n\r\n")
            for _ in range(60):
                conn.sendall(b"<tr><td>x</td></tr>")
                time.sleep(0.15)
            return
        if kind == "ttfb":  # FAB-0076: TTFB de 3,61 s no G-127
            with lock:
                active["ttfb_now"] += 1
                active["ttfb_max"] = max(active["ttfb_max"], active["ttfb_now"])
            try:
                time.sleep(3.6)
            finally:
                with lock:
                    active["ttfb_now"] -= 1
            kind = "values"
        body = body_for("busy" if kind == "busy" else kind)
        conn.sendall(b"HTTP/1.0 200 OK\r\nConnection: close\r\n\r\n" + body)
        if mode.get("hold_after_body"):  # FAB-0076: socket preso 10 s após o corpo
            conn.settimeout(10)
            try:
                if conn.recv(1) == b"":
                    with lock:
                        active["closed_by_client"] += 1
            except OSError:
                pass
    except OSError:
        pass
    finally:
        conn.close()
        with lock:
            active["now"] -= 1


other = socket.socket()  # "outro host": não pode receber nada
other.bind(("127.0.0.1", 0))
other.listen(8)
other_port = other.getsockname()[1]
other_hits = {"n": 0}


def accept_other():
    while True:
        conn, _ = other.accept()
        other_hits["n"] += 1
        conn.close()


threading.Thread(target=accept_other, daemon=True).start()


def accept():
    while True:
        conn, _ = srv.accept()
        threading.Thread(target=serve, args=(conn,), daemon=True).start()


threading.Thread(target=accept, daemon=True).start()
generators = [
    {"id": gid, "controller_model": "InteliGen NT BaseBox", "transport": "modbus_tcp_direct",
     "host": f"127.0.0.1:{port}"}
    for gid in ("G1", "G2")
]
session = ibcom_web._Session(generators[0])


def timed_open(path="values5.htm"):
    t0 = time.monotonic()
    try:
        return session._open(path), time.monotonic() - t0
    except Exception as exc:  # noqa: BLE001
        return exc, time.monotonic() - t0


# 3) Prazo TOTAL por requisição (connect + cabeçalhos + corpo) e corpo até </html>.
ibcom_web._PAGE_DEADLINE = 1.0
for kind in ("slow_headers", "drip", "hang"):
    mode["value"] = kind
    result, elapsed = timed_open()
    assert isinstance(result, TimeoutError), (kind, result)
    assert elapsed < 1.6, f"{kind}: prazo total não respeitado ({elapsed:.2f}s)"
mode["value"] = "eof"
result, elapsed = timed_open()
assert result == "" and elapsed < 1.0, (result, elapsed)
ibcom_web._PAGE_DEADLINE = 8.0
mode.update(value="values", hold_after_body=True)
closed_before = active["closed_by_client"]
result, elapsed = timed_open()
assert result.endswith("</html>") and elapsed < 1.0, f"esperou o IB-COM fechar o socket: {elapsed:.2f}s"
time.sleep(0.3)
assert active["closed_by_client"] == closed_before + 1, "o app deve fechar o socket ele mesmo"
mode["hold_after_body"] = False
mode["value"] = "ttfb"
result, elapsed = timed_open()
assert isinstance(result, str) and "RPM" in result and 3.5 <= elapsed < 5.0, (result, elapsed)
print("IB-COM: prazo total vale para cabeçalhos lentos, corpo gotejado e hang; EOF ok; página "
      f"com socket preso volta em < 1 s e o app fecha; TTFB 3,6 s aceito ({elapsed:.1f}s): OK")

# 4) Uma conexão por vez por controladora, mesmo entre sessões (logout x nova leitura).
mode["value"] = "ttfb"
other = ibcom_web._Session(generators[0])  # mesma controladora, outra sessão
active["ttfb_max"] = 0


def locked_page(sess):
    with sess.lock:
        sess.page("values5.htm")


threads = [threading.Thread(target=locked_page, args=(s,)) for s in (session, other)]
for thread in threads:
    thread.start()
for thread in threads:
    thread.join(20)
assert active["ttfb_max"] == 1, f"conexões simultâneas na mesma controladora: {active['ttfb_max']}"
assert session.lock is other.lock
print("IB-COM: sessões da mesma controladora serializadas (máx. 1 conexão aberta): OK")

# 5) "Too many other clients connected" (página real) = ocupado: não é falha, retry curto.
mode["value"] = "busy"
ibcom_web._cache.clear()
ibcom_web._sessions.clear()
ibcom_web._refresh(generators[0])
entry = ibcom_web._cache["G1"]
assert entry.get("busy") and entry["failures"] == 0 and entry["retry_after"] == ibcom_web._BUSY_RETRY, entry
assert entry["refreshing"] is False and "ocupado" in entry["error"]
assert active["accepted"] > 0
print(f"IB-COM 'Too many other clients' (página real): ocupado, sem contar falha, nova tentativa "
      f"em {entry['retry_after']:.0f}s: OK")

# 5b) Redirecionamento NUNCA é seguido (POST de login com hash não vai a outro host) e o
#     esquema é explícito: só http; https/outros são recusados, nunca rebaixados.
for kind, args in (("redirect307", ("VALUES5.HTM", b"q=&pA=HASH")), ("redirect302", ("values5.htm",))):
    mode["value"] = kind
    try:
        session._open(*args)
        raise AssertionError(f"{kind} deveria ser recusado")
    except RuntimeError as exc:
        assert "redirecionamento" in str(exc), exc
time.sleep(0.3)
assert other_hits["n"] == 0, "o app seguiu o redirecionamento para outro host"
assert ibcom_web._ibcom_base_url("10.60.5.156") == "http://10.60.5.156/"
assert ibcom_web._ibcom_base_url(" http://10.60.5.156:8080 ") == "http://10.60.5.156:8080/"
for bad in ("https://10.60.5.156", "HTTPS://h", "ftp://h", "h/evil", "user@h", ""):
    try:
        ibcom_web._ibcom_base_url(bad)
        raise AssertionError(f"host {bad!r} deveria ser recusado")
    except ValueError:
        pass
https_gen = {**generators[0], "id": "G1", "host": "https://127.0.0.1:%d" % port}
accepted_before = active["accepted"]
ibcom_web._cache.clear()
ibcom_web._sessions.clear()
ibcom_web._refresh(https_gen)
entry = ibcom_web._cache["G1"]
assert "não suportado" in entry["error"] and entry["refreshing"] is False, entry
assert active["accepted"] == accepted_before, "https não pode virar conexão http"
ibcom_web._cache.clear()
ibcom_web._sessions.clear()
print("IB-COM: 307 (POST de login) e 302 recusados sem contatar o outro host; só http, https "
      "recusado explicitamente sem conexão: OK")

# 6) CPU ociosa sem tráfego: IB-COM com página truncada e com hang.
ibcom_web._cache.clear()
ibcom_web._sessions.clear()
for kind in ("trunc", "hang"):
    mode["value"] = kind
    ibcom_web._cache.clear()
    spawned = {"n": 0}
    original_start = threading.Thread.start

    def counting_start(self):
        if getattr(self, "_target", None) is ibcom_web._refresh:
            spawned["n"] += 1
        return original_start(self)

    threading.Thread.start = counting_start
    cpu0, wall0 = time.process_time(), time.monotonic()
    ibcom_web.start_background(lambda: generators)
    time.sleep(6)
    cpu, wall = time.process_time() - cpu0, time.monotonic() - wall0
    ibcom_web.stop_background()
    threading.Thread.start = original_start
    assert cpu / wall < 0.10, f"{kind}: CPU sem tráfego {100 * cpu / wall:.0f}% (busy-loop)"
    assert spawned["n"] == 2, f"{kind}: refresh disparado repetidamente: {spawned['n']}"
    print(f"Sem tráfego, IB-COM {kind}: CPU {100 * cpu / wall:.1f}% em {wall:.0f}s, 1 refresh por gerador: OK")

# 7) Backoff saturado: 1200 falhas não geram OverflowError e 'refreshing' é liberado.
assert [ibcom_web._retry_after(n) for n in (1, 2, 3, 4, 5, 9, 1200, 10**9)] == [
    60.0, 120.0, 240.0, 300.0, 300.0, 300.0, 300.0, 300.0]
ibcom_web._cache.clear()
ibcom_web._cache["G1"] = {"at": 0.0, "data": None, "error": "x", "refreshing": True, "failures": 1199}
original_read = ibcom_web._Session.read
ibcom_web._Session.read = lambda self: (_ for _ in ()).throw(RuntimeError("values5.htm: timed out"))
ibcom_web._refresh(generators[0])
entry = ibcom_web._cache["G1"]
assert entry["failures"] == 1200 and entry["retry_after"] == 300.0 and entry["refreshing"] is False, entry
calls = {"n": 0}
ibcom_web._Session.read = lambda self: calls.__setitem__("n", calls["n"] + 1) or {}
for _ in range(50):
    ibcom_web.telemetry(generators[0])
time.sleep(0.2)
assert calls["n"] == 0, "telemetry ignorou o backoff"
ibcom_web._Session.read = lambda self: {"values": {"rpm": 1500}, "at": int(time.time()), "detail": {}}
ibcom_web._refresh(generators[0])
assert ibcom_web._cache["G1"]["failures"] == 0


# 8) try/finally: BaseException no refresh ainda libera 'refreshing'.
def exploding_read(self):
    raise KeyboardInterrupt("sintético")


ibcom_web._Session.read = exploding_read
try:
    ibcom_web._refresh(generators[1])
except KeyboardInterrupt:
    pass
ibcom_web._Session.read = original_read
assert ibcom_web._cache["G2"]["refreshing"] is False
print("Backoff IB-COM saturado (1200 falhas = 300 s, sem OverflowError), 50 GETs na janela sem "
      "refresh, sucesso zera, try/finally com BaseException: OK")

print("Declaração: não há captura autenticada de página de valores (AccessCode não lido, por ordem).")
print("RC Geradores IB-COM sem busy-loop e com prazo total (FAB-0071/FAB-0076): OK")
