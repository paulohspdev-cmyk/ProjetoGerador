"""RCG-07 Setor 4 (10): métricas do contrato v1 (E02) no arquivo de status.

Contrato: docs/technical/BRIDGE_METRICS_CONTRACT.md (E02); verificador ops/bridge_metrics_check.py.
Aqui o tráfego é real pelo caminho Rapid (HardenedBridgePort.transact) com um modem simulado, e
cada resultado vai para exatamente um contador: ok, exceção do controlador, timeout, fila cheia,
expirado na fila e erro de enquadramento; sessões aceitas, recusadas por motivo e encerradas por
FIN e por erro; Units sem tráfego dos geradores aparecem; processo com sonda de atraso do loop,
gravação do status e reloads. Com o verificador do E02 presente (integração), ele deve sair 0.
"""

import asyncio
import json
import os
import struct
import subprocess
import sys
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-metrics-v1-", ignore_cleanup_errors=True)
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "metrics.db")
os.environ["RC_BRIDGE_STATUS_FILE"] = str(Path(tmp.name) / "bridge-status.json")
os.environ["RC_RAPID_REQUIRE_ALLOWLIST"] = "0"
os.environ["RC_RAPID_CONNECT_RATE_LIMIT"] = "1000"
os.environ["RC_RAPID_BRIDGE_TIMEOUT"] = "0.5"
os.environ["RC_BRIDGE_QUEUE_TIMEOUT"] = "1"
os.environ["RC_BRIDGE_INSTANCE"] = "a"
for _name in [k for k in os.environ if k.startswith("RC_RAPID_REMOTE_ALLOWED_CIDRS")]:
    os.environ.pop(_name)

from app import bridge, bridge_runtime as rt, db  # noqa: E402

db.init_db()
READ = bridge.read_holding_pdu(100, 1)
FORBIDDEN = ("password", "senha", "secret", "token", "credential", "accesscode", "payload", "frame",
             "rawhex", "pdu")


class Modem:
    """Unit 1: ok; Unit 2: exceção 0x02 do controlador; Unit 3: mudo; Unit 4: forma inválida."""

    def __init__(self, ip="10.0.0.40"):
        self.reader = asyncio.StreamReader()
        self.closed = False
        self.ip = ip

    def write(self, data):
        tid, _p, _l, unit = struct.unpack(">HHHB", data[:7])
        reply = {1: bytes([3, 2, 0, 9]), 2: bytes([0x83, 0x02]), 4: bytes([3, 4, 0, 9, 0, 9])}.get(unit)
        if reply is not None and not self.closed:
            self.reader.feed_data(bridge.mbap(tid, unit, reply))

    async def drain(self):
        return None

    def is_closing(self):
        return self.closed

    def close(self):
        if not self.closed:
            self.closed = True

    async def wait_closed(self):
        while not self.closed:
            await asyncio.sleep(0.01)

    def get_extra_info(self, name, default=None):
        return (self.ip, 40000) if name == "peername" else default


def scan(node, path=""):
    if isinstance(node, dict):
        for key, value in node.items():
            low = str(key).lower().replace("_", "")
            assert not any(part in low for part in FORBIDDEN), f"chave proibida {path}.{key}"
            scan(value, f"{path}.{key}")
    elif isinstance(node, list):
        for i, value in enumerate(node):
            scan(value, f"{path}[{i}]")


async def main():
    probe = asyncio.create_task(rt.loop_lag_probe())
    await rt.reconcile_once()  # sem geradores: 1 reload concluído

    port = rt.HardenedBridgePort(17501)
    bridge.bridges[17501] = port
    modem = Modem()
    session = asyncio.create_task(port.accept_remote(modem.reader, modem))
    await asyncio.sleep(0.05)

    for _ in range(5):
        assert await port.transact(1, 1, READ) == bytes([3, 2, 0, 9])
    assert await port.transact(1, 2, READ) == bytes([0x83, 0x02])  # exceção do controlador
    assert await port.transact(1, 3, READ) == bridge.exception_pdu(3, 11)  # timeout

    # Fila: comando segurando o enlace; 10 pedidos -> 8 esperam (expiram em 1 s), 2 recusados.
    await port.remote_lock.acquire()
    results = await asyncio.gather(*(port.transact(1, 1, READ) for _ in range(10)))
    port.remote_lock.release()
    assert results.count(bridge.exception_pdu(3, 6)) == 10, results

    # Enquadramento: resposta com forma inválida -> framingError e sessão encerrada (erro).
    assert await port.transact(1, 4, READ) == bridge.exception_pdu(3, 11)
    await asyncio.sleep(0.05)

    # Nova sessão; depois FIN do modem -> próximo pedido vê EOF -> encerramento por FIN.
    port._clear_unit_backoff()
    modem2 = Modem()
    session2 = asyncio.create_task(port.accept_remote(modem2.reader, modem2))
    await asyncio.sleep(0.05)
    assert await port.transact(1, 1, READ) == bytes([3, 2, 0, 9])
    modem2.reader.feed_eof()
    await port.transact(1, 1, READ)
    await asyncio.sleep(0.05)

    class Rejected:
        def get_extra_info(self, name, default=None):
            return ("203.0.113.9", 1) if name == "peername" else default

        def close(self):
            pass

        async def wait_closed(self):
            pass

        def is_closing(self):
            return True

    await port._reject(Rejected(), "origem fora da allowlist")
    await port._reject(Rejected(), "limite de conexões por minuto excedido")

    await asyncio.sleep(1.0)  # sonda de atraso do loop acumula amostras
    by_port = {17501: [
        {"generatorId": "g1", "tag": "G1", "unit": 1, "rapidDeviceNum": 1, "transport": "reverse_tcp",
         "remoteFraming": "modbus_tcp"},
        {"generatorId": "g5", "tag": "G5", "unit": 5, "rapidDeviceNum": 5, "transport": "reverse_tcp",
         "remoteFraming": "modbus_tcp"},
    ]}
    await rt.publish_status(by_port)
    await rt.publish_status(by_port)  # 2ª gravação: statusWriteMs com amostra
    status = json.loads(Path(os.environ["RC_BRIDGE_STATUS_FILE"]).read_text(encoding="utf-8"))

    assert status["metricsVersion"] == 1 and status["instance"] == "a"
    proc = status["process"]
    for key in ("startedAt", "fds", "fdLimit", "tasks", "rssBytes", "reloads", "reloadErrors"):
        assert isinstance(proc[key], int) and proc[key] >= 0, (key, proc[key])
    assert proc["fdLimit"] > 0 and proc["reloads"] >= 1 and proc["rssBytes"] > 0, proc
    assert proc["loopLagMs"]["p95"] is not None and proc["statusWriteMs"]["max"] is not None, proc
    print(f"process: fds={proc['fds']} ({proc['fdsSource']}) fdLimit={proc['fdLimit']} tasks={proc['tasks']} "
          f"rss={proc['rssBytes'] // 1024} KiB loopLag p95={proc['loopLagMs']['p95']} ms "
          f"statusWrite max={proc['statusWriteMs']['max']} ms reloads={proc['reloads']}: OK")

    item = next(p for p in status["ports"] if p["remotePort"] == 17501)
    m = item["metrics"]
    req = m["requests"]
    # 5 ok + exceção U2 + timeout U3 + 10 na fila + forma inválida U4 + 1 ok + 1 após FIN (0x0B).
    assert req == {"total": 20, "ok": 6, "exception": 2, "timeout": 1, "expired": 8,
                   "rejectedQueueFull": 2, "framingError": 1}, req
    done = sum(v for k, v in req.items() if k != "total")
    assert done == req["total"], req  # nada em andamento: todo pedido em exatamente 1 resultado
    s = m["sessions"]
    assert s["accepted"] == 2 and s["closedRst"] == 1 and s["closedFin"] == 1, s
    assert s["rejected"]["allowlist"] == 1 and s["rejected"]["rateLimit"] == 1, s
    q = m["queue"]
    assert q["limit"] == 8 and q["max"] == 8 and q["depth"] == 0 and q["waitMsP95"] is not None, q
    assert m["latencyMs"]["p50"] is not None and m["lastValidResponseAt"] and m["rapidClients"] == 0, m
    print(f"porta: pedidos {req} (soma = total); sessões aceitas 2, FIN 1, erro 1, recusas allowlist 1 "
          f"/ taxa 1; fila limite 8 máx 8; latência p50 {m['latencyMs']['p50']} ms: OK")

    units = {u["unit"]: u for u in item["units"]}
    assert set(units) >= {1, 2, 3, 4, 5}, sorted(units)
    assert units[1]["ok"] == 6 and units[1]["consecutiveFailures"] >= 0
    assert units[2]["exception"] == 1 and units[3]["timeout"] == 1 and units[4]["crcError"] == 0, units
    assert units[1]["backoffUntil"] and units[3]["backoffUntil"] is None, units  # nova sessão limpou U3
    assert units[5]["requests"] == 0 and units[5]["lastOkAt"] is None, units[5]  # gerador sem tráfego
    print("units: por controladora, incluindo a Unit 5 do gerador sem tráfego; backoff da Unit muda: OK")

    scan(status)
    print("Nenhuma chave proibida (credencial/payload/frame/pdu/token) no status: OK")

    checker = Path(__file__).resolve().parents[2] / "ops" / "bridge_metrics_check.py"
    if checker.exists():
        out = subprocess.run([sys.executable, str(checker), "--require-v1",
                              os.environ["RC_BRIDGE_STATUS_FILE"]], capture_output=True, text=True,
                             timeout=60)
        assert out.returncode == 0, out.stdout + out.stderr
        print("Verificador do E02 (ops/bridge_metrics_check.py --require-v1): saída 0: OK")
    else:
        print("SKIP: ops/bridge_metrics_check.py (E02) ausente nesta branch; roda na integração")

    for task in (probe, session, session2):
        task.cancel()
    await asyncio.gather(probe, session, session2, return_exceptions=True)
    bridge.bridges.pop(17501, None)


asyncio.run(main())
print("RC Geradores métricas do contrato v1 no status (RCG-07 Setor 4.10): OK")
