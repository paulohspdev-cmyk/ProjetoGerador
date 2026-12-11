import os
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-connectivity-evidence-")
data_dir = Path(tmp.name)
os.environ["RC_DATA_DIR"] = str(data_dir)
os.environ["RC_DB_FILE"] = str(data_dir / "test.db")

from app import db, traffic_store  # noqa: E402
from app.bridge_runtime import _parse_admission_ports  # noqa: E402
from app.diagnostics import _connection_diagnosis  # noqa: E402

db.init_db()

assert _parse_admission_ports("") == set()
assert _parse_admission_ports("15001-15003,15100") == {15001, 15002, 15003, 15100}
try:
    _parse_admission_ports("15010-15001")
    raise AssertionError("faixa invertida deveria falhar")
except RuntimeError:
    pass

peer = traffic_store.record_bridge_peer(
    15001, "10.0.0.10", True, "admission_connected", now=900
)
touched = traffic_store.touch_bridge_peer(
    15001, "10.0.0.10", "admission_waiting", now=950
)
assert touched["acceptedCount"] == peer["acceptedCount"] == 1
assert touched["lastSeenAt"] == 950
assert touched["lastReason"] == "admission_waiting"


def session(connected: bool):
    return {
        "remotePort": 15001,
        "localPort": 25001,
        "connected": connected,
        "bytesRx": 10,
        "bytesTx": 20,
    }


# O worker deve transformar mudanças observadas em uma linha do tempo persistente.
first = traffic_store.record_bridge_traffic([session(True)], 1_000)
assert first["outages"] == []

down = traffic_store.record_bridge_traffic([session(False)], 1_100)
assert len(down["outages"]) == 1
assert down["outages"][0]["started_at"] == 1_100
assert down["outages"][0]["ended_at"] is None

up = traffic_store.record_bridge_traffic([session(True)], 1_160)
assert up["outages"][0]["ended_at"] == 1_160

# Consultar um resumo não deve atualizar a linha do tempo nem contabilizar tráfego.
with db.connect() as conn:
    before = conn.execute(
        "SELECT connected,changed_at,last_seen_at FROM bridge_availability_state WHERE remote_port=15001"
    ).fetchone()
    before_state = tuple(before)
    before_traffic = conn.execute(
        "SELECT SUM(bytes_rx + bytes_tx) FROM bridge_traffic_daily"
    ).fetchone()[0]

snapshot = traffic_store.traffic_summary(1_160)
assert snapshot["outages"][0]["ended_at"] == 1_160
assert snapshot["availability"][0]["connected"] == 1
with db.connect() as conn:
    after_state = tuple(
        conn.execute(
            "SELECT connected,changed_at,last_seen_at FROM bridge_availability_state WHERE remote_port=15001"
        ).fetchone()
    )
    after_traffic = conn.execute(
        "SELECT SUM(bytes_rx + bytes_tx) FROM bridge_traffic_daily"
    ).fetchone()[0]
assert before_state == after_state
assert before_traffic == after_traffic


# A origem provável deve diferenciar infraestrutura, campo e controladora.
listeners = {15001: {"remoteListening": True, "localListening": True}}
assert _connection_diagnosis(session(False), listeners, True)["origin"] == "field"
assert _connection_diagnosis(session(True), {}, True)["origin"] == "system"

controller_timeout = {
    **session(True),
    "unitHealth": {"3": {"consecutiveTimeouts": 2}},
}
diagnosis = _connection_diagnosis(controller_timeout, listeners, True)
assert diagnosis["origin"] == "controller"
assert diagnosis["units"] == ["3"]

unprovisioned = {
    **session(True),
    "generators": [{"tag": "GEN086", "rapidDeviceNum": None}],
}
diagnosis = _connection_diagnosis(unprovisioned, listeners, True)
assert diagnosis["origin"] == "configuration"
assert diagnosis["code"] == "no_rapid_device"

print("RC Geradores evidência de conectividade: OK")

# FAB-0109 M3: bridge fora (status ausente/ilegível/velho) abre indisponibilidade bridge_down.
import subprocess as _fab0109_subprocess  # noqa: E402
import sys as _fab0109_sys  # noqa: E402

_fab0109 = _fab0109_subprocess.run(
    [_fab0109_sys.executable, str(Path(__file__).resolve().parent / "traffic_bridge_down.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_fab0109_subprocess.PIPE,
    stderr=_fab0109_subprocess.STDOUT, text=True, timeout=120, check=False,
)
assert _fab0109.returncode == 0, _fab0109.stdout
print("Indisponibilidade com a bridge fora (FAB-0109 M3): OK")
