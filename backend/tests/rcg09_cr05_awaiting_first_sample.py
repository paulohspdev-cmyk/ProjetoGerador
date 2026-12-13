"""RCG-09 CR-05: gerador com vínculo aguardando a 1ª amostra não aparece como offline.

Antes: sem amostra em channel_data e sem erro, _frontend_generator recebia "unknown" (ou
"connected") e devolvia status "offline" (ou "alerta"), mesmo com telemetryPending=True e
lastError "Aguardando primeira amostra". Recém-provisionado ou transporte direto/serial (cuja
saúde de transporte é sempre "unknown") virava "Sem comunicação" antes de qualquer verdito.
Agora: status e communication "aguardando", communicating False e nenhum comando. Transporte
desconectado e erro de leitura continuam offline/falha; amostra válida continua online.
"""
import os
import tempfile
import time
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-rcg09-cr05-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "cr05.db")
os.environ["RC_IBCOM_WEB_STATUS_FILE"] = str(Path(tmp.name) / "ibcom-web-status.json")

from app import db, rapid  # noqa: E402

db.init_db()
db.save_telemetry_snapshot = lambda *a, **k: None
db.save_telemetry_snapshots = lambda items: 0


def generator(gid: str, transport: str, port: int) -> dict:
    return {
        "id": gid, "tag": gid.upper(), "name": gid, "customer": "", "site": "S",
        "controller_type": "COMAP", "controller_model": "InteliGen 200", "transport": transport,
        "host": "" if transport == "reverse_tcp" else "10.8.0.5", "listen_port": port,
        "modbus_unit": 1, "rapid_device_num": 210 + port % 10, "enabled": True,
    }


def binding_for(gen: dict, base_cnl: int) -> dict:
    keys = ("tag", "controller_type", "controller_model", "transport", "listen_port",
            "modbus_unit", "rapid_device_num")
    return {**{k: gen[k] for k in keys}, "generator_id": gen["id"],
            "channels": {"rpm": {"cnl": base_cnl, "scale": 1},
                         "frequency": {"cnl": base_cnl + 1, "scale": 1}}}


rev = generator("g-rev", "reverse_tcp", 15501)
direct = generator("g-dir", "modbus_tcp_direct", 502)
bindings = [binding_for(rev, 5001), binding_for(direct, 6001)]
rapid.load_bindings = lambda: bindings
now = int(time.time())
bridge = {"updatedAt": now, "ports": [{"remotePort": 15501, "connected": True, "lastRxAt": now,
                                         "lastTxAt": now, "timeouts": 0, "errors": 0}]}
rapid._load_bridge_status = lambda: bridge


def rows(channel_data: dict, error: str = "") -> dict:
    rapid.read_channels = lambda _nums: (channel_data, error)
    return {row["id"]: row for row in rapid.overlay_generators([rev, direct])}


# 1) sem amostra e sem erro: aguardando, nunca offline; comando bloqueado
out = rows({})
for gid in ("g-rev", "g-dir"):
    row = out[gid]
    assert row["telemetryPending"] is True, row
    assert row["status"] == "aguardando", (gid, row["status"])
    assert row["communication"] == "aguardando", (gid, row["communication"])
    assert row["communicating"] is False
    assert not any(v for k, v in row["capabilities"].items() if k != "telemetry"), row["capabilities"]
print("1) vínculo sem 1ª amostra (reverse e IP direto): status aguardando, sem comando: OK")

# 2) dashboard conta aguardando à parte (não soma em offline nem alerta)
summary = rapid.dashboard(list(out.values()))
assert summary["awaiting"] == 2 and summary["offline"] == 0 and summary["alerts"] == 0, summary
print("2) dashboard: awaiting=2, offline=0, alertas=0: OK")

# 3) porta reverse desconectada continua offline (perda comprovada)
bridge["ports"][0]["connected"] = False
out = rows({})
assert out["g-rev"]["status"] == "offline", out["g-rev"]["status"]
bridge["ports"][0]["connected"] = True
print("3) porta reverse desconectada continua offline: OK")

# 4) amostra válida continua online
sample = time.time() - 2
data = {c: {"val": 1500 if c % 2 else 60.0, "stat": 1, "defined": True, "at": sample}
        for c in (5001, 5002, 6001, 6002)}
out = rows(data)
assert out["g-rev"]["status"] == "online" and out["g-dir"]["status"] == "online", (
    out["g-rev"]["status"], out["g-dir"]["status"])
assert not out["g-rev"].get("telemetryPending")
print("4) com amostra válida: online: OK")
print("RCG-09 CR-05 aguardando 1ª amostra não é offline: OK")
