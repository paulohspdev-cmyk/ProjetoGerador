"""FAB-0109 M7: retirada interrompida por SIGTERM restaura arquivos e o Rapid.

Defeito (FAB-0105 M7): deprovision_generator para scadaserver6/scadacomm6 do parque inteiro e os
religa no finally. O provision_service manda SIGTERM ao grupo quando passa do prazo (90 s) e
SIGKILL 5 s depois; o SIGTERM padrão mata o processo sem executar except/finally: arquivos do
BaseDAT meio alterados e o Rapid parado até intervenção.

Um processo filho roda ``deprovision_generator.main()`` (como o provision_service) num Rapid de
teste, com systemctl simulado (registro em arquivo), e recebe SIGTERM real no meio da mutação.
Esperado: rc != 0 com erro "sinal"; arquivos do Rapid iguais aos de antes; os 2 serviços que
estavam ativos foram religados com ``systemctl --no-block`` (fila do systemd: não dependem do
processo sobreviver ao SIGKILL); um 2º SIGTERM durante a limpeza não a interrompe.
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
CHILD = r'''
import json, os, signal, struct, subprocess, sys
from pathlib import Path
root = Path(sys.argv[1]); log = root / "systemctl.log"
os.environ.update({"RC_DATA_DIR": str(root / "data"), "RC_DB_FILE": str(root / "data" / "d.db"),
                   "RC_PROJECT_ROOT": sys.argv[2],
                   "RC_RAPID_BINDINGS": str(root / "data" / "b.json"),
                   "RC_RAPID_RETIRED_BINDINGS": str(root / "data" / "r.json")})
sys.path.insert(0, str(Path(sys.argv[2]) / "rapid" / "provisioning"))
os.geteuid = lambda: 0
for _name in ('fchown', 'chown', 'fchmod'):
    if not hasattr(os, _name):
        setattr(os, _name, lambda *a, **k: None)  # Windows
if os.name == "nt":  # fsync de diretório não existe no Windows
    _real_fsync = os.fsync
    def _fsync(fd):
        try:
            _real_fsync(fd)
        except OSError:
            pass
    os.fsync = _fsync
state = {"scadaserver6.service": True, "scadacomm6.service": True}
real_run = subprocess.run
def fake_run(cmd, *a, **k):
    if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "systemctl":
        args = [x for x in cmd[1:]]
        no_block = "--no-block" in args
        args = [x for x in args if x != "--no-block"]
        action, service = args[0], args[1]
        if action == "is-active":
            on = state.get(service, False)
            return subprocess.CompletedProcess(cmd, 0 if on else 3, "active\n" if on else "inactive\n", "")
        with log.open("a", encoding="utf-8") as fh:
            fh.write(f"{action} {service} {'no-block' if no_block else 'block'}\n")
        state[service] = action != "stop"
        return subprocess.CompletedProcess(cmd, 0, "", "")
    return real_run(cmd, *a, **k)
subprocess.run = fake_run
import time as _t
import service_guard; service_guard.time.sleep = lambda s: None
import deprovision_generator as dg, rapid_dat
import provision_generator as pg
pg.STATE = root / "state"  # backup do BaseDAT: nunca /var/lib real (runner do CI não é root)
from app import db
INT, BOOL, STR = rapid_dat.TYPE_INTEGER, rapid_dat.TYPE_BOOLEAN, rapid_dat.TYPE_STRING
def field_def(name, t, nul):
    b = bytearray(60); b[0] = len(name); b[1:1+len(name)] = name.encode(); b[51] = t; b[52] = 1 if nul else 0
    b[58:60] = struct.pack("<H", rapid_dat.crc16(bytes(b[:58]))); return bytes(b)
def table(path, fields, rows):
    data = struct.pack("<HHHH", 1, 4, 0, len(fields)) + bytes(12) + b"".join(field_def(*f) for f in fields)
    defs = [rapid_dat.FieldDef(n, t, a) for n, t, a in fields]
    path.write_bytes(data + b"".join(rapid_dat._encode_row(defs, r) for r in rows))
scada = root / "scada"; dat = scada / "BaseDAT"; dat.mkdir(parents=True)
(scada / "ScadaComm" / "Config").mkdir(parents=True)
cfg = scada / "ScadaComm" / "Config" / "ScadaCommConfig.xml"
table(dat / "commline.dat", [("CommLineNum", INT, False), ("Name", STR, False)], [{"CommLineNum": 108, "Name": "RC G-1"}])
table(dat / "device.dat", [("DeviceNum", INT, False), ("Name", STR, False), ("CommLineNum", INT, True)],
      [{"DeviceNum": 210, "Name": "G-1", "CommLineNum": 108}])
table(dat / "cnl.dat", [("CnlNum", INT, False), ("Active", BOOL, False), ("Name", STR, False), ("DeviceNum", INT, True)],
      [{"CnlNum": 7001, "Active": True, "Name": "G-1 rpm", "DeviceNum": 210}])
cfg.write_text("<?xml version='1.0' encoding='utf-8'?>\n<ScadaCommConfig><Lines><Line number=\"108\"><DevicePolling>"
               "<Device number=\"210\" numAddress=\"1\" /></DevicePolling></Line></Lines></ScadaCommConfig>", encoding="utf-8")
dg.SCADA, dg.DAT, dg.CFG = scada, dat, cfg
dg.RUNTIME_BINDINGS = Path(os.environ["RC_RAPID_BINDINGS"]); dg.RETIRED_BINDINGS = Path(os.environ["RC_RAPID_RETIRED_BINDINGS"])
db.init_db()
g = db.create_generator({"tag": "G-1", "site": "C", "controller_type": "COMAP", "controller_model": "InteliGen 200",
                         "transport": "reverse_tcp", "listen_port": 15012, "modbus_unit": 1,
                         "rapid_device_num": 210, "enabled": True})
dg.RUNTIME_BINDINGS.write_text(json.dumps([{"generator_id": g["id"], "tag": "G-1", "rapid_line_num": 108,
    "rapid_device_num": 210, "channels": {"rpm": {"cnl": 7001, "scale": 1}}}]), encoding="utf-8")
paths = [dat / "commline.dat", dat / "device.dat", dat / "cnl.dat", cfg, dg.RUNTIME_BINDINGS]
(root / "before.json").write_text(json.dumps({p.name: p.read_bytes().hex() for p in paths}), encoding="utf-8")
real_save = dg._save_bindings
def save_then_term(items):
    real_save(items)  # mutação já começou: device.dat/cnl.dat/XML alterados, bindings gravados
    signal.raise_signal(signal.SIGTERM)
    signal.raise_signal(signal.SIGTERM)  # 2º sinal durante a limpeza
if os.environ.get("RC_TEST_FAIL_ROLLBACK"):
    # Q01 rev 89: a restauração dos arquivos falha (disco cheio) durante o rollback do SIGTERM.
    def _restore_fails(*a, **k):
        raise OSError("disco cheio (simulado)")
    import rollback_journal
    rollback_journal._restore_one = _restore_fails
if os.environ.get("RC_TEST_CUT_AT_COMMIT"):
    # Q01 rev 88: SIGKILL depois do clear de rapid_device_num no banco e antes do commit do journal.
    import rollback_journal
    rollback_journal.commit = lambda *a, **k: os._exit(137)
else:
    dg._save_bindings = save_then_term
real_restore = dg.restore_after_mutation
def write_after(*a, **k):
    out = real_restore(*a, **k)
    (root / "after.json").write_text(json.dumps({p.name: p.read_bytes().hex() for p in paths}), encoding="utf-8")
    return out
dg.restore_after_mutation = write_after
sys.argv = ["deprovision_generator.py", g["id"]]
try:
    dg.main()
except Exception as exc:
    print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
    raise SystemExit(2)
'''

with tempfile.TemporaryDirectory(prefix="rc-m7-", ignore_cleanup_errors=True) as tmp:
    root = Path(tmp)
    proc = subprocess.run([sys.executable, "-c", CHILD, str(root), str(REPO)], cwd=REPO / "backend",
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120,
                          check=False, env={**os.environ, "PYTHONPATH": str(REPO / "backend")})
    log = (root / "systemctl.log").read_text(encoding="utf-8").splitlines() if (root / "systemctl.log").exists() else []
    assert proc.returncode == 2 and "sinal" in proc.stdout, (proc.returncode, proc.stdout, log)
    assert log[:2] == ["stop scadacomm6.service block", "stop scadaserver6.service block"], log
    assert sorted(log[2:]) == ["restart scadacomm6.service no-block", "start scadaserver6.service no-block"], log
    before = json.loads((root / "before.json").read_text(encoding="utf-8"))
    after = json.loads((root / "after.json").read_text(encoding="utf-8"))
    assert before == after, sorted(k for k in before if before[k] != after.get(k))
print("SIGTERM no meio da retirada: arquivos restaurados; Server/Comm religados (--no-block); "
      "2º sinal não interrompe a limpeza: OK")
print("RC Geradores retirada do Rapid resistente a SIGTERM (FAB-0109 M7): OK")

def _resume(root):
    script = r'''
import json, os, subprocess, sys
from pathlib import Path
root = Path(sys.argv[1]); log = root / "systemctl.log"
os.environ.update({"RC_DATA_DIR": str(root / "data"), "RC_DB_FILE": str(root / "data" / "d.db"),
                   "RC_PROJECT_ROOT": sys.argv[2], "RC_RAPID_BINDINGS": str(root / "data" / "b.json"),
                   "RC_RAPID_MUTATION_FILE": str(root / "run" / "m.json"), "RC_RAPID_SERVER_SETTLE_SECONDS": "0"})
os.environ.pop("RC_ENVIRONMENT", None)
sys.path.insert(0, str(Path(sys.argv[2]) / "rapid" / "provisioning"))
os.geteuid = lambda: 0
for _name in ("fchown", "chown", "fchmod"):
    if not hasattr(os, _name):
        setattr(os, _name, lambda *a, **k: None)
state = {}
def fake_run(cmd, *a, **k):
    args = [x for x in cmd[1:] if x != "--no-block"]
    if args[0] == "is-active":
        on = state.get(args[1], False)
        return subprocess.CompletedProcess(cmd, 0 if on else 3, "active" if on else "inactive", "")
    with log.open("a", encoding="utf-8") as fh:
        fh.write("RESUME " + " ".join(cmd[1:]) + "\\n")
    if args[0] in ("start", "restart", "try-restart"):
        state[args[1]] = True
    elif args[0] == "stop":
        state[args[1]] = False
    return subprocess.CompletedProcess(cmd, 0, "", "")
subprocess.run = fake_run
import service_guard; service_guard.time.sleep = lambda s: None
import provision_generator as pg
pg.STATE = root / "state"
print(json.dumps(pg.resume_interrupted_rollback()))
'''
    return subprocess.run([sys.executable, "-c", script, str(root), str(REPO)], cwd=REPO / "backend",
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120, check=False,
                          env={**os.environ, "PYTHONPATH": str(REPO / "backend")})


def _device_num(root):
    import sqlite3
    with sqlite3.connect(root / "data" / "d.db") as conn:
        return conn.execute("SELECT rapid_device_num FROM generators").fetchone()[0]


# FAB-0115 (Q01 rev 88): corte entre o clear do banco e o commit; a retomada devolve rapid_device_num.
with tempfile.TemporaryDirectory(prefix="rc-115-dbd-", ignore_cleanup_errors=True) as tmp:
    root = Path(tmp)
    env = {**os.environ, "PYTHONPATH": str(REPO / "backend"), "RC_TEST_CUT_AT_COMMIT": "1"}
    proc = subprocess.run([sys.executable, "-c", CHILD, str(root), str(REPO)], cwd=REPO / "backend",
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120, check=False, env=env)
    assert proc.returncode == 137, (proc.returncode, proc.stdout[-1500:])
    assert _device_num(root) is None and (root / "state" / "rollback-journal.json").exists()
    before = json.loads((root / "before.json").read_text(encoding="utf-8"))
    proc = _resume(root)
    assert proc.returncode == 0 and "db:rapid_device_num=210" in proc.stdout, proc.stdout[-1500:]
    assert _device_num(root) == 210, _device_num(root)
    dat, cfg = root / "scada" / "BaseDAT", root / "scada" / "ScadaComm" / "Config" / "ScadaCommConfig.xml"
    now = {p.name: p.read_bytes().hex() for p in [dat / "commline.dat", dat / "device.dat", dat / "cnl.dat", cfg,
                                                 root / "data" / "b.json"]}
    assert now == before, sorted(k for k in before if before[k] != now.get(k))
    resumed = [x for x in (root / "systemctl.log").read_text(encoding="utf-8").splitlines() if x.startswith("RESUME")]
    assert any("scadaserver6" in x for x in resumed) and any("scadacomm6" in x for x in resumed), resumed
    assert not (root / "state" / "rollback-journal.json").exists()
# FAB-0115 (Q01 rev 89): rollback que FALHA mantém o journal e sai com erro explícito.
with tempfile.TemporaryDirectory(prefix="rc-115-fdd-", ignore_cleanup_errors=True) as tmp:
    root = Path(tmp)
    env = {**os.environ, "PYTHONPATH": str(REPO / "backend"), "RC_TEST_FAIL_ROLLBACK": "1"}
    proc = subprocess.run([sys.executable, "-c", CHILD, str(root), str(REPO)], cwd=REPO / "backend",
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120, check=False, env=env)
    assert proc.returncode == 2, (proc.returncode, proc.stdout[-1500:])
    assert "rollback incompleto" in proc.stdout and "journal mantido" in proc.stdout and "disco cheio" in proc.stdout, \
        proc.stdout[-1500:]
    assert (root / "state" / "rollback-journal.json").exists()
    before = json.loads((root / "before.json").read_text(encoding="utf-8"))
    proc = _resume(root)
    assert proc.returncode == 0 and "db:rapid_device_num=210" in proc.stdout, proc.stdout[-1500:]
    dat, cfg = root / "scada" / "BaseDAT", root / "scada" / "ScadaComm" / "Config" / "ScadaCommConfig.xml"
    now = {p.name: p.read_bytes().hex() for p in [dat / "commline.dat", dat / "device.dat", dat / "cnl.dat", cfg,
                                                 root / "data" / "b.json"]}
    assert now == before and _device_num(root) == 210
    assert not (root / "state" / "rollback-journal.json").exists()
print("Rollback da retirada que falha (disco cheio): rc 2 'rollback incompleto; journal mantido'; a próxima operação "
      "retoma e restaura arquivos, bindings e rapid_device_num=210: OK")
print("Retirada cortada depois do clear do banco e antes do commit: a retomada devolve rapid_device_num=210, "
      "arquivos e bindings anteriores e religa os serviços parados: OK")

# FAB-0115 (2)/(3): provisão resistente a SIGTERM e parada do Comm com prazo (processo separado).
_fab0115 = subprocess.run(
    [sys.executable, str(Path(__file__).resolve().parent / "rapid_provision_sigterm_comm_stop.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    text=True, timeout=300, check=False,
)
assert _fab0115.returncode == 0, _fab0115.stdout
print("Provisão resistente a SIGTERM e parada do Comm com prazo (FAB-0115): OK")
