"""FAB-0115 (2) e (3): provisão cortada por SIGTERM não deixa Line/Device órfão; Comm para em ~30 s.

(2) Incidente (FAB-0113 seções 3 e 6): a provisão do G-114 para 15032 estourou o prazo do
serviço privilegiado (90 s) às 23:52:53; o SIGTERM matou provision_generator.py SEM rollback (só a
retirada tinha handler, FAB-0109 M7) e a Line 120/Device 226 "RC G-114" (TcpPort 25032, Unit 11)
ficou no ScadaCommConfig.xml e no BaseDAT, fora de qualquer binding: o Rapid seguiu lendo FC03
Unit 11 na 15032. Aqui um processo filho roda provision_generator.main() num Rapid de teste e
recebe SIGTERM real durante o reinício do Comm (o ponto lento): rc 2 com "sinal", arquivos
idênticos aos de antes (nenhuma Line/Device sobra), sem binding, reinício só enfileirado.

(3) scadacomm6 diz "Communicator is stopped" ~10 s após o SIGTERM, mas o processo não sai e o
systemd espera 90 s até o SIGKILL. run_comm_bounded: stop/restart do Comm com prazo
(RC_RAPID_COMM_STOP_GRACE, 30 s); ainda "deactivating" -> systemctl kill SIGKILL e conclusão;
partida lenta ("activating") nunca é morta.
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
                   "RC_PROJECT_ROOT": sys.argv[2], "RC_RAPID_BINDINGS": str(root / "data" / "b.json"),
                   "RC_RAPID_MUTATION_FILE": str(root / "run" / "m.json"), "RC_RAPID_SERVER_SETTLE_SECONDS": "0"})
os.environ.pop("RC_ENVIRONMENT", None)
sys.path.insert(0, str(Path(sys.argv[2]) / "rapid" / "provisioning"))
os.geteuid = lambda: 0
for _name in ("fchown", "chown", "fchmod"):
    if not hasattr(os, _name):
        setattr(os, _name, lambda *a, **k: None)
if os.name == "nt":
    _real_fsync = os.fsync
    def _fsync(fd):
        try:
            _real_fsync(fd)
        except OSError:
            pass
    os.fsync = _fsync
real_run = subprocess.run
def fake_run(cmd, *a, **k):
    if isinstance(cmd, (list, tuple)) and cmd and cmd[0] == "systemctl":
        with log.open("a", encoding="utf-8") as fh:
            fh.write(" ".join(cmd[1:]) + "\n")
        if cmd[1:3] == ["try-restart", "scadacomm6.service"] and not os.environ.get("RC_TEST_CUT_AT_COMMIT"):
            # o Comm "não sai" e o prazo do serviço privilegiado vence: SIGTERM (e um 2º)
            signal.raise_signal(signal.SIGTERM)
            signal.raise_signal(signal.SIGTERM)
        return subprocess.CompletedProcess(cmd, 0, "active\n", "")
    return real_run(cmd, *a, **k)
subprocess.run = fake_run
import provision_generator as pg, rapid_dat
from app import db
if os.environ.get("RC_TEST_FAIL_ROLLBACK"):
    # Q01 rev 89: restauração que "termina" sem restaurar nada (falha silenciosa de disco).
    pg.restore_file = lambda src, dst: None
if os.environ.get("RC_TEST_CUT_AT_COMMIT"):
    # Q01 rev 88: SIGKILL depois do update de rapid_device_num no banco e antes do commit do journal.
    pg.rollback_journal.commit = lambda *a, **k: os._exit(137)
if os.environ.get("RC_TEST_CUT_ROLLBACK"):
    # Q01 rev 86: SIGKILL externo no MEIO do rollback (depois do 1º arquivo restaurado).
    _real_restore, _restored = pg.restore_file, [0]
    def _cut_restore(src, dst):
        _restored[0] += 1
        if _restored[0] == 2:
            os._exit(137)
        _real_restore(src, dst)
    pg.restore_file = _cut_restore
INT, BOOL, STR = rapid_dat.TYPE_INTEGER, rapid_dat.TYPE_BOOLEAN, rapid_dat.TYPE_STRING
def field_def(name, t, nul):
    b = bytearray(60); b[0] = len(name); b[1:1+len(name)] = name.encode(); b[51] = t; b[52] = 1 if nul else 0
    b[58:60] = struct.pack("<H", rapid_dat.crc16(bytes(b[:58]))); return bytes(b)
def empty(path, fields):
    path.write_bytes(struct.pack("<HHHH", 1, 4, 0, len(fields)) + bytes(12) + b"".join(field_def(*f) for f in fields))
scada = root / "scada"; dat = scada / "BaseDAT"; dat.mkdir(parents=True)
(scada / "ScadaComm" / "Config").mkdir(parents=True)
empty(dat / "commline.dat", [("CommLineNum", INT, False), ("Name", STR, False), ("Descr", STR, True)])
empty(dat / "device.dat", [("DeviceNum", INT, False), ("Name", STR, False), ("Code", STR, True), ("DevTypeID", INT, True),
    ("NumAddress", INT, True), ("StrAddress", STR, True), ("CommLineNum", INT, True), ("Descr", STR, True)])
empty(dat / "cnl.dat", [("CnlNum", INT, False), ("Active", BOOL, False), ("Name", STR, False), ("Code", STR, True),
    ("DataTypeID", INT, True), ("DataLen", INT, True), ("CnlTypeID", INT, False), ("ObjNum", INT, True),
    ("DeviceNum", INT, True), ("TagNum", INT, True), ("TagCode", STR, True), ("FormulaEnabled", BOOL, False),
    ("InFormula", STR, True), ("OutFormula", STR, True), ("FormatID", INT, True), ("OutFormatID", INT, True),
    ("QuantityID", INT, True), ("UnitID", INT, True), ("LimID", INT, True), ("ArchiveMask", INT, True),
    ("EventMask", INT, True)])
cfg = scada / "ScadaComm" / "Config" / "ScadaCommConfig.xml"
cfg.write_text("<?xml version='1.0' encoding='utf-8'?>\n<ScadaCommConfig><Lines /></ScadaCommConfig>", encoding="utf-8")
pg.SCADA, pg.DAT, pg.CFG = scada, dat, cfg
pg.STATE = root / "state"
pg.RUNTIME_BINDINGS = Path(os.environ["RC_RAPID_BINDINGS"])
pg._verify_controller_identity = lambda generator, pack: None
db.init_db()
g = db.create_generator({"tag": "G-114", "site": "T", "controller_type": "COMAP", "controller_model": "InteliGen 200",
                         "transport": "reverse_tcp", "listen_port": 15032, "modbus_unit": 11, "enabled": True})
paths = [dat / "commline.dat", dat / "device.dat", dat / "cnl.dat", cfg]
(root / "before.json").write_text(json.dumps({p.name: p.read_bytes().hex() for p in paths}), encoding="utf-8")
(root / "gid").write_text(g["id"], encoding="utf-8")
def dump_after():
    state = {p.name: p.read_bytes().hex() for p in paths}
    state["_bindings"] = pg.RUNTIME_BINDINGS.read_text(encoding="utf-8") if pg.RUNTIME_BINDINGS.exists() else ""
    state["_device"] = db.get_generator(g["id"]).get("rapid_device_num")
    (root / "after.json").write_text(json.dumps(state), encoding="utf-8")
sys.argv = ["provision_generator.py", g["id"]]
try:
    pg.main()
except BaseException as exc:
    dump_after()
    print(json.dumps({"ok": False, "error": str(exc)}), file=sys.stderr)
    raise SystemExit(2)
dump_after()
'''

with tempfile.TemporaryDirectory(prefix="rc-115-sig-", ignore_cleanup_errors=True) as tmp:
    root = Path(tmp)
    proc = subprocess.run([sys.executable, "-c", CHILD, str(root), str(REPO)], cwd=REPO / "backend",
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=180,
                          check=False, env={**os.environ, "PYTHONPATH": str(REPO / "backend")})
    log = (root / "systemctl.log").read_text(encoding="utf-8").splitlines() if (root / "systemctl.log").exists() else []
    assert proc.returncode == 2 and "sinal" in proc.stdout, (proc.returncode, proc.stdout[-1500:], log)
    before = json.loads((root / "before.json").read_text(encoding="utf-8"))
    after = json.loads((root / "after.json").read_text(encoding="utf-8"))
    changed = sorted(k for k in before if before[k] != after.get(k))
    assert not changed, f"arquivos do Rapid alterados após o SIGTERM (Line/Device órfão): {changed}"
    assert after["_bindings"] in ("", "[]") and after["_device"] in (None, 0), after
    assert "--no-block try-restart scadaserver6.service" in log and "--no-block try-restart scadacomm6.service" in log, log
    assert not (root / "state" / "rollback-journal.json").exists(), "journal ficou após rollback concluído"
print("(2) SIGTERM no reinício do Comm durante a provisão: rc 2, BaseDAT/XML idênticos (nenhuma Line/Device "
      "órfão), sem binding, reinício com a config anterior só enfileirado: OK")

# (2b) Q01 rev 86: SIGKILL no meio do rollback; a próxima operação retoma pelo journal.
RESUME = r'''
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
def fake_run(cmd, *a, **k):
    with log.open("a", encoding="utf-8") as fh:
        fh.write("RESUME " + " ".join(cmd[1:]) + "\\n")
    return subprocess.CompletedProcess(cmd, 0, "active\\n", "")
subprocess.run = fake_run
import provision_generator as pg
pg.STATE = root / "state"
report = pg.resume_interrupted_rollback()
print(json.dumps(report))
'''
with tempfile.TemporaryDirectory(prefix="rc-115-cut-", ignore_cleanup_errors=True) as tmp:
    root = Path(tmp)
    env = {**os.environ, "PYTHONPATH": str(REPO / "backend"), "RC_TEST_CUT_ROLLBACK": "1"}
    proc = subprocess.run([sys.executable, "-c", CHILD, str(root), str(REPO)], cwd=REPO / "backend",
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=180, check=False, env=env)
    assert proc.returncode == 137, (proc.returncode, proc.stdout[-1500:])
    before = json.loads((root / "before.json").read_text(encoding="utf-8"))
    dat, cfg = root / "scada" / "BaseDAT", root / "scada" / "ScadaComm" / "Config" / "ScadaCommConfig.xml"
    paths = [dat / "commline.dat", dat / "device.dat", dat / "cnl.dat", cfg]
    mixed = sorted(p.name for p in paths if p.read_bytes().hex() != before[p.name])
    assert mixed and (root / "state" / "rollback-journal.json").exists(), (mixed, list((root / "state").iterdir()))
    env.pop("RC_TEST_CUT_ROLLBACK")
    proc = subprocess.run([sys.executable, "-c", RESUME, str(root), str(REPO)], cwd=REPO / "backend",
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=120, check=False, env=env)
    assert proc.returncode == 0 and "rollback interrompido retomado" in proc.stdout, proc.stdout[-1500:]
    changed = sorted(p.name for p in paths if p.read_bytes().hex() != before[p.name])
    assert not changed, f"retomada não restaurou: {changed}"
    assert not (root / "data" / "b.json").exists() or (root / "data" / "b.json").read_text(encoding="utf-8") in ("", "[]")
    assert not (root / "state" / "rollback-journal.json").exists()
    resumed = [line for line in (root / "systemctl.log").read_text(encoding="utf-8").splitlines() if line.startswith("RESUME")]
    assert any("scadaserver6" in line for line in resumed) and any("scadacomm6" in line for line in resumed), resumed
print(f"(2b) SIGKILL no meio do rollback da provisão: arquivos misturados ({', '.join(mixed)}) e journal "
      "presente; a retomada restaura tudo byte a byte, religa server+comm e apaga o journal: OK")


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
def fake_run(cmd, *a, **k):
    if cmd[1] == "is-active":
        return subprocess.CompletedProcess(cmd, 3, "inactive\\n", "")
    with log.open("a", encoding="utf-8") as fh:
        fh.write("RESUME " + " ".join(cmd[1:]) + "\\n")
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


# (2c) Q01 rev 88: corte entre o update do banco e o commit; a retomada devolve rapid_device_num.
with tempfile.TemporaryDirectory(prefix="rc-115-db-", ignore_cleanup_errors=True) as tmp:
    root = Path(tmp)
    env = {**os.environ, "PYTHONPATH": str(REPO / "backend"), "RC_TEST_CUT_AT_COMMIT": "1"}
    proc = subprocess.run([sys.executable, "-c", CHILD, str(root), str(REPO)], cwd=REPO / "backend",
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=180, check=False, env=env)
    assert proc.returncode == 137, (proc.returncode, proc.stdout[-1500:])
    cut_device = _device_num(root)
    assert cut_device and (root / "state" / "rollback-journal.json").exists(), cut_device
    before = json.loads((root / "before.json").read_text(encoding="utf-8"))
    dat, cfg = root / "scada" / "BaseDAT", root / "scada" / "ScadaComm" / "Config" / "ScadaCommConfig.xml"
    paths = [dat / "commline.dat", dat / "device.dat", dat / "cnl.dat", cfg]
    assert any(p.read_bytes().hex() != before[p.name] for p in paths)
    proc = _resume(root)
    assert proc.returncode == 0 and "db:rapid_device_num=None" in proc.stdout, proc.stdout[-1500:]
    assert _device_num(root) is None, _device_num(root)
    assert not [p.name for p in paths if p.read_bytes().hex() != before[p.name]]
    assert not (root / "state" / "rollback-journal.json").exists()
print(f"(2c) SIGKILL depois do update do banco (rapid_device_num={cut_device}) e antes do commit: a retomada "
      "devolve o cadastro a NULL e os arquivos ao estado anterior: OK")

# (2d) Q01 rev 89: rollback que não confere mantém o journal, sai com erro explícito e é retomado.
with tempfile.TemporaryDirectory(prefix="rc-115-fail-", ignore_cleanup_errors=True) as tmp:
    root = Path(tmp)
    env = {**os.environ, "PYTHONPATH": str(REPO / "backend"), "RC_TEST_FAIL_ROLLBACK": "1"}
    proc = subprocess.run([sys.executable, "-c", CHILD, str(root), str(REPO)], cwd=REPO / "backend",
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=180, check=False, env=env)
    assert proc.returncode == 2 and "rollback incompleto" in proc.stdout and "journal mantido" in proc.stdout, proc.stdout[-1500:]
    assert (root / "state" / "rollback-journal.json").exists()
    before = json.loads((root / "before.json").read_text(encoding="utf-8"))
    dat, cfg = root / "scada" / "BaseDAT", root / "scada" / "ScadaComm" / "Config" / "ScadaCommConfig.xml"
    paths = [dat / "commline.dat", dat / "device.dat", dat / "cnl.dat", cfg]
    assert any(p.read_bytes().hex() != before[p.name] for p in paths)
    log = (root / "systemctl.log").read_text(encoding="utf-8").splitlines()
    cut = max(i for i, line in enumerate(log) if line == "try-restart scadacomm6.service")
    assert log[cut + 1:] == [], log  # nada recarregado depois do sinal: os arquivos estavam errados
    proc = _resume(root)
    assert proc.returncode == 0 and "rollback interrompido retomado" in proc.stdout, proc.stdout[-1500:]
    assert not [p.name for p in paths if p.read_bytes().hex() != before[p.name]]
    assert _device_num(root) is None and not (root / "state" / "rollback-journal.json").exists()
print("(2d) rollback da provisão que não confere: rc 2 'rollback incompleto; journal mantido', Rapid não recarregado "
      "com arquivos errados; a próxima operação retoma e restaura tudo: OK")

# (3) run_comm_bounded, em processo com systemctl simulado.
os.environ.pop("RC_RAPID_COMM_STOP_GRACE", None)
sys.path.insert(0, str(REPO / "rapid" / "provisioning"))
import service_guard as sg  # noqa: E402

REAL_RUN = subprocess.run

calls = []
script = {}


def fake_run(cmd, *args, **kwargs):
    calls.append((tuple(cmd[1:]), kwargs.get("timeout")))
    action = cmd[1]
    if action == "is-active":
        return subprocess.CompletedProcess(cmd, 3, script.get("state", "inactive") + "\n", "")
    if script.get("hang") == action:
        script.pop("hang")
        raise subprocess.TimeoutExpired(cmd, kwargs.get("timeout"))
    return subprocess.CompletedProcess(cmd, 0, "", "")


sg.subprocess.run = fake_run
assert sg.COMM_STOP_GRACE == 30.0

sg.run_comm_bounded("stop")
assert calls == [(("stop", "scadacomm6.service"), 30.0)], calls
print("(3a) Comm que sai normalmente: 1 stop com prazo de 30 s, nada mais: OK")

calls.clear()
script.update({"hang": "stop", "state": "deactivating"})
sg.run_comm_bounded("stop")
assert [c[0] for c in calls] == [("stop", "scadacomm6.service"), ("is-active", "scadacomm6.service"),
                                 ("kill", "scadacomm6.service", "--signal=SIGKILL"), ("stop", "scadacomm6.service")], calls
print("(3b) Comm preso em 'deactivating' após 30 s: SIGKILL controlado (systemctl kill) e stop concluído: OK")

calls.clear()
script.update({"hang": "restart", "state": "activating"})
sg.run_comm_bounded("restart")
assert [c[0] for c in calls] == [("restart", "scadacomm6.service"), ("is-active", "scadacomm6.service"),
                                 ("start", "scadacomm6.service")], calls
assert calls[0][1] == 60.0 and not any(c[0][0] == "kill" for c in calls), calls
print("(3c) restart lento na PARTIDA ('activating'): nunca SIGKILL, aguarda o start: OK")

calls.clear()
script.clear()
state = {"scadacomm6.service": True, "scadaserver6.service": True}


def guard_run(cmd, *args, **kwargs):
    calls.append((tuple(cmd[1:]), kwargs.get("timeout")))
    if cmd[1] == "is-active":
        on = state.get(cmd[2], False)
        return subprocess.CompletedProcess(cmd, 0 if on else 3, "active\n" if on else "inactive\n", "")
    if cmd[1] == "stop":
        state[cmd[2]] = False
    return subprocess.CompletedProcess(cmd, 0, "", "")


sg.subprocess.run = guard_run
saved = sg.stop_for_mutation()
stops = [c for c in calls if c[0][0] == "stop"]
assert stops == [(("stop", "scadacomm6.service"), 30.0), (("stop", "scadaserver6.service"), None)], stops
calls.clear()
sg.time.sleep = lambda _s: None
sg.restore_after_mutation(saved)
assert [c for c in calls if c[0][0] in ("start", "restart")] == [
    (("start", "scadaserver6.service"), None), (("restart", "scadacomm6.service"), 60.0)], calls
print("(3d) janela de mutação: stop/restart do Comm com prazo; Server inalterado: OK")

subprocess.run = sg.subprocess.run = REAL_RUN
for value, expected in (("1000", "120.0"), ("abc", "30.0"), ("nan", "30.0"), ("12", "12.0")):
    out = subprocess.run(
        [sys.executable, "-c", "import service_guard as s; print(s.COMM_STOP_GRACE)"],
        cwd=REPO / "rapid" / "provisioning", env={**os.environ, "RC_RAPID_COMM_STOP_GRACE": value},
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60,
    ).stdout.strip()
    assert out == expected, (value, out)
print("(3e) RC_RAPID_COMM_STOP_GRACE limitado a 5-120 s; inválido/nan = 30 s: OK")
print("RC Geradores provisão resistente a SIGTERM e parada do Comm com prazo (FAB-0115): OK")

# FAB-0115 (Q01 rev 86): journal de rollback (processo separado).
_journal = subprocess.run([sys.executable, str(Path(__file__).resolve().parent / "rapid_rollback_journal.py")],
                          cwd=REPO / "backend", stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                          timeout=300, check=False)
assert _journal.returncode == 0, _journal.stdout
print("Rollback do Rapid atômico por arquivo e retomável (FAB-0115): OK")
