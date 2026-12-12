"""FAB-0097 R3: reconciliação de cadastro com rapid_device_num órfão (caso G-169, FAB-0098).

Cenário espelha o medido pelo E02: G-169 (porta 15012, unit 3, Device 224 já fora do Rapid,
binding retirado, 51 canais inativos) compartilha a porta com o G-132 (unit 1, ativo); a
G-1000KVA (porta 15013, Device 225, Line 119) segue ativa. Prova:

1. padrão = somente leitura: relatório elegível, NADA muda (banco, auditoria, arquivos);
2. cada checagem bloqueia sozinha (canal ativo, Device no XML, Device no device.dat, sem
   binding retirado, binding ativo com o Device, --expect-device divergente, sem root);
3. --confirm limpa só o rapid_device_num do G-169, com auditoria na mesma transação; G-132,
   G-1000KVA, bindings e arquivos do Rapid ficam byte a byte iguais;
4. depois disso a retirada oficial (deprovision) deixa de recusar o G-169.
"""
import io
import json
import os
import shutil
import struct
import sys
import tempfile
import xml.etree.ElementTree as ET
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
tmp = tempfile.TemporaryDirectory(prefix="rc-orphan-device-")
root = Path(tmp.name)
os.environ["RC_DATA_DIR"] = str(root / "data")
os.environ["RC_DB_FILE"] = str(root / "data" / "orphan.db")
os.environ["RC_PROJECT_ROOT"] = str(REPO)
os.environ["RC_RAPID_BINDINGS"] = str(root / "data" / "rapid-bindings.json")
os.environ["RC_RAPID_RETIRED_BINDINGS"] = str(root / "data" / "rapid-retired-bindings.json")
sys.path.insert(0, str(REPO / "rapid" / "provisioning"))

ROOT_UID = {"uid": 0}
os.geteuid = lambda: ROOT_UID["uid"]  # controle do "root" no teste (Linux e Windows)

import deprovision_generator as dg  # noqa: E402
import rapid_dat  # noqa: E402
import reconcile_orphan_device as rod  # noqa: E402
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
DEVICE_FIELDS = [("DeviceNum", INT, False), ("Name", STR, False), ("CommLineNum", INT, True)]
CNL_FIELDS = [("CnlNum", INT, False), ("Active", BOOL, False), ("Name", STR, False), ("DeviceNum", INT, True)]
CNL_169 = list(range(5287, 5338))  # 51 canais, todos inativos


def build_rapid(*, device_224_in_xml=False, device_224_in_dat=False, active_cnl=None):
    table(DAT / "commline.dat", [("CommLineNum", INT, False), ("Name", STR, False)],
          [{"CommLineNum": 108, "Name": "RC G-132"}, {"CommLineNum": 119, "Name": "RC G-1000KVA"}])
    devices = [{"DeviceNum": 210, "Name": "G-132", "CommLineNum": 108},
               {"DeviceNum": 225, "Name": "G-1000KVA", "CommLineNum": 119}]
    if device_224_in_dat:
        devices.append({"DeviceNum": 224, "Name": "G-169", "CommLineNum": 108})
    table(DAT / "device.dat", DEVICE_FIELDS, devices)
    cnls = [{"CnlNum": n, "Active": n == active_cnl, "Name": f"G-169 {n}", "DeviceNum": 224} for n in CNL_169]
    cnls += [{"CnlNum": 6000 + i, "Active": True, "Name": f"G-1000KVA {i}", "DeviceNum": 225} for i in range(5)]
    table(DAT / "cnl.dat", CNL_FIELDS, cnls)
    extra = '<Device number="224" numAddress="3" />' if device_224_in_xml else ""
    CFG.write_text(
        "<?xml version='1.0' encoding='utf-8'?>\n<ScadaCommConfig><Lines>"
        f'<Line number="108"><DevicePolling><Device number="210" numAddress="1" />{extra}</DevicePolling></Line>'
        '<Line number="119"><DevicePolling><Device number="225" numAddress="4" /></DevicePolling></Line>'
        "</Lines></ScadaCommConfig>",
        encoding="utf-8",
    )


build_rapid()
dg.SCADA, dg.DAT, dg.CFG = SCADA, DAT, CFG
dg.RUNTIME_BINDINGS = Path(os.environ["RC_RAPID_BINDINGS"])
dg.RETIRED_BINDINGS = Path(os.environ["RC_RAPID_RETIRED_BINDINGS"])

db.init_db()


def gen(tag, port, unit, device, model="InteliGen 200"):
    return db.create_generator({
        "tag": tag, "site": "Campo", "controller_type": "COMAP", "controller_model": model,
        "transport": "reverse_tcp", "listen_port": port, "modbus_unit": unit,
        "rapid_device_num": device, "enabled": True,
    })


g169 = gen("G-169", 15012, 3, 224, "InteliCompact NT")
g132 = gen("G-132", 15012, 1, 210)
g1000 = gen("G-1000KVA", 15013, 4, 225, "IG4 200")
ACTIVE = [
    {"generator_id": g132["id"], "tag": "G-132", "rapid_line_num": 108, "rapid_device_num": 210,
     "channels": {"rpm": {"cnl": 7001, "scale": 1}}},
    {"generator_id": g1000["id"], "tag": "G-1000KVA", "rapid_line_num": 119, "rapid_device_num": 225,
     "channels": {"rpm": {"cnl": 6000, "scale": 1}}},
]
RETIRED = [{"generator_id": g169["id"], "tag": "G-169", "rapid_line_num": 109, "rapid_device_num": 224,
            "channels": {f"m{n}": {"cnl": n, "scale": 1} for n in CNL_169}, "retired_at": 1761800000}]


def write_bindings(active=ACTIVE, retired=RETIRED):
    dg.RUNTIME_BINDINGS.write_text(json.dumps(active), encoding="utf-8")
    dg.RETIRED_BINDINGS.write_text(json.dumps(retired), encoding="utf-8")


write_bindings()


def files_state():
    paths = [DAT / "commline.dat", DAT / "device.dat", DAT / "cnl.dat", CFG, dg.RUNTIME_BINDINGS, dg.RETIRED_BINDINGS]
    return {p.name: p.read_bytes() for p in paths}


def db_state():
    with db.connect() as conn:
        rows = [dict(r) for r in conn.execute("SELECT * FROM generators ORDER BY id")]
        audits = conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
    return rows, audits


def cli(*args):
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = rod.main(list(args))
    return code, out.getvalue(), err.getvalue()


# 1. somente leitura por padrão
before_files, (before_rows, before_audits) = files_state(), db_state()
code, out, _ = cli(g169["id"])
report = json.loads(out)
assert code == 0 and report["eligible"] is True and report["dryRun"] is True, report
assert [c["check"] for c in report["checks"]] == [
    "gerador_existe", "device_no_cadastro", "sem_binding_ativo", "device_fora_do_rapid",
    "binding_retirado", "canais_inativos", "device_exclusivo_do_cadastro"], report["checks"]
assert report["sharedPort"] == [{"tag": "G-132", "modbusUnit": 1}], report["sharedPort"]
assert files_state() == before_files and db_state() == (before_rows, before_audits)
print("Dry-run (padrão): elegível, porta compartilhada listada, nada alterado: OK")

# 2. cada checagem bloqueia sozinha
def refused(expected_check):
    code, out, _ = cli(g169["id"])
    rep = json.loads(out)
    failed = [c["check"] for c in rep["checks"] if not c["ok"]]
    assert code == 1 and rep["eligible"] is False and expected_check in failed, (expected_check, rep["checks"])
    code, _out, err = cli(g169["id"], "--confirm", "--expect-device", "224")
    assert code == 2 and "recusada" in err and expected_check in err, err
    assert db_state() == (before_rows, before_audits)


build_rapid(active_cnl=5300)
refused("canais_inativos")
build_rapid(device_224_in_xml=True)
refused("device_fora_do_rapid")
build_rapid(device_224_in_dat=True)
refused("device_fora_do_rapid")
build_rapid()
write_bindings(retired=[])
refused("binding_retirado")
write_bindings(retired=[{**RETIRED[0], "rapid_device_num": 999}])
refused("binding_retirado")
write_bindings(active=[*ACTIVE, {"generator_id": "", "tag": "legado", "rapid_line_num": 109,
                                 "rapid_device_num": 224, "channels": {}}])
refused("sem_binding_ativo")
write_bindings()
code, _out, err = cli(g169["id"], "--confirm")
assert code == 2 and "--expect-device" in err, err
code, _out, err = cli(g169["id"], "--confirm", "--expect-device", "225")
assert code == 2 and "não confere" in err, err
ROOT_UID["uid"] = 1000
code, _out, err = cli(g169["id"], "--confirm", "--expect-device", "224")
assert code == 2 and "root" in err, err
ROOT_UID["uid"] = 0
code, _out, err = cli("nao-existe")
assert code == 1
assert files_state() == before_files and db_state() == (before_rows, before_audits)
print("Bloqueios: canal ativo, Device no XML, Device no device.dat, sem binding retirado, "
      "binding ativo com o Device, --expect-device ausente/divergente, sem root: OK")

# Retirada oficial recusa antes da reconciliação (o bloqueio do FAB-0098 2.3).
try:
    dg.deprovision(g169["id"])
except ValueError as exc:
    assert "binding ativo está ausente" in str(exc), exc
else:
    raise AssertionError("deprovision deveria recusar antes da reconciliação")

# 3. --confirm
code, out, _ = cli(g169["id"], "--confirm", "--expect-device", "224")
result = json.loads(out)
assert code == 0 and result["cleared"] is True and result["deviceNumBefore"] == 224, result
after_rows, after_audits = db_state()
assert after_audits == before_audits + 1
by_id_before = {r["id"]: r for r in before_rows}
by_id_after = {r["id"]: r for r in after_rows}
assert by_id_after[g169["id"]]["rapid_device_num"] is None
for other in (g132["id"], g1000["id"]):
    assert by_id_after[other] == by_id_before[other], other  # outros geradores intocados
changed = {k for k in by_id_after[g169["id"]] if by_id_after[g169["id"]][k] != by_id_before[g169["id"]][k]}
assert "rapid_device_num" in changed and changed <= {"rapid_device_num", "updated_at"}, changed
assert files_state() == before_files, "Rapid/bindings alterados"
with db.connect() as conn:
    audit = dict(conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT 1").fetchone())
assert audit["action"] == "reconcile_orphan_device" and audit["entity_id"] == g169["id"], audit
assert json.loads(audit["detail"])["rapid_device_num"] == [224, None], audit["detail"]
# Repetir não faz nada (já não há vínculo).
code, out, _ = cli(g169["id"])
assert code == 1 and json.loads(out)["eligible"] is False
print("--confirm: só o rapid_device_num do G-169 limpo, com auditoria; G-132, G-1000KVA, "
      "bindings e arquivos do Rapid byte a byte iguais: OK")

# 4. retirada oficial deixa de recusar (sem binding: não chama o Rapid)
result = dg.deprovision(g169["id"])
assert result == {"ok": True, "existing": False, "deprovisioned": False, "reason": "binding ativo inexistente"}, result
assert files_state() == before_files
print("Depois da reconciliação a retirada oficial do G-169 segue (sem tocar o Rapid): OK")

print("RC Geradores reconciliação de Device órfão (FAB-0097 R3): OK")

# FAB-0109 M6: lote DSE GenComm com janela de mutação única (processo separado).
import subprocess as _fab0109_subprocess  # noqa: E402

_fab0109 = _fab0109_subprocess.run(
    [sys.executable, str(Path(__file__).resolve().parent / "rapid_dse_batch_window.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_fab0109_subprocess.PIPE,
    stderr=_fab0109_subprocess.STDOUT, text=True, timeout=120, check=False,
)
assert _fab0109.returncode == 0, _fab0109.stdout
print("Lote DSE com janela de mutação única (FAB-0109 M6): OK")

# FAB-0115 (5): remoção de Line/Device órfão específico (processo separado).
import subprocess as _fab0115_subprocess  # noqa: E402

_fab0115 = _fab0115_subprocess.run(
    [sys.executable, str(Path(__file__).resolve().parent / "rapid_remove_orphan_line.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_fab0115_subprocess.PIPE,
    stderr=_fab0115_subprocess.STDOUT, text=True, timeout=300, check=False,
)
assert _fab0115.returncode == 0, _fab0115.stdout
print("Remoção de Line/Device órfão do Rapid (FAB-0115): OK")
