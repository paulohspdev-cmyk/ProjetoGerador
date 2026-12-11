"""FAB-0109 M6: o lote DSE GenComm abre UMA janela de mutação (para e restaura o Rapid).

Defeito (FAB-0105 M6): provision_dse_gencomm chamava provision(restart=False), mas
ensure_stopped_for_mutation recusa escrita com scadaserver6/scadacomm6 ativos. Com os serviços
rodando (o normal), TODO DSE dava erro e, mesmo assim, o finally reiniciava o scadacomm6
(buraco de coleta sem nada aplicado). _restart_rapid usava "start" no Server já ativo, o que
não recarrega o BaseDAT.

Esperado (systemctl simulado; provision real substituído por um que exige a janela):
  1) serviços ativos: param uma vez, os 2 DSE são provisionados, voltam uma vez (Server com
     start depois de parado = BaseDAT recarregado; Comm restart);
  2) serviço que já estava parado continua parado;
  3) --dry-run e lote sem candidato: nenhum stop/start;
  4) falha ao parar: nada provisionado, estado anterior restaurado, erro no relatório (rc 1).
"""

import io
import json
import os
import subprocess
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
tmp = tempfile.TemporaryDirectory(prefix="rc-m6-", ignore_cleanup_errors=True)
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "m6.db")
os.environ["RC_PROJECT_ROOT"] = str(ROOT)
# O script exige root (os.geteuid() == 0). O teste injeta o euid (runner do CI não é root e o
# Windows não tem geteuid); a exigência de produção não muda e o caso uid 1000 é conferido.
FAKE_EUID = {"value": 0}
os.geteuid = lambda: FAKE_EUID["value"]
sys.path.insert(0, str(ROOT / "rapid/provisioning"))

import service_guard  # noqa: E402
import provision_dse_gencomm as batch  # noqa: E402
from app import db  # noqa: E402

db.init_db()
for tag, port in (("DSE-1", 15101), ("DSE-2", 15102)):
    db.create_generator({"tag": tag, "site": "Ensaio", "controller_type": "DSE",
                         "controller_model": "DSE GenComm Genset", "transport": "reverse_tcp",
                         "listen_port": port, "modbus_unit": 10}, actor="test")

state = {}
log = []
fail_stop = {"service": None}


def fake_run(action, service, *, check=True):
    log.append((action, service))
    if action == "is-active":
        active = state.get(service, False)
        return subprocess.CompletedProcess([], 0 if active else 3, "active\n" if active else "inactive\n", "")
    if action == "stop":
        if fail_stop["service"] == service:
            if check:
                raise subprocess.CalledProcessError(1, ["systemctl", action, service], "", "falha simulada")
            return subprocess.CompletedProcess([], 1, "", "")
        state[service] = False
    elif action in {"start", "restart"}:
        state[service] = True
    return subprocess.CompletedProcess([], 0, "", "")


real_subprocess_run = subprocess.run


def fake_subprocess_run(cmd, *args, **kwargs):
    if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "systemctl":
        return fake_run(cmd[1], cmd[2], check=kwargs.get("check", False))
    return real_subprocess_run(cmd, *args, **kwargs)


subprocess.run = fake_subprocess_run  # todo systemctl (service_guard e o próprio lote) simulado
service_guard.time.sleep = lambda _s: None
provisioned = []


def fake_provision(generator_id, restart=True):
    assert restart is False
    service_guard.ensure_stopped_for_mutation()  # como o provision real com restart=False
    provisioned.append(generator_id)
    return {"reconciled": False, "changes": ["device"]}


batch.provision = fake_provision


def run(*argv):
    sys.argv = ["provision_dse_gencomm.py", *argv]
    out = io.StringIO()
    with redirect_stdout(out):
        code = batch.main()
    return code, json.loads(out.getvalue())


def actions():
    return [entry for entry in log if entry[0] != "is-active"]


S, C = service_guard.SERVER_SERVICE, service_guard.COMM_SERVICE

# 1) Serviços ativos.
state.update({S: True, C: True})
code, report = run()
assert code == 0 and len(report["provisioned"]) == 2 and not report["errors"], report
assert actions() == [("stop", C), ("stop", S), ("start", S), ("restart", C)], actions()
assert state == {S: True, C: True}
print("Serviços ativos: 1 parada, 2 DSE provisionados, 1 retorno (Server start, Comm restart): OK")

# 2) Comm já parado continua parado.
log.clear(); provisioned.clear()
state.update({S: True, C: False})
code, report = run()
assert code == 0 and len(provisioned) == 2, report
assert actions() == [("stop", S), ("start", S)] and state[C] is False, actions()
print("Serviço já parado continua parado: OK")

# 3) Dry-run e lote sem candidato: nada parado.
log.clear(); provisioned.clear()
state.update({S: True, C: True})
code, report = run("--dry-run")
assert code == 0 and len(report["candidates"]) == 2 and actions() == [] and provisioned == [], report
code, report = run("--generator-id", "gen-inexistente")
assert actions() == [] and provisioned == [], actions()
print("Dry-run e lote sem candidato: nenhum stop/start: OK")

# 4) Falha ao parar o Server: nada provisionado, estado restaurado.
log.clear(); provisioned.clear()
state.update({S: True, C: True})
fail_stop["service"] = S
code, report = run()
assert code == 1 and provisioned == [] and report["errors"], report
assert "janela de mutação" in report["errors"][0]["error"], report["errors"]
assert state == {S: True, C: True}, state
print("Falha ao parar: nada provisionado, serviços restaurados, erro no relatório: OK")

# 5) Sem root (uid 1000): recusa antes de tocar em serviço ou provisionar; dry-run continua.
log.clear(); provisioned.clear()
fail_stop["service"] = None
state.update({S: True, C: True})
FAKE_EUID["value"] = 1000
try:
    run()
    raise AssertionError("lote aceito com uid 1000")
except PermissionError as exc:
    assert "exige root" in str(exc), exc
assert actions() == [] and provisioned == [] and state == {S: True, C: True}, (actions(), provisioned)
code, report = run("--dry-run")
assert code == 0 and len(report["candidates"]) == 2 and actions() == [], report
FAKE_EUID["value"] = 0
print("uid 1000: recusado (exige root) sem parar serviço nem provisionar; dry-run segue: OK")
print("RC Geradores lote DSE com janela de mutação única (FAB-0109 M6): OK")
