"""FAB-0109 M11: restore_backup.py religa os serviços já parados se uma parada falhar.

Defeito (FAB-0105 M11): ``systemctl stop`` com check=True rodava FORA do try/finally. Se o 3º
stop falhasse, os dois primeiros serviços (worker, API) ficavam parados.

O script roda em processo próprio com systemctl falso: todos ativos; o stop de
rc-geradores-frontend falha. Esperado: restore não executado e start do frontend, API e worker
(nessa ordem). Também: falha no restore_archive religa todos os 7, em ordem inversa.
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CHILD = r"""
import json, os, subprocess, sys, runpy
os.geteuid = lambda: 0
calls = []
fail_stop, fail_restore = sys.argv[1], sys.argv[2] == "1"
def fake_run(cmd, *a, check=False, **k):
    calls.append(cmd[1:])
    if cmd[1] == "stop" and cmd[2] == fail_stop:
        if check:
            raise subprocess.CalledProcessError(1, cmd)
        return subprocess.CompletedProcess(cmd, 1)
    return subprocess.CompletedProcess(cmd, 0)
subprocess.run = fake_run
import app.backup_manager as bm
restored = []
def fake_restore(archive, restore_rapid=True):
    restored.append(str(archive))
    if fail_restore:
        raise RuntimeError("restore falhou")
    return {"ok": True}
bm.restore_archive = fake_restore
bm.safe_archive_path = lambda p: p
sys.argv = ["restore_backup.py", "x.tar.gz", "--confirm", "RESTORE"]
rc = 0
try:
    runpy.run_path(sys.argv_path, run_name="__main__")
except BaseException as exc:
    rc = type(exc).__name__
print("RESULT=" + json.dumps({"calls": [c for c in calls if c[0] != "is-active"], "restored": restored, "rc": rc}))
"""
SERVICES = ["rc-geradores-worker.service", "rc-geradores-api.service", "rc-geradores-frontend.service",
            "rc-geradores-bridge.service", "rc-geradores-provision.service", "scadacomm6.service",
            "scadaserver6.service"]


def run(fail_stop, fail_restore):
    with tempfile.TemporaryDirectory(prefix="rc-m11-", ignore_cleanup_errors=True) as tmp:
        env = dict(os.environ, RC_PROJECT_ROOT=str(REPO), RC_DATA_DIR=tmp, RC_DB_FILE=str(Path(tmp) / "x.db"),
                   RC_ENV_FILE=str(Path(tmp) / "ausente.env"), PYTHONPATH=str(REPO / "backend"))
        code = CHILD.replace("sys.argv_path", repr(str(REPO / "ops/restore_backup.py")))
        proc = subprocess.run([sys.executable, "-c", code, fail_stop, "1" if fail_restore else "0"], cwd=tmp,
                              env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120)
        lines = [x for x in proc.stdout.splitlines() if x.startswith("RESULT=")]
        assert lines, proc.stdout[-2000:]
        return json.loads(lines[-1][len("RESULT="):])


r = run("rc-geradores-frontend.service", False)
assert r["restored"] == [] and r["rc"] == "CalledProcessError", r
assert r["calls"] == [["stop", s] for s in SERVICES[:3]] + [["start", s] for s in reversed(SERVICES[:3])], r["calls"]
print("Stop do 3º serviço falha: restore não roda; frontend, API e worker religados: OK")

r = run("nenhum", True)
assert r["restored"] and r["rc"] == "RuntimeError", r
assert r["calls"] == [["stop", s] for s in SERVICES] + [["start", s] for s in reversed(SERVICES)], r["calls"]
print("Restore falha: os 7 serviços religados em ordem inversa: OK")

r = run("nenhum", False)
assert r["rc"] == 0 and r["calls"][-1] == ["start", SERVICES[0]], r
print("RC Geradores restore religa o que parou (FAB-0109 M11): OK")
