"""RCG-07 Setor 4 (8) / P4: log "conexão perdida" sem repetir a cada 30 s.

Achado P4 (FAB-0086): sem modem, cada Unit registrava "conexão perdida" a cada backoff de 30 s
(91 % do journal). Aqui: 4 Units consultados por 1 h simulada sem modem (rodadas de 30 s) ->
1 registro + resumos a cada 10 min, repetições contadas; na nova sessão 1 registro com o total;
queda de uma sessão ATIVA continua sempre registrada.
"""

import asyncio
import os
import struct
import time as real_time

os.environ["RC_RAPID_REQUIRE_ALLOWLIST"] = "0"
for _name in [k for k in os.environ if k.startswith("RC_RAPID_REMOTE_ALLOWED_CIDRS")]:
    os.environ.pop(_name)
os.environ.pop("RC_BRIDGE_LOSS_LOG_SUMMARY", None)
import tempfile  # noqa: E402

_tmp = tempfile.TemporaryDirectory(prefix="rc-bridge-loss-log-")
os.environ["RC_DATA_DIR"] = _tmp.name
os.environ["RC_DB_FILE"] = os.path.join(_tmp.name, "bridge-loss-log.db")

from app import bridge, bridge_runtime as rt  # noqa: E402
from app import config as _config  # noqa: E402
from pathlib import Path as _Path  # noqa: E402

# RCG-08 F05-01: banco do teste isolado, nunca o padrão /var/lib (D:/var no Windows).
assert _Path(_config.DB_FILE).resolve().is_relative_to(_Path(_tmp.name).resolve()), _config.DB_FILE

assert rt.LOSS_LOG_SUMMARY_SECONDS == 600
READ = bridge.read_holding_pdu(100, 1)
lines: list[str] = []
real_log = bridge.log
bridge.log = lambda message: lines.append(message)


class Clock:
    now = 1000.0

    @staticmethod
    def monotonic():
        return Clock.now

    @staticmethod
    def time():
        return real_time.time()


rt.time = Clock


class Modem:
    def __init__(self):
        self.reader = asyncio.StreamReader()
        self.closed = False

    def write(self, data):
        if self.closed:
            return
        tid, _p, _l, unit = struct.unpack(">HHHB", data[:7])
        self.reader.feed_data(bridge.mbap(tid, unit, bytes([3, 2, 0, 7])))

    async def drain(self):
        return None

    def is_closing(self):
        return self.closed

    def close(self):
        if not self.closed:
            self.closed = True
            self.reader.feed_eof()

    async def wait_closed(self):
        while not self.closed:
            await asyncio.sleep(0.01)

    def get_extra_info(self, name, default=None):
        return ("10.0.0.30", 40001) if name == "peername" else default


async def main():
    port = rt.HardenedBridgePort(17401)
    units = (1, 2, 3, 4)
    for _round in range(120):  # 1 h, uma rodada a cada 30 s (fim do backoff)
        port._unit_backoff_until.clear()
        for unit in units:
            assert await port.transact(1, unit, READ) == bridge.exception_pdu(3, 11)
        Clock.now += 30
    lost = [x for x in lines if "conexão perdida" in x]
    summaries = [x for x in lines if "sem modem há" in x]
    assert len(lost) == 1, lost
    assert 5 <= len(summaries) <= 6, summaries
    assert port.snapshot()["connectionLossLogsSuppressed"] == 479
    print(f"1 h sem modem, 4 Units (antes: 480 registros): {len(lost)} registro + {len(summaries)} "
          f"resumos de 10 min; 479 repetições contadas: OK")

    lines.clear()
    modem = Modem()
    session = asyncio.create_task(port.accept_remote(modem.reader, modem))
    await asyncio.sleep(0.05)
    reconnect = [x for x in lines if "nova sessão do modem" in x]
    assert len(reconnect) == 1 and "3600s" in reconnect[0], lines
    _out = await port.transact(1, 1, READ)
    assert _out == bytes([3, 2, 0, 7]), (_out, lines)
    print(f"Nova sessão: 1 registro com a duração e o total suprimido ({reconnect[0].split('; ')[-1]}): OK")

    lines.clear()
    modem.close()  # queda da sessão ATIVA: sempre registrada
    await asyncio.sleep(0.05)
    port.remote_writer = port.remote_writer or modem  # garante o pedido na sessão que caiu
    await port.transact(1, 2, READ)
    for _ in range(10):
        port._unit_backoff_until.clear()
        await port.transact(1, 3, READ)
        Clock.now += 30
    lost = [x for x in lines if "conexão perdida" in x]
    assert len(lost) == 1, lines
    print("Queda de sessão ativa registrada; repetições seguintes sem modem suprimidas: OK")
    session.cancel()
    await asyncio.gather(session, return_exceptions=True)


asyncio.run(main())
bridge.log = real_log
print("RC Geradores log de conexão perdida sem repetição (RCG-07 Setor 4.8 / P4): OK")
