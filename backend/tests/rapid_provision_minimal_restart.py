"""FAB-0097 R1: provisionar/reconciliar 1 gerador não para o Rapid do parque inteiro.

Rapid simulado em diretório temporário (BaseDAT real no formato v4, ScadaCommConfig.xml e
templates do repositório) e systemctl falso que registra cada ação. Prova:

1. provisionamento novo: NENHUM "stop"; os arquivos são escritos atomicamente com o Rapid
   rodando e só depois Server+Comm recebem try-restart, dentro da janela anunciada;
2. reconciliação sem mudança: nenhum serviço é tocado;
3. reconciliação que só muda o XML do Comm: só o Comm reinicia (o Server segue servindo);
4. falha no reinício: arquivos voltam do backup byte a byte e a configuração anterior é
   recarregada; bindings ficam como estavam;
5. overlay: durante a janela, os OUTROS geradores seguem online pelas amostras já coletadas
   (sem a janela, o mesmo cenário deixa o parque inteiro em falha); amostra mais velha que o
   limite continua stale; janela vencida volta às regras normais.
"""
import json
import os
import struct
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
tmp = tempfile.TemporaryDirectory(prefix="rc-provision-minimal-")
root = Path(tmp.name)
os.environ["RC_DATA_DIR"] = str(root / "data")
os.environ["RC_DB_FILE"] = str(root / "data" / "prov.db")
os.environ["RC_PROJECT_ROOT"] = str(REPO)
os.environ["RC_RAPID_BINDINGS"] = str(root / "data" / "rapid-bindings.json")
os.environ["RC_RAPID_MUTATION_FILE"] = str(root / "run" / "rapid-mutation.json")
os.environ["RC_RAPID_SERVER_SETTLE_SECONDS"] = "0"
os.environ.pop("RC_ENVIRONMENT", None)
sys.path.insert(0, str(REPO / "rapid" / "provisioning"))

# Root simulado: o provisionador exige root (os.geteuid() == 0) e o runner do CI não é root.
# Injetado só neste processo de teste (isolado); a exigência em produção não muda e é
# verificada abaixo com uid != 0. Tudo roda em diretório temporário com systemctl falso.
EUID = {"uid": 0}
os.geteuid = lambda: EUID["uid"]
# Portabilidade só para rodar fora do Linux (CI é Linux): sem efeito lá.
if not hasattr(os, "fchown"):
    os.fchown = lambda *_a: None
if os.name == "nt":  # Windows não faz fsync de descritor aberto só para leitura
    _fsync = os.fsync

    def _tolerant_fsync(fd):
        try:
            _fsync(fd)
        except OSError:
            pass

    os.fsync = _tolerant_fsync

import provision_generator as pg  # noqa: E402
import rapid_apply  # noqa: E402
import rapid_dat  # noqa: E402
from app import db, rapid  # noqa: E402

# ---------------------------------------------------------------- BaseDAT v4 de teste
INT, BOOL, STR = rapid_dat.TYPE_INTEGER, rapid_dat.TYPE_BOOLEAN, rapid_dat.TYPE_STRING


def field_def(name, data_type, allow_null):
    block = bytearray(60)
    block[0] = len(name)
    block[1:1 + len(name)] = name.encode("ascii")
    block[51] = data_type
    block[52] = 1 if allow_null else 0
    block[58:60] = struct.pack("<H", rapid_dat.crc16(bytes(block[:58])))
    return bytes(block)


def empty_table(path, fields):
    header = struct.pack("<HHHH", 1, 4, 0, len(fields)) + bytes(12)
    path.write_bytes(header + b"".join(field_def(*f) for f in fields))


SCADA = root / "scada"
DAT = SCADA / "BaseDAT"
DAT.mkdir(parents=True)
(SCADA / "ScadaComm" / "Config").mkdir(parents=True)
empty_table(DAT / "commline.dat", [("CommLineNum", INT, False), ("Name", STR, False), ("Descr", STR, True)])
empty_table(DAT / "device.dat", [
    ("DeviceNum", INT, False), ("Name", STR, False), ("Code", STR, True), ("DevTypeID", INT, True),
    ("NumAddress", INT, True), ("StrAddress", STR, True), ("CommLineNum", INT, True), ("Descr", STR, True)])
empty_table(DAT / "cnl.dat", [
    ("CnlNum", INT, False), ("Active", BOOL, False), ("Name", STR, False), ("Code", STR, True),
    ("DataTypeID", INT, True), ("DataLen", INT, True), ("CnlTypeID", INT, False), ("ObjNum", INT, True),
    ("DeviceNum", INT, True), ("TagNum", INT, True), ("TagCode", STR, True), ("FormulaEnabled", BOOL, False),
    ("InFormula", STR, True), ("OutFormula", STR, True), ("FormatID", INT, True), ("OutFormatID", INT, True),
    ("QuantityID", INT, True), ("UnitID", INT, True), ("LimID", INT, True), ("ArchiveMask", INT, True),
    ("EventMask", INT, True)])
CFG = SCADA / "ScadaComm" / "Config" / "ScadaCommConfig.xml"
CFG.write_text("<?xml version='1.0' encoding='utf-8'?>\n<ScadaCommConfig><Lines /></ScadaCommConfig>", encoding="utf-8")

pg.SCADA, pg.DAT, pg.CFG = SCADA, DAT, CFG
pg.STATE = root / "state"
pg.RUNTIME_BINDINGS = Path(os.environ["RC_RAPID_BINDINGS"])
pg._verify_controller_identity = lambda generator, pack: None  # sem rede no teste

# ---------------------------------------------------------------- systemctl falso
calls = []
marker_seen = []
FAIL = {"restart": 0, "reload": 0, "inactive_after_reload": False}
RELOADED = []


def fake_run(cmd, *args, **kwargs):
    if cmd[:1] == ["systemctl"]:
        calls.append(tuple(cmd[1:3]))
        if cmd[1] == "restart":  # recarga da configuração anterior no rollback (FAB-0115)
            RELOADED.append(cmd[2])
            if FAIL["reload"] > 0:
                FAIL["reload"] -= 1
                raise subprocess.CalledProcessError(1, cmd, "", "Job for scadacomm6 failed (sintético)")
        if cmd[1] == "is-active" and FAIL["inactive_after_reload"] and RELOADED:
            return subprocess.CompletedProcess(cmd, 3, "failed\n", "")
        if cmd[1] == "try-restart":
            marker_seen.append(json.loads(rapid_apply.MUTATION_FILE.read_text(encoding="utf-8")))
            if FAIL["restart"] > 0:
                FAIL["restart"] -= 1
                raise subprocess.CalledProcessError(1, cmd, "", "Job failed (sintético)")
        return subprocess.CompletedProcess(cmd, 0, "active\n", "")
    raise AssertionError(f"comando inesperado: {cmd}")


rapid_apply.subprocess.run = fake_run


def actions():  # is-active: só leitura (escopo ativo antes do reinício e confirmação do rollback)
    return [call for call in calls if call[0] != "is-active"]
pg.ensure_stopped_for_mutation = lambda: (_ for _ in ()).throw(AssertionError("não deveria exigir parada"))

db.init_db()


def make_generator(tag, port):
    return db.create_generator({
        "tag": tag, "site": "Teste", "controller_type": "COMAP", "controller_model": "InteliGen 200",
        "transport": "reverse_tcp", "listen_port": port, "modbus_unit": 1, "enabled": True,
    })


def snapshot_files():
    return {p.name: p.read_bytes() for p in [DAT / "commline.dat", DAT / "device.dat", DAT / "cnl.dat", CFG]}


# 1. provisionamento novo
gen_a = make_generator("GENA", 15001)
gen_b = make_generator("GENB", 15002)
replaced = []
original_atomic = rapid_apply._atomic_replace


def recording_atomic(path, data, **kwargs):
    replaced.append(Path(path).name)
    return original_atomic(path, data, **kwargs)


rapid_apply._atomic_replace = recording_atomic
# A exigência de root continua valendo: sem root, recusa antes de tocar qualquer arquivo.
EUID["uid"] = 1000
_files_before_denied = snapshot_files()
try:
    pg.provision(gen_a["id"])
except PermissionError as exc:
    assert "exige root" in str(exc), exc
else:
    raise AssertionError("provision sem root deveria recusar")
assert snapshot_files() == _files_before_denied and not calls, calls
EUID["uid"] = 0
print("Sem root: provisionamento recusado, nada alterado: OK")

result_a = pg.provision(gen_a["id"])
assert result_a["restart"] == {"scope": "server+comm", "restarted": ["scadaserver6.service", "scadacomm6.service"]}, result_a["restart"]
assert actions() == [("try-restart", "scadaserver6.service"), ("try-restart", "scadacomm6.service")], calls
assert not any(action == "stop" for action, _ in calls)
assert "ScadaCommConfig.xml" in replaced, replaced  # XML do Comm gravado de forma atômica
assert marker_seen and all(m["generatorId"] == gen_a["id"] and m["scope"] == "server+comm" for m in marker_seen)
assert not rapid_apply.MUTATION_FILE.exists(), "janela não foi encerrada"
assert not list(CFG.parent.glob(".*.tmp")), "temporário sobrou"
ET.parse(CFG)
result_b = pg.provision(gen_b["id"])
assert result_b["restart"]["scope"] == "server+comm"
print("Provisionamento: escrita atômica com o Rapid rodando, sem stop, try-restart só na janela: OK")

# 2. reconciliação sem mudança: nada reinicia
calls.clear()
before = snapshot_files()
result = pg.provision(gen_a["id"])
assert result["existing"] is True and result["restart"] == {"scope": "none", "restarted": []}, result["restart"]
assert calls == [], calls
assert snapshot_files() == before, "reconciliação sem mudança reescreveu arquivo do Rapid"
print("Reconciliação sem mudança: nenhum serviço tocado, nenhum arquivo do Rapid reescrito: OK")

# 3. só o XML do Comm divergente: só o Comm reinicia
tree = ET.parse(CFG)
device = next(d for d in tree.getroot().iter("Device") if d.get("number") == str(result_a["binding"]["rapid_device_num"]))
device.set("delay", "9999")
tree.write(CFG, encoding="utf-8", xml_declaration=True)
calls.clear()
result = pg.provision(gen_a["id"])
assert result["restart"] == {"scope": "comm", "restarted": ["scadacomm6.service"]}, result["restart"]
assert actions() == [("try-restart", "scadacomm6.service")], calls
assert any(c.startswith("xml.device.delay") for c in result["changes"]), result["changes"]
print("Só o XML do Comm mudou: só o Comm reinicia, Server intacto: OK")

# 4. falha no reinício: rollback dos arquivos e recarga da configuração anterior
tree = ET.parse(CFG)
device = next(d for d in tree.getroot().iter("Device") if d.get("number") == str(result_a["binding"]["rapid_device_num"]))
device.set("delay", "7777")
tree.write(CFG, encoding="utf-8", xml_declaration=True)
before = snapshot_files()
bindings_before = pg.RUNTIME_BINDINGS.read_bytes()
calls.clear()
FAIL["restart"] = 1
try:
    pg.provision(gen_a["id"])
except RuntimeError as exc:
    assert "Falha ao reiniciar" in str(exc), exc
else:
    raise AssertionError("falha de reinício não propagou")
assert snapshot_files() == before, "arquivos não voltaram do backup"
assert pg.RUNTIME_BINDINGS.read_bytes() == bindings_before
# FAB-0115 (Q01 rev 90): rollback pelo journal; a configuração anterior é recarregada com restart
# (não try-restart) e confirmada com is-active; o journal só sai depois disso.
assert actions() == [("try-restart", "scadacomm6.service"), ("restart", "scadacomm6.service")], calls
assert calls[-1] == ("is-active", "scadacomm6.service") and not (pg.STATE / "rollback-journal.json").exists(), calls
assert not rapid_apply.MUTATION_FILE.exists()
print("Falha no reinício: arquivos restaurados do backup e configuração anterior recarregada: OK")

# 4b/4c) FAB-0115 (Q01 rev 90): a recarga do rollback que FALHA, ou que deixa o serviço não ativo,
# nunca é engolida: RollbackIncomplete, journal mantido; a próxima operação retoma e confirma.
import rollback_journal  # noqa: E402

JOURNAL = pg.STATE / "rollback-journal.json"
real_save = pg._save_bindings
for label, setup in (("restart falha", lambda: FAIL.update(reload=1)),
                     ("serviço não ativo depois", lambda: FAIL.update(inactive_after_reload=True))):
    tree = ET.parse(CFG)
    device = next(d for d in tree.getroot().iter("Device") if d.get("number") == str(result_a["binding"]["rapid_device_num"]))
    device.set("delay", "5555")
    tree.write(CFG, encoding="utf-8", xml_declaration=True)
    before = snapshot_files()
    calls.clear()
    RELOADED.clear()
    setup()

    def save_fails(items):  # depois do reinício com a config nova: falha num passo posterior
        raise OSError("disco cheio ao gravar bindings (sintético)")

    pg._save_bindings = save_fails
    try:
        pg.provision(gen_a["id"])
        raise AssertionError(f"{label}: provisão não falhou")
    except rollback_journal.RollbackIncomplete as exc:
        assert "journal mantido" in str(exc) and "disco cheio" in str(exc), exc
    finally:
        pg._save_bindings = real_save
    assert JOURNAL.exists(), label
    assert snapshot_files() == before, f"{label}: arquivos não voltaram do backup"
    assert actions()[:2] == [("try-restart", "scadacomm6.service"), ("restart", "scadacomm6.service")], (label, calls)
    FAIL.update(reload=0, inactive_after_reload=False)
    calls.clear()
    pg.resume_interrupted_rollback()  # a próxima operação: restaura (idempotente), recarrega e CONFIRMA
    assert not JOURNAL.exists() and snapshot_files() == before, label
    assert actions() == [("restart", "scadacomm6.service")] and calls[-1] == ("is-active", "scadacomm6.service"), calls
    print(f"4{'b' if label.startswith('restart') else 'c'}) rollback com recarga que {label}: RollbackIncomplete, "
          "journal mantido; a retomada recarrega, confirma ativo e só então apaga o journal: OK")

# ---------------------------------------------------------------- 4d. FAB-0133: renomear a tag
# Renomear não toca no Rapid nem no binding; os nomes antigos lá dentro não são divergência, e a
# reconciliação futura reaproveita Line, Device e canais, trocando só nomes e códigos.
from app import domain_store  # noqa: E402
from rapid_dat import read_table  # noqa: E402

domain_store.sync_legacy_generators()


def cnl_rows():
    _fields, rows = read_table(str(DAT / "cnl.dat"))[:2]
    return {row["CnlNum"]: {k: v for k, v in row.items() if k not in {"Name", "Code"}} for row in rows}


def industrial(binding):
    return {k: v for k, v in binding.items() if k not in {"tag", "reconciled_at"}}


def bound():
    items = json.loads(pg.RUNTIME_BINDINGS.read_text(encoding="utf-8"))
    return items, next(b for b in items if b["generator_id"] == gen_a["id"])


pg.provision(gen_a["id"])  # estado de partida limpo (o passo 4c deixou o delay divergente)
files, channels = snapshot_files(), cnl_rows()
bindings_bytes, (_items, first) = pg.RUNTIME_BINDINGS.read_bytes(), bound()
for old_tag, new_tag in (("GENA", "GENX"), ("GENX", "GENA")):  # renomear e desfazer
    files, bindings_bytes = snapshot_files(), pg.RUNTIME_BINDINGS.read_bytes()
    calls.clear()
    renamed = db.rename_generator_tag(gen_a["id"], old_tag, new_tag, actor="test", reason="ensaio")
    assert snapshot_files() == files and pg.RUNTIME_BINDINGS.read_bytes() == bindings_bytes and not calls, calls
    items, current = bound()
    assert current["tag"] == old_tag and rapid.binding_for(renamed, items) == current
    result = pg.provision(gen_a["id"])
    items, current = bound()
    assert result["existing"] is True and current["tag"] == new_tag
    assert industrial(current) == industrial(first), "Line, Device, canais ou conexão mudaram"
    assert cnl_rows() == channels, "canal criado, removido ou religado"
    assert not any(c.startswith(("channel.add", "channel.restore", "channel.orphaned")) for c in result["changes"])
print("4d) renomear a tag: Rapid e binding intactos; reconciliação futura mantém Line/Device/canais: OK")

# ---------------------------------------------------------------- 4e. FAB-0139: DEIF AGC 150 (GEN)
agc = db.create_generator({
    "tag": "GDEIF", "site": "Teste", "controller_type": "DEIF", "controller_model": "AGC 150",
    "transport": "modbus_tcp_direct", "host": "192.0.2.12", "listen_port": 502, "modbus_unit": 1, "enabled": True,
})
unbound = rapid.overlay_generators([db.get_generator(agc["id"])])[0]
assert "homologada" not in unbound["lastError"] and unbound["mode"] == "N/D", (unbound["lastError"], unbound["mode"])
agc_binding = pg.provision(agc["id"])["binding"]
agc_line = next(line for line in ET.parse(CFG).getroot().iter("Line")
                if any(d.get("number") == str(agc_binding["rapid_device_num"]) for d in line.iter("Device")))
agc_channel = {o.get("name"): o.get("value") for o in agc_line.find("Channel").findall("Option")}
assert (agc_channel["Host"], agc_channel["TcpPort"]) == ("192.0.2.12", "502"), agc_channel
assert agc_line.findtext("LineOptions/CmdEnabled") == "false", "linha do AGC 150 aceitaria comando"
agc_template = ET.parse(CFG.parent / "DrvModbus_RC_AGC150GEN.xml").getroot()
assert len(agc_template.find("Cmds")) == 0 and not agc_template.findall(".//Cmd")
assert len(agc_binding["channels"]) == 15, agc_binding["channels"]
print("4e) DEIF AGC 150: provision oficial cria Line TCP direta e 15 canais, sem comando: OK")

# ---------------------------------------------------------------- 5. overlay com a janela
os.environ["RC_ENVIRONMENT"] = "production"
logs = root / "commlog"
logs.mkdir()
os.environ["RC_RAPID_COMM_LOG_DIR"] = str(logs)
bindings = json.loads(pg.RUNTIME_BINDINGS.read_text(encoding="utf-8"))
rapid.load_bindings = lambda: bindings
generators = [db.get_generator(gen_a["id"]), db.get_generator(gen_b["id"])]
gen_c = make_generator("GENC", 15003)
generators.append(db.get_generator(gen_c["id"]))
rapid._load_bridge_status = lambda: {"updatedAt": 9999999999, "ports": [
    {"remotePort": port, "connected": True} for port in (15001, 15002, 15003)]}


def write_device_logs():
    stamp = time.strftime("%d/%m/%Y %H:%M:%S", time.localtime())
    for b in bindings:
        (logs / f"device{int(b['rapid_device_num']):03d}.txt").write_text(
            f"Status : Normal\nSession time : {stamp}\n", encoding="utf-8")


SYSTEMCTL = {"active": True}


def overlay_run(cmd, *args, **kwargs):
    if cmd[:2] == ["systemctl", "is-active"]:
        ok = SYSTEMCTL["active"]
        return subprocess.CompletedProcess(cmd, 0 if ok else 3, "active\n" if ok else "inactive\n", "")
    raise AssertionError(cmd)


rapid.subprocess.run = overlay_run
READER = {"error": ""}


def reader(nums):
    with rapid._cache_lock:
        if READER["error"]:
            return {}, READER["error"]
        at = time.time()
        channels = {n: {"val": 1, "stat": 1, "defined": True, "at": at} for n in nums}
        for n, item in channels.items():
            rapid._channel_store[n] = dict(item)
        return channels, ""


rapid.read_channels = reader


def statuses():
    rapid._collector_cache.update(at=0.0, error="")
    return {row["tag"]: (row["status"], row["telemetryStale"], row["lastError"], row["health"].get("rapidMutation"))
            for row in rapid.overlay_generators(generators)}


write_device_logs()
normal = statuses()
# GENC é o gerador "sendo provisionado" (sem binding ainda); GENA/GENB são o resto do parque.
assert all(normal[t][0] == "online" and not normal[t][1] and normal[t][2] == "" for t in ("GENA", "GENB")), normal
# Reinício planejado: Server fora (reader falha) e Comm parado (coletor inativo).
READER["error"] = "Motor de telemetria: Connection refused (Server reiniciando)"
SYSTEMCTL["active"] = False
without_window = statuses()
assert all(without_window[t][0] != "online" and without_window[t][1] for t in ("GENA", "GENB")), without_window  # o problema
with rapid_apply.mutation_window(gen_c["id"], "provision", "server+comm"):
    during = statuses()
others = {tag: v for tag, v in during.items() if tag != "GENC"}
assert all(v[0] == "online" and not v[1] and v[2] == "" for v in others.values()), during
assert all(v[3] == f"provision:{gen_c['id']}" for v in during.values()), during
print(f"Janela anunciada: outros geradores seguem online durante o reinício ({others}); sem a janela: "
      f"{sorted({v[0] for v in without_window.values()})}: OK")

# Amostra velha dentro da janela continua stale (nada velho aparece como atual).
with rapid._cache_lock:
    for n in list(rapid._channel_store):
        rapid._channel_store[n]["at"] -= rapid.RAPID_SAMPLE_MAX_AGE + 5
with rapid_apply.mutation_window(gen_c["id"], "provision", "server+comm"):
    aged = statuses()
assert all(aged[t][0] != "online" and aged[t][1] and "expirada" in aged[t][2] for t in ("GENA", "GENB")), aged
# Janela vencida/abusiva: ignorada.
rapid_apply.MUTATION_FILE.write_text(json.dumps({"startedAt": time.time() - 500, "deadline": time.time() + 500}), encoding="utf-8")
assert rapid._mutation_window() is None
rapid_apply.MUTATION_FILE.write_text(json.dumps({"startedAt": time.time() - 90, "deadline": time.time() - 1}), encoding="utf-8")
assert rapid._mutation_window() is None
rapid_apply.MUTATION_FILE.unlink()
print("Dentro da janela amostra velha segue stale; janela vencida ou acima do teto é ignorada: OK")

# 6. FAB-0139: leitura do AGC 150 parado, com os valores lidos em campo em 14/12/2026 (bruto).
RAW = {"battery_voltage": 243, "run_hours": 87, "alarm_count": 2}  # o resto leu zero de verdade
agc_raw = {int(c["cnl"]): RAW.get(k, 0) for k, c in agc_binding["channels"].items()}


def agc_row(missing=()):
    def read(nums):
        at = time.time()
        skip = {int(agc_binding["channels"][k]["cnl"]) for k in missing}
        channels = {n: {"val": agc_raw[n], "stat": 1, "defined": n not in skip, "at": at} for n in nums if n in agc_raw}
        with rapid._cache_lock:
            rapid._channel_store.clear()
            rapid._channel_store.update({n: dict(item) for n, item in channels.items()})
        return channels, ""

    rapid.read_channels = read
    SYSTEMCTL["active"] = True
    rapid._collector_cache.update(at=0.0, error="")
    write_device_logs()
    return rapid.overlay_generators([db.get_generator(agc["id"])])[0]


row = agc_row()
assert (row["status"], row["communication"], row["telemetryStale"]) == ("online", "online", False), row
assert row["battery"] == 24.3 and row["runHours"] == 87 and row["alarms"] == 2, row
assert row["rpm"] == 0 and row["frequency"] == 0 and row["load"] == 0 and row["gen"]["l12"] == 0, row  # zero lido é zero
for absent in ("gcb_closed", "mcb_closed", "controller_mode_raw", "engine_state_raw", "fuel_level",
               "oil_pressure", "coolant_temperature", "mains_voltage_l1"):
    assert absent not in row["metrics"] and absent not in row["definedMetrics"], absent  # painel mostra N/D
assert all(row[k] is None for k in ("fuelLevel", "oilPressure", "coolantTemp", "maintenance", "mainsFrequency")), row
assert row["mode"] == "N/D", row["mode"]  # sem registrador de modo, nunca OFF inventado
assert row["gen"]["l1"] == 0 and all(v is None for v in row["mains"].values()), row
assert not any(v for k, v in row["capabilities"].items() if k != "telemetry"), row["capabilities"]
partial = agc_row(missing=("voltage_l1_l2", "alarm_count"))
assert partial["gen"]["l12"] is None and partial["alarms"] is None, partial  # sem leitura é N/D, nunca zero
print("6) DEIF AGC 150 online: zero lido é 0; sem registrador ou sem leitura é N/D; nenhum comando: OK")

print("RC Geradores provisionamento com parada mínima (FAB-0097 R1): OK")
