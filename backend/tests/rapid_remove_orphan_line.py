"""FAB-0115 (5): remover Line/Device órfão específico do ScadaComm/BaseDAT fora de binding.

Cenário espelha o medido pelo E02 (FAB-0113 seção 6): Line 120 "RC G-114" (TcpPort 25032) com o
Device 226 (numAddress 11) sobrou da provisão cortada às 23:52:53; a Line 121/Device 217 é a
válida do G-114 (binding ativo); a Line 108 é compartilhada (G-132 Device 210 em binding + um
Device 230 órfão). Prova:
1. padrão = somente leitura: relatório elegível, NADA muda (arquivos, banco, auditoria);
2. recusas: Line/Device em binding ativo (a 121 válida), Device em outra Line, cadastro com o
   Device, canal do Device usado por binding, --expect divergente, sem root;
3. --confirm 120/226: some do XML, do device.dat e do commline.dat; canais do 226 desativados
   (preservados); Line 121, Line 108, bindings e cadastros intocados; auditoria; reinício mínimo;
4. Device órfão numa Line usada por binding ativo: recusado (a Line de outro gerador não é tocada);
5. falha no reinício e sinal (TerminatedBySignal) no reinício: arquivos restaurados byte a byte;
6. Q01 rev 86 (lock): com o lock de mutação do Rapid ocupado, --confirm falha sem alterar nada;
7. Q01 rev 86 (revalidação): uma provisão concorrente que torna a Line 120 válida ENTRE a checagem
   prévia e o lock faz a remoção recusar (revalidação sob o lock); nada é apagado;
8. a provisão e a retirada, como o provision_service as roda (__main__), tomam o MESMO lock: com ele
   ocupado, saem com erro antes de tocar em qualquer arquivo.
"""
import runpy
import io
import json
import os
import struct
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
tmp = tempfile.TemporaryDirectory(prefix="rc-orphan-line-", ignore_cleanup_errors=True)
root = Path(tmp.name)
os.environ["RC_DATA_DIR"] = str(root / "data")
os.environ["RC_DB_FILE"] = str(root / "data" / "orphan.db")
os.environ["RC_PROJECT_ROOT"] = str(REPO)
os.environ["RC_RAPID_BINDINGS"] = str(root / "data" / "rapid-bindings.json")
os.environ["RC_RAPID_RETIRED_BINDINGS"] = str(root / "data" / "rapid-retired-bindings.json")
os.environ["RC_RAPID_MUTATION_FILE"] = str(root / "run" / "rapid-mutation.json")
os.environ["RC_RAPID_SERVER_SETTLE_SECONDS"] = "0"
sys.path.insert(0, str(REPO / "rapid" / "provisioning"))

ROOT_UID = {"uid": 0}
os.geteuid = lambda: ROOT_UID["uid"]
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

import deprovision_generator as dg  # noqa: E402
import provision_generator as pg  # noqa: E402
import rapid_apply  # noqa: E402
import rapid_dat  # noqa: E402
import remove_orphan_rapid_line as rol  # noqa: E402
from app import db  # noqa: E402

INT, BOOL, STR = rapid_dat.TYPE_INTEGER, rapid_dat.TYPE_BOOLEAN, rapid_dat.TYPE_STRING


def field_def(name, data_type, allow_null):
    block = bytearray(60)
    block[0] = len(name)
    block[1:1 + len(name)] = name.encode("ascii")
    block[51] = data_type
    block[52] = 1 if allow_null else 0
    block[58:60] = struct.pack("<H", rapid_dat.crc16(bytes(block[:58])))
    return bytes(block)


def table(path, fields, rows):
    data = struct.pack("<HHHH", 1, 4, 0, len(fields)) + bytes(12) + b"".join(field_def(*f) for f in fields)
    defs = [rapid_dat.FieldDef(n, t, a) for n, t, a in fields]
    path.write_bytes(data + b"".join(rapid_dat._encode_row(defs, row) for row in rows))


SCADA = root / "scada"
DAT = SCADA / "BaseDAT"
DAT.mkdir(parents=True)
(SCADA / "ScadaComm" / "Config").mkdir(parents=True)
CFG = SCADA / "ScadaComm" / "Config" / "ScadaCommConfig.xml"
LINE = '<Line number="{n}" name="{name}"><Channel type="TcpClient"><Option name="Host" value="127.0.0.1" />' \
       '<Option name="TcpPort" value="{port}" /></Channel><DevicePolling>{devs}</DevicePolling></Line>'


def build_rapid():
    table(DAT / "commline.dat", [("CommLineNum", INT, False), ("Name", STR, False)],
          [{"CommLineNum": 108, "Name": "RC G-132"}, {"CommLineNum": 120, "Name": "RC G-114"},
           {"CommLineNum": 121, "Name": "RC G-114"}])
    table(DAT / "device.dat", [("DeviceNum", INT, False), ("Name", STR, False), ("CommLineNum", INT, True)],
          [{"DeviceNum": 210, "Name": "G-132", "CommLineNum": 108}, {"DeviceNum": 217, "Name": "G-114", "CommLineNum": 121},
           {"DeviceNum": 226, "Name": "G-114", "CommLineNum": 120}, {"DeviceNum": 230, "Name": "G-X", "CommLineNum": 108}])
    cnls = [{"CnlNum": 5400 + i, "Active": True, "Name": f"G-114 {i}", "DeviceNum": 226} for i in range(3)]
    cnls += [{"CnlNum": 5384 + i, "Active": True, "Name": f"G-114 v {i}", "DeviceNum": 217} for i in range(3)]
    cnls += [{"CnlNum": 7001, "Active": True, "Name": "G-132 rpm", "DeviceNum": 210},
             {"CnlNum": 7100, "Active": True, "Name": "G-X rpm", "DeviceNum": 230}]
    table(DAT / "cnl.dat", [("CnlNum", INT, False), ("Active", BOOL, False), ("Name", STR, False), ("DeviceNum", INT, True)], cnls)
    lines = "".join([
        LINE.format(n=108, name="RC G-132", port=25012,
                    devs='<Device number="210" name="G-132" numAddress="1" /><Device number="230" name="G-X" numAddress="7" />'),
        LINE.format(n=120, name="RC G-114", port=25032, devs='<Device number="226" name="G-114" numAddress="11" />'),
        LINE.format(n=121, name="RC G-114", port=25030, devs='<Device number="217" name="G-114" numAddress="11" />'),
    ])
    CFG.write_text(f"<?xml version='1.0' encoding='utf-8'?>\n<ScadaCommConfig><Lines>{lines}</Lines></ScadaCommConfig>",
                   encoding="utf-8")


build_rapid()
dg.SCADA, dg.DAT, dg.CFG = SCADA, DAT, CFG
pg.STATE = root / "state"
dg.RUNTIME_BINDINGS = Path(os.environ["RC_RAPID_BINDINGS"])
dg.RETIRED_BINDINGS = Path(os.environ["RC_RAPID_RETIRED_BINDINGS"])
db.init_db()


def gen(tag, port, unit, device):
    return db.create_generator({"tag": tag, "site": "Campo", "controller_type": "COMAP", "controller_model": "InteliGen 200",
                                "transport": "reverse_tcp", "listen_port": port, "modbus_unit": unit,
                                "rapid_device_num": device, "enabled": True})


g114 = gen("G-114", 15030, 11, 217)
g132 = gen("G-132", 15012, 1, 210)
ACTIVE = [
    {"generator_id": g114["id"], "tag": "G-114", "rapid_line_num": 121, "rapid_device_num": 217,
     "channels": {f"c{i}": {"cnl": 5384 + i, "scale": 1} for i in range(3)}},
    {"generator_id": g132["id"], "tag": "G-132", "rapid_line_num": 108, "rapid_device_num": 210,
     "channels": {"rpm": {"cnl": 7001, "scale": 1}}},
]
dg.RUNTIME_BINDINGS.write_text(json.dumps(ACTIVE), encoding="utf-8")
dg.RETIRED_BINDINGS.write_text(json.dumps([]), encoding="utf-8")

calls = []
fail = {"restart": 0, "signal": 0}


def fake_run(cmd, *args, **kwargs):
    if cmd[:1] == ["systemctl"]:
        calls.append(tuple(cmd[1:3]))
        if cmd[1] == "try-restart" and fail["signal"]:
            fail["signal"] -= 1
            raise dg.TerminatedBySignal("provisão interrompida pelo sinal 15")
        if cmd[1] == "try-restart" and fail["restart"]:
            fail["restart"] -= 1
            raise subprocess.CalledProcessError(1, cmd, "", "Job failed (sintético)")
        return subprocess.CompletedProcess(cmd, 0, "active\n", "")
    raise AssertionError(f"comando inesperado: {cmd}")


rapid_apply.subprocess.run = fake_run
FILES = [DAT / "commline.dat", DAT / "device.dat", DAT / "cnl.dat", CFG, dg.RUNTIME_BINDINGS, dg.RETIRED_BINDINGS]


def files_state():
    return {p.name: p.read_bytes() for p in FILES}


def db_state():
    with db.connect() as conn:
        return ([dict(r) for r in conn.execute("SELECT * FROM generators ORDER BY id")],
                conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0])


def run(*argv):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = rol.main(list(argv))
    return code, out.getvalue(), err.getvalue()


# 1) dry-run.
before_files, before_db = files_state(), db_state()
code, out, _ = run("--line", "120", "--device", "226")
report = json.loads(out)
assert code == 0 and report["eligible"] and report["dryRun"] and report["lineWillBeRemoved"], report
assert report["lineInfo"]["xml"]["tcpPort"] == "25032" and report["channels"]["total"] == 3, report
assert files_state() == before_files and db_state() == before_db and calls == []
print("1) dry-run 120/226: elegível (TcpPort 25032, 3 canais), nada alterado: OK")

# 2) recusas.
code, out, _ = run("--line", "121", "--device", "217")
assert code == 1 and not json.loads(out)["eligible"], out
failed = {c["check"] for c in json.loads(out)["checks"] if not c["ok"]}
assert {"sem_binding_ativo", "sem_cadastro", "canais_fora_de_binding"} <= failed, failed
code, out, _ = run("--line", "120", "--device", "217")
assert code == 1 and "device_na_line" in {c["check"] for c in json.loads(out)["checks"] if not c["ok"]}, out
code, _, err = run("--line", "121", "--device", "217", "--confirm", "--expect-line", "121", "--expect-device", "217")
assert code == 2 and "Remoção recusada" in err, err
code, _, err = run("--line", "120", "--device", "226", "--confirm", "--expect-line", "121", "--expect-device", "226")
assert code == 2 and "--expect-line" in err, err
ROOT_UID["uid"] = 1000
code, _, err = run("--line", "120", "--device", "226", "--confirm", "--expect-line", "120", "--expect-device", "226")
assert code == 2 and "root" in err, err
ROOT_UID["uid"] = 0
ghost = gen("G-GHOST", 15099, 9, 226)
code, out, _ = run("--line", "120", "--device", "226")
assert code == 1 and "sem_cadastro" in {c["check"] for c in json.loads(out)["checks"] if not c["ok"]}, out
with db.connect() as conn:
    conn.execute("DELETE FROM generators WHERE id=?", (ghost["id"],))
assert files_state() == before_files and calls == []
print("2) recusas: Line válida em binding, Device em outra Line, cadastro com o Device, --expect divergente, sem root: OK")

# 5a) falha no reinício e sinal no reinício: arquivos restaurados byte a byte.
for key, needle in (("restart", "Falha ao reiniciar"), ("signal", "sinal")):
    fail[key] = 2 if key == "restart" else 1
    snapshot = files_state()
    code, _, err = run("--line", "120", "--device", "226", "--confirm", "--expect-line", "120", "--expect-device", "226")
    assert code == 2 and needle in err, (key, err)
    assert files_state() == snapshot, key
    fail[key] = 0
calls.clear()
print("5) falha e sinal no reinício: rc 2, BaseDAT/XML/bindings restaurados byte a byte: OK")

# 6) lock ocupado por outra mutação: --confirm falha sem alterar nada.
import rapid_lock  # noqa: E402

os.environ["RC_RAPID_PROVISION_LOCK_WAIT"] = "0.3"
snapshot = files_state()
with rapid_lock.rapid_mutation_lock("provisão simulada"):
    code, _, err = run("--line", "120", "--device", "226", "--confirm", "--expect-line", "120", "--expect-device", "226")
assert code == 2 and "outra mutação do Rapid em andamento" in err, err
assert files_state() == snapshot and calls == []
assert rapid_lock.lock_path().parent == Path(os.environ["RC_RAPID_MUTATION_FILE"]).parent
print("6) lock de mutação ocupado: --confirm falha em 0,3 s sem alterar nada: OK")

# 7) provisão concorrente entre a checagem prévia e o lock: a revalidação sob o lock recusa.
real_lock = rol.rapid_mutation_lock
CONCURRENT = ACTIVE + [{"generator_id": "g-new", "tag": "G-114", "rapid_line_num": 120, "rapid_device_num": 226,
                        "channels": {"c0": {"cnl": 5400, "scale": 1}}}]


def lock_after_concurrent_provision(label):
    dg.RUNTIME_BINDINGS.write_text(json.dumps(CONCURRENT), encoding="utf-8")  # a Line 120 passou a ser válida
    return real_lock(label)


rol.rapid_mutation_lock = lock_after_concurrent_provision
snapshot = files_state()
code, _, err = run("--line", "120", "--device", "226", "--confirm", "--expect-line", "120", "--expect-device", "226")
rol.rapid_mutation_lock = real_lock
assert code == 2 and "revalidação sob o lock" in err and "sem_binding_ativo" in err, err
after = files_state()
assert after["rapid-bindings.json"] == json.dumps(CONCURRENT).encode()
assert {k: v for k, v in after.items() if k != "rapid-bindings.json"} == \
    {k: v for k, v in snapshot.items() if k != "rapid-bindings.json"} and calls == []
dg.RUNTIME_BINDINGS.write_text(json.dumps(ACTIVE), encoding="utf-8")
print("7) provisão concorrente torna a Line 120 válida antes do lock: revalidação sob o lock recusa, nada apagado: OK")

# 8) provisão e retirada (__main__, como o provision_service roda) tomam o MESMO lock.
for script, label in (("provision_generator.py", "provisão"), ("deprovision_generator.py", "retirada")):
    snapshot = files_state()
    saved_argv, err = sys.argv, io.StringIO()
    sys.argv = [script, g114["id"]]
    try:
        with rapid_lock.rapid_mutation_lock("remoção simulada"), redirect_stderr(err):
            runpy.run_path(str(REPO / "rapid" / "provisioning" / script), run_name="__main__")
        raise AssertionError(f"{script} rodou com o lock ocupado")
    except SystemExit as exc:
        assert exc.code == 2 and f"{label}: outra mutação do Rapid em andamento" in err.getvalue(), err.getvalue()
    finally:
        sys.argv = saved_argv
    assert files_state() == snapshot and calls == [], script
print("8) provisão e retirada (__main__) param no MESMO lock ocupado, sem tocar arquivos: OK")
os.environ["RC_RAPID_PROVISION_LOCK_WAIT"] = "5"

# 3) --confirm 120/226.
audits_before = db_state()[1]
gens_before = db_state()[0]
def canon(element):
    return ET.canonicalize(ET.tostring(element, encoding="unicode"), strip_text=True)


line121_before = canon([l for l in ET.parse(CFG).getroot().iter("Line") if l.get("number") == "121"][0])
code, out, err = run("--line", "120", "--device", "226", "--confirm", "--expect-line", "120", "--expect-device", "226")
assert code == 0, (out, err)
result = json.loads(out)
assert result["removed"] and "xml.line.removed:120" in result["changes"] and "commline.dat.removed:120" in result["changes"], result
xml_root = ET.parse(CFG).getroot()
lines = {l.get("number"): l for l in xml_root.iter("Line")}
assert "120" not in lines and canon(lines["121"]) == line121_before, (canon(lines["121"]), line121_before)
_, dev_rows = rapid_dat.read_table(str(DAT / "device.dat"))
_, line_rows = rapid_dat.read_table(str(DAT / "commline.dat"))
_, cnl_rows = rapid_dat.read_table(str(DAT / "cnl.dat"))
assert {r["DeviceNum"] for r in dev_rows} == {210, 217, 230} and {r["CommLineNum"] for r in line_rows} == {108, 121}
assert all(not r["Active"] for r in cnl_rows if r["DeviceNum"] == 226) and len([r for r in cnl_rows if r["DeviceNum"] == 226]) == 3
assert all(r["Active"] for r in cnl_rows if r["DeviceNum"] in (210, 217, 230))
assert files_state()["rapid-bindings.json"] == before_files["rapid-bindings.json"]
assert db_state()[0] == gens_before and db_state()[1] == audits_before + 1
assert calls == [("try-restart", "scadaserver6.service"), ("try-restart", "scadacomm6.service")], calls
with db.connect() as conn:
    audit = conn.execute("SELECT actor,action,entity_type,entity_id FROM audit_log ORDER BY id DESC LIMIT 1").fetchone()
assert tuple(audit) == ("rapid-provisioner", "remove_orphan_rapid_line", "rapid_line", "120"), tuple(audit)
print("3) --confirm 120/226: Line/Device fora do XML e BaseDAT, canais desativados, Line 121/bindings/cadastros "
      "intocados, auditoria, reinício mínimo: OK")

# 4) Device órfão numa Line usada por binding ativo (G-132 na 108): recusado, nada muda.
calls.clear()
snapshot = files_state()
code, _, err = run("--line", "108", "--device", "230", "--confirm", "--expect-line", "108", "--expect-device", "230")
assert code == 2 and "sem_binding_ativo" in err and "G-132" in err, err
assert files_state() == snapshot and calls == []
print("4) Device órfão em Line usada por binding ativo: recusado (a Line de outro gerador não é tocada): OK")
print("RC Geradores remoção de Line/Device órfão do Rapid (FAB-0115): OK")
