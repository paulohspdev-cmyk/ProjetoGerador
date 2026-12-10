"""RCG-06 FAB-0071: refresh_observed_alarms com geradores preservados e commit_guard.

- preserve_generator_ids: gerador sem observação comprovada (ex.: telemetria pendente) não
  tem alarme novo nem alarme ativo limpo; os outros geradores são aplicados no mesmo ciclo.
- commit_guard: checado dentro da transação, antes do commit; recusa = rollback completo
  (worker de alarmes substituído não grava observação obsoleta, mesmo já admitido).
"""

import os
import tempfile
import threading
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-alarms-fence-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "alarms-fence.db")
os.environ["RC_ENABLE_IG200_CONTROL"] = "0"

from app import db, industrial_store, platform_store  # noqa: E402

db.init_db()
platform_store.init_platform_db()
industrial_store.init_industrial_db()


def make(tag, port, device):
    return db.create_generator(
        {"tag": tag, "name": tag, "customer": "", "site": "S", "controller_type": "COMAP",
         "controller_model": "InteliGen 200", "transport": "reverse_tcp", "host": "",
         "listen_port": port, "modbus_unit": 1, "rapid_device_num": device, "enabled": True},
        actor="test",
    )


g1, g2 = make("GEN001", 15001, 201), make("GEN002", 15002, 202)


def row(gen, status, stale=False):
    return {**gen, "status": status, "telemetryStale": stale, "lastError": "teste",
            "availableMetrics": [], "alarms": 0, "runHours": 0}


def active():
    return {(a["generator_id"], a["code"]) for a in industrial_store.list_alarms(True)}


# Estado inicial: os dois em COMM_LOSS.
industrial_store.refresh_observed_alarms([row(g1, "offline"), row(g2, "offline")])
assert active() == {(g1["id"], "COMM_LOSS"), (g2["id"], "COMM_LOSS")}

# 1) g2 pendente (preservado) e g1 recupera: g1 é limpo, g2 mantém o COMM_LOSS.
industrial_store.refresh_observed_alarms(
    [row(g1, "online"), row(g2, "alerta")], preserve_generator_ids=[g2["id"]]
)
assert active() == {(g2["id"], "COMM_LOSS")}, active()
# Preservado sem alarme ativo também não ganha alarme novo pelo estado não comprovado.
industrial_store.refresh_observed_alarms([row(g1, "offline"), row(g2, "online")])
assert active() == {(g1["id"], "COMM_LOSS")}
industrial_store.refresh_observed_alarms(
    [row(g1, "offline"), row(g2, "alerta")], preserve_generator_ids={g2["id"]}
)
assert active() == {(g1["id"], "COMM_LOSS")}, active()
print("refresh_observed_alarms: gerador preservado mantém estado; os demais são aplicados: OK")

# 2) commit_guard recusando: rollback completo (nada muda, nem eventos).
events_before = len(industrial_store.list_process_events(200))
try:
    industrial_store.refresh_observed_alarms(
        [row(g1, "online"), row(g2, "offline")], commit_guard=lambda: False
    )
    raise AssertionError("commit_guard False deveria levantar AlarmCommitRejected")
except industrial_store.AlarmCommitRejected:
    pass
assert active() == {(g1["id"], "COMM_LOSS")}, active()
assert len(industrial_store.list_process_events(200)) == events_before
print("refresh_observed_alarms: commit_guard False reverte tudo (alarmes e eventos): OK")

# 3) Gravação já admitida: o token muda DURANTE a transação -> o guard (chamado no fim) recusa.
token = {"value": 1}
seen_inside = threading.Event()
original_insert = industrial_store._insert_event


def insert_and_invalidate(*args, **kwargs):
    original_insert(*args, **kwargs)
    if not seen_inside.is_set():
        seen_inside.set()
        token["value"] = 2  # shutdown/substituição invalidou o worker no meio da escrita


industrial_store._insert_event = insert_and_invalidate
try:
    industrial_store.refresh_observed_alarms(
        [row(g1, "online"), row(g2, "offline")], commit_guard=lambda: token["value"] == 1
    )
    raise AssertionError("token mudou na transação: deveria recusar")
except industrial_store.AlarmCommitRejected:
    pass
finally:
    industrial_store._insert_event = original_insert
assert seen_inside.is_set() and active() == {(g1["id"], "COMM_LOSS")}, active()
# Guard aceitando grava normalmente.
industrial_store.refresh_observed_alarms([row(g1, "online"), row(g2, "online")], commit_guard=lambda: True)
assert active() == set()
print("refresh_observed_alarms: token invalidado no meio da gravação admitida = rollback: OK")
print("RC Geradores alarmes com preservação por gerador e commit_guard (FAB-0071): OK")
