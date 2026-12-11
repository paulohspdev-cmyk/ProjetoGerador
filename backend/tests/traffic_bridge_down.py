"""FAB-0109 M3: bridge fora (status ausente, ilegível ou velho) abre indisponibilidade.

Defeito (FAB-0105 M3): traffic_store.sample_status_file engolia qualquer exceção e não olhava a
idade de updatedAt. Com a bridge parada (ela apaga o status ao parar), nenhum registro de
indisponibilidade era aberto e o relatório mostrava as portas como disponíveis.

Esperado:
  1) status ausente: toda porta conhecida e conectada passa a desconectada, com indisponibilidade
     aberta "bridge_down"; repetir a amostra não duplica; a causa é logada uma vez;
  2) bridge volta (status novo, conectado): as indisponibilidades fecham;
  3) status com updatedAt mais velho que o limite (3 ciclos do worker = 90 s): bridge_down;
  4) status ilegível (JSON quebrado): bridge_down e o erro aparece no log.
"""

import contextlib
import io
import json
import os
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-m3-", ignore_cleanup_errors=True)
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "m3.db")
os.environ.pop("RC_TRAFFIC_STATUS_STALE_SECONDS", None)

from app import db, traffic_store  # noqa: E402

db.init_db()
status = Path(tmp.name) / "bridge-status.json"
T0 = 1_800_000_000


def write_status(updated_at: int, connected: bool = True) -> None:
    status.write_text(json.dumps({"updatedAt": updated_at, "ports": [
        {"remotePort": 15001, "connected": connected, "bytesRx": 10, "bytesTx": 5},
        {"remotePort": 15003, "connected": connected, "bytesRx": 20, "bytesTx": 7},
    ]}), encoding="utf-8")


def sample(now: int) -> tuple[dict, str]:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        summary = traffic_store.sample_status_file(status, now=now)
    return summary, out.getvalue()


def open_outages(summary: dict) -> list[tuple[int, str]]:
    return sorted((o["remote_port"], o["observed_reason"]) for o in summary["outages"] if o["ended_at"] is None)


write_status(T0)
summary, _ = sample(T0)
assert open_outages(summary) == [], summary["outages"]
assert all(row["connected"] == 1 for row in summary["availability"])

# 1) Bridge parada: o arquivo some.
status.unlink()
summary, logged = sample(T0 + 30)
assert open_outages(summary) == [(15001, "bridge_down"), (15003, "bridge_down")], summary["outages"]
assert all(row["connected"] == 0 for row in summary["availability"]), summary["availability"]
assert "bridge_down" in logged and "ausente" in logged, logged
summary, logged = sample(T0 + 60)
assert len([o for o in summary["outages"] if o["ended_at"] is None]) == 2, summary["outages"]
assert logged == "", logged  # mesma causa: não repete o log a cada 30 s
print("Status ausente: indisponibilidade bridge_down aberta por porta, sem duplicar nem repetir log: OK")

# 2) Bridge volta.
write_status(T0 + 90)
summary, _ = sample(T0 + 90)
assert open_outages(summary) == [], summary["outages"]
closed = [o for o in summary["outages"] if o["observed_reason"] == "bridge_down"]
assert len(closed) == 2 and all(o["ended_at"] == T0 + 90 for o in closed), closed
print("Bridge de volta: indisponibilidades bridge_down fechadas: OK")

# 3) Status velho (bridge travada sem reescrever o arquivo).
write_status(T0 + 100)
summary, _ = sample(T0 + 100 + 89)
assert open_outages(summary) == [], summary["outages"]
summary, logged = sample(T0 + 100 + 91)
assert open_outages(summary) == [(15001, "bridge_down"), (15003, "bridge_down")], summary["outages"]
assert "velho" in logged, logged
print("updatedAt mais velho que 90 s: bridge_down: OK")

# 4) JSON quebrado.
write_status(T0 + 300)
sample(T0 + 300)
status.write_text("{quebrado", encoding="utf-8")
summary, logged = sample(T0 + 330)
assert open_outages(summary) == [(15001, "bridge_down"), (15003, "bridge_down")], summary["outages"]
assert "ilegível" in logged and "JSONDecodeError" in logged, logged
print("Status ilegível: bridge_down e erro no log: OK")

# 5) Bridge volta, mas uma porta segue sem modem: bridge_down fecha e abre tcp_disconnected.
status.write_text(json.dumps({"updatedAt": T0 + 360, "ports": [
    {"remotePort": 15001, "connected": True, "bytesRx": 1, "bytesTx": 1},
    {"remotePort": 15003, "connected": False, "bytesRx": 0, "bytesTx": 0},
]}), encoding="utf-8")
summary, _ = sample(T0 + 360)
assert open_outages(summary) == [(15003, "tcp_disconnected")], summary["outages"]
summary, _ = sample(T0 + 390)
assert open_outages(summary) == [(15003, "tcp_disconnected")], summary["outages"]
print("Bridge de volta com modem ainda fora: causa passa a tcp_disconnected, sem duplicar: OK")
print("RC Geradores indisponibilidade com a bridge fora (FAB-0109 M3): OK")
