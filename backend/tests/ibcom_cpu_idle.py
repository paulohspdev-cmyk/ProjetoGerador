"""Regressão do incidente FAB-0071 (IB-COM): API sem tráfego não pode girar CPU.

Antes: _rows usava ``<tr[^>]*>(.*?)</tr>``, quadrático numa página truncada (muitos ``<tr``
sem ``</tr>``); as threads de fundo do IB-COM ficavam a 100% de CPU. Também não havia teto
de tempo/bytes por página nem backoff entre falhas seguidas.
"""

import os
import re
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

GOOD = (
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
    """Implementação anterior (referência de equivalência)."""
    def strip(cell):
        value = re.sub(r"<[^>]+>", " ", cell)
        import html
        value = html.unescape(value)
        return re.sub(r"\s+", " ", value).strip()
    out = {}
    for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page, flags=re.I | re.S):
        cells = [strip(c) for c in re.findall(r"<t[dh][^>]*>(.*?)</t[dh]>", row, flags=re.I | re.S)]
        cells = [c for c in cells if c]
        if len(cells) >= 2 and cells[0] not in {"Scada", "Groups"}:
            out[cells[0]] = cells[1]
    return out


# 1) Equivalência do parser em página normal.
assert ibcom_web._rows(GOOD) == old_rows(GOOD), (ibcom_web._rows(GOOD), old_rows(GOOD))
assert ibcom_web._rows(GOOD)["RPM"] == "1500"
print(f"Parser IB-COM equivalente ao anterior: {ibcom_web._rows(GOOD)}: OK")

# 2) Linear: página truncada de ~180 KB.
started = time.process_time()
assert ibcom_web._rows(TRUNCATED) == {}
parse_cpu = time.process_time() - started
assert parse_cpu < 0.5, f"parser quadrático: {parse_cpu:.2f}s de CPU"
print(f"Parser IB-COM em página truncada (180 KB): {parse_cpu * 1000:.0f} ms de CPU: OK")

# Servidor IB-COM falso: modos trunc, hang e drip.
mode = {"value": "trunc"}
srv = socket.socket()
srv.bind(("127.0.0.1", 0))
srv.listen(64)
port = srv.getsockname()[1]


def serve(conn):
    try:
        conn.settimeout(10)
        req = b""
        while b"\r\n\r\n" not in req:
            data = conn.recv(4096)
            if not data:
                return
            req += data
        if mode["value"] == "hang":
            time.sleep(6)
            return
        if mode["value"] == "drip":
            conn.sendall(b"HTTP/1.0 200 OK\r\n\r\n")
            for _ in range(40):
                conn.sendall(b"<tr><td>x</td></tr>")
                time.sleep(0.2)
            return
        body = (TRUNCATED if mode["value"] == "trunc" else GOOD).encode()
        conn.sendall(b"HTTP/1.0 200 OK\r\nContent-Length: %d\r\n\r\n" % len(body) + body)
    except OSError:
        pass
    finally:
        conn.close()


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

# 3) Sem tráfego, IB-COM devolvendo página truncada: CPU ociosa (sem busy-loop).
cpu0, wall0 = time.process_time(), time.monotonic()
ibcom_web.start_background(lambda: generators)
time.sleep(6)
cpu, wall = time.process_time() - cpu0, time.monotonic() - wall0
assert cpu / wall < 0.10, f"CPU sem tráfego: {100 * cpu / wall:.0f}% (busy-loop)"
entry = ibcom_web._cache["G1"]
assert entry["refreshing"] is False and entry["failures"] == 1 and "RPM" in entry["error"], entry
print(f"Sem tráfego, IB-COM com página truncada: CPU {100 * cpu / wall:.1f}% em {wall:.0f}s; "
      f"refreshing liberado; próxima tentativa em {entry['retry_after']:.0f}s: OK")

# 4) IB-COM em timeout: continua ocioso e o laço não dispara refresh em série.
ibcom_web.stop_background()
ibcom_web._cache.clear()
mode["value"] = "hang"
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
threading.Thread.start = original_start
assert cpu / wall < 0.10, f"CPU com IB-COM em timeout: {100 * cpu / wall:.0f}%"
assert spawned["n"] == 2, f"refresh disparado repetidamente: {spawned['n']} (esperado 1 por gerador)"
print(f"Sem tráfego, IB-COM em timeout: CPU {100 * cpu / wall:.1f}%, {spawned['n']} refresh em 6 s: OK")
ibcom_web.stop_background()

# 5) Backoff: falhas seguidas espaçam a nova tentativa; sucesso zera.
assert [ibcom_web._retry_after(n) for n in (1, 2, 3, 4, 5, 9)] == [60.0, 120.0, 240.0, 300.0, 300.0, 300.0]
ibcom_web._cache.clear()
calls = {"n": 0}


def failing_read(self):
    calls["n"] += 1
    raise RuntimeError("timeout sintético em values5.htm")


original_read = ibcom_web._Session.read
ibcom_web._Session.read = failing_read
ibcom_web._refresh(generators[0])
ibcom_web._refresh(generators[0])
entry = ibcom_web._cache["G1"]
assert entry["failures"] == 2 and entry["retry_after"] == 120.0 and entry["refreshing"] is False, entry
before = calls["n"]
for _ in range(50):
    ibcom_web.telemetry(generators[0])  # 50 GETs dentro da janela de backoff
time.sleep(0.2)
assert calls["n"] == before, "telemetry ignorou o backoff"
ibcom_web._Session.read = lambda self: {"values": {"rpm": 1500}, "at": int(time.time()), "detail": {}}
ibcom_web._refresh(generators[0])
assert ibcom_web._cache["G1"]["failures"] == 0
ibcom_web._Session.read = original_read
print("Backoff IB-COM: 60/120/240/300 s; 50 GETs na janela não disparam refresh; sucesso zera: OK")

# 6) refreshing é liberado mesmo com erro inesperado (BaseException) no refresh.
def exploding_read(self):
    raise KeyboardInterrupt("sintético")


ibcom_web._Session.read = exploding_read
try:
    ibcom_web._refresh(generators[1])
except KeyboardInterrupt:
    pass
ibcom_web._Session.read = original_read
assert ibcom_web._cache["G2"]["refreshing"] is False
print("refresh IB-COM com erro inesperado libera 'refreshing' (try/finally): OK")

# 7) Página gotejada: teto de tempo total por página (o timeout do socket é por recv).
ibcom_web._PAGE_DEADLINE = 1.0
mode["value"] = "drip"
session = ibcom_web._Session(generators[0])
started = time.monotonic()
try:
    session._open("values5.htm")
    raise AssertionError("página gotejada deveria estourar o teto de tempo")
except TimeoutError:
    pass
elapsed = time.monotonic() - started
assert elapsed < 2.5, f"teto de tempo por página não respeitado: {elapsed:.1f}s"
print(f"Página IB-COM gotejada interrompida em {elapsed:.1f}s (teto 1 s no teste): OK")

print("RC Geradores IB-COM sem busy-loop (FAB-0071): OK")
