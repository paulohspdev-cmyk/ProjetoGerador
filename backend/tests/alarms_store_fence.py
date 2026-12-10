"""RCG-06 FAB-0071: refresh_observed_alarms com geradores preservados e barreira de geração.

- preserve_generator_ids: gerador sem observação comprovada (ex.: telemetria pendente) não
  tem alarme novo nem alarme ativo limpo; os outros geradores são aplicados no mesmo ciclo.
- writer_generation + claim_alarm_writer: barreira de geração na própria transação SQLite
  (UPDATE condicional); invalidação e commit são serializados pelo lock de escrita.
"""

import os
import tempfile
import threading
import time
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

# 2) Barreira de geração no SQLite: escritor invalidado é recusado com rollback completo.
gen1 = industrial_store.claim_alarm_writer()
industrial_store.refresh_observed_alarms([row(g1, "offline"), row(g2, "online")], writer_generation=gen1)
gen2 = industrial_store.claim_alarm_writer()
assert gen2 == gen1 + 1
events_before = len(industrial_store.list_process_events(200))
try:
    industrial_store.refresh_observed_alarms(
        [row(g1, "online"), row(g2, "offline")], writer_generation=gen1
    )
    raise AssertionError("geração antiga deveria ser recusada")
except industrial_store.AlarmCommitRejected:
    pass
assert active() == {(g1["id"], "COMM_LOSS")}, active()
assert len(industrial_store.list_process_events(200)) == events_before
industrial_store.refresh_observed_alarms([row(g1, "offline"), row(g2, "online")], writer_generation=gen2)
print("Barreira SQLite: geração antiga recusada com rollback (alarmes e eventos); vigente grava: OK")

# 3) Atomicidade com threads reais: invalidação DURANTE uma gravação admitida espera o COMMIT
#    (lock de escrita do SQLite); não existe janela entre a checagem e o commit.
inside = threading.Event()
let_go = threading.Event()
order = []
original_insert = industrial_store._insert_event


def paused_insert(*args, **kwargs):
    original_insert(*args, **kwargs)
    if not inside.is_set():
        inside.set()
        let_go.wait(10)  # escritor parado DENTRO da transação, já admitido


industrial_store._insert_event = paused_insert


def old_writer():
    industrial_store.refresh_observed_alarms([row(g1, "online"), row(g2, "online")], writer_generation=gen2)
    order.append(("commit", time.monotonic()))


def invalidator():
    generation = industrial_store.claim_alarm_writer()
    order.append(("claimed", time.monotonic(), generation))


writer_thread = threading.Thread(target=old_writer)
writer_thread.start()
assert inside.wait(5), "escritor não entrou na transação"
claim_thread = threading.Thread(target=invalidator)
claim_thread.start()
time.sleep(0.5)
assert order == [], f"invalidação passou por cima da transação aberta: {order}"
let_go.set()
writer_thread.join(10)
claim_thread.join(20)
industrial_store._insert_event = original_insert
assert [o[0] for o in order] == ["commit", "claimed"] and order[0][1] <= order[1][1], order
gen3 = order[1][2]
assert gen3 == gen2 + 1 and active() == set(), (gen3, active())  # o commit vigente valeu
try:
    industrial_store.refresh_observed_alarms([row(g1, "offline")], writer_generation=gen2)
    raise AssertionError("após a invalidação, a geração antiga não pode gravar")
except industrial_store.AlarmCommitRejected:
    pass
assert active() == set()
print("Barreira SQLite: invalidação durante gravação admitida espera o COMMIT; depois dela a "
      "geração antiga é recusada (sem janela): OK")

# 4) Chamada sem os argumentos novos: comportamento anterior (sem barreira).
industrial_store.refresh_observed_alarms([row(g1, "offline"), row(g2, "online")])
assert active() == {(g1["id"], "COMM_LOSS")}
print("RC Geradores alarmes com preservação por gerador e barreira de geração (FAB-0071): OK")
