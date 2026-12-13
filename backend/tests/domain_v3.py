import os
import subprocess
import sys
import sqlite3
import tempfile
from pathlib import Path

from fastapi import HTTPException

# Isola completamente o banco do teste antes de importar app.config/db.
tmp = tempfile.TemporaryDirectory(prefix="rc-domain-v3-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "domain-v3.db")
os.environ["RC_ENABLE_IG200_CONTROL"] = "0"

from app import db, domain_bundle, domain_store, platform_store, traffic_store  # noqa: E402
from app.controller_library import catalog_for_model, library_summary, pack_for_model  # noqa: E402
from app.domain_routes import (  # noqa: E402
    asset_delete,
    asset_link_delete,
    connection_delete,
    ControllerUpdate,
    controller_delete,
    controller_update,
)
from app.main import _approved_modem_for_reverse_port  # noqa: E402


db.init_db()
domain_store.init_domain_db()
platform_store.init_platform_db()
user = {"email": "test@local", "role": "administrador"}

# Reverse TCP só pode nascer depois de um modem aprovado para a porta.
assert _approved_modem_for_reverse_port(15001) is None
pending_modem = platform_store.create_field_device(
    {
        "kind": "modem",
        "name": "MDM-PENDING",
        "status": "unknown",
        "metadata": {"admissionPort": 15001, "admissionIp": "10.0.0.10"},
    },
    actor="test",
)
assert _approved_modem_for_reverse_port(15001) is None
platform_store.update_field_device(
    pending_modem["id"],
    {"status": "approved_unlinked"},
    actor="test",
)
approved_modem = _approved_modem_for_reverse_port(15001)
assert approved_modem and approved_modem["id"] == pending_modem["id"]
platform_store.update_field_device(
    pending_modem["id"],
    {"active": False},
    actor="test",
)
assert _approved_modem_for_reverse_port(15001) is None

library = library_summary()
catalog = library["catalog"]
assert len(catalog) >= 100, len(catalog)
assert {item["manufacturer"] for item in catalog} >= {"ComAp", "DSE"}
assert not any(item.get("status") == "inventory_only" for item in catalog)

ig200 = catalog_for_model("InteliGen 200")
assert ig200 and ig200["provisionable"] is True
assert ig200["registerable"] is True
assert ig200["packLifecycle"] == "production"
pack = pack_for_model("IG200")
assert pack and pack["schema"] == 4
assert pack["capabilities"]["start"] is True
assert pack["capabilities"]["stop"] is True
assert set(pack.get("commands") or {}) == {"start", "stop"}
assert pack["commands"]["start"]["executor"] == "ig200_privileged"
assert pack["commands"]["stop"]["executor"] == "ig200_privileged"
for forbidden in (
    "auto",
    "manual",
    "test",
    "mcb_open",
    "mcb_close",
    "gcb_open",
    "gcb_close",
    "paralleling",
):
    assert pack["capabilities"][forbidden] is False, forbidden

# Equipamentos não-genset continuam fora do cadastro de geradores quando não
# existe fluxo técnico específico para sua aplicação.
dse335 = catalog_for_model("DSE335")
assert dse335 and dse335["application"] == "ats"
assert dse335["provisionable"] is False
assert dse335["registerable"] is False
assert dse335["onboardingMode"] == "catalog_only"
assert not dse335.get("packLifecycle")

# Todo modelo classificado como genset pode receber cadastro operacional mesmo
# antes da homologação do pack. Isso NÃO concede Rapid nem comandos.
intelicompact_mint = catalog_for_model("InteliCompact NT MINT")
assert intelicompact_mint and intelicompact_mint["application"] == "genset"
assert intelicompact_mint["registerable"] is True
assert intelicompact_mint["provisionable"] is False
assert intelicompact_mint["onboardingMode"] == "registration_open"
assert not intelicompact_mint.get("packLifecycle")
assert not any(
    intelicompact_mint.get("capabilities", {}).get(name)
    for name in (
        "start",
        "stop",
        "auto",
        "manual",
        "test",
        "mcb_open",
        "mcb_close",
        "gcb_open",
        "gcb_close",
        "paralleling",
    )
)

# DSE GenComm pode ser materializado em produção exclusivamente para leitura
# quando o contrato documental é completo. Isso não equivale a field validation.
dse8610 = catalog_for_model("DSE8610 MKII")
assert dse8610 and dse8610["packLifecycle"] == "production"
assert dse8610["packStatus"] == "production"
assert dse8610["registerable"] is True
assert dse8610["onboardingMode"] == "production"
assert dse8610["provisionable"] is True
assert dse8610["capabilities"]["telemetry"] is True
assert dse8610["validatedTelemetry"] == []
assert dse8610["documentedTelemetry"]
assert not any(
    dse8610["capabilities"].get(name)
    for name in ("start", "stop", "off", "auto", "manual", "test", "mcb_open", "mcb_close", "gcb_open", "gcb_close", "paralleling")
)

dse_pack = pack_for_model("DSE7310 MKII")
assert dse_pack and dse_pack["manufacturer"] == "DSE"
assert dse_pack["lifecycle"] == "production"
assert dse_pack["status"] == "production"
assert dse_pack["mapping"]["readOnly"] is True
assert dse_pack["rapid"]["channels"]

# Expansão documental DSE: versões MKI/anteriores com GenComm publicado pela
# própria DSE entram somente para telemetria read-only. Nenhuma herda comandos.
for model in (
    "DSE4210",
    "DSE4220",
    "DSE4510",
    "DSE4520",
    "DSE7210",
    "DSE7220",
    "DSE7310",
    "DSE7320",
    "DSE7410",
    "DSE7420",
    "DSE8610",
    "DSE8620",
    "DSE8810",
):
    item = catalog_for_model(model)
    assert item and item["application"] == "genset", model
    assert item["provisionable"] is True, model
    assert item["onboardingMode"] == "production", model
    assert item["capabilities"]["telemetry"] is True, model
    assert item["validatedTelemetry"] == [], model
    assert not any(
        item["capabilities"].get(name)
        for name in (
            "start", "stop", "off", "auto", "manual", "test",
            "mcb_open", "mcb_close", "gcb_open", "gcb_close", "paralleling",
        )
    ), model

# DSE5210 possui pack legado específico porque seu protocolo GenComm v1.29
# documenta um subconjunto diferente do pack DSE moderno compartilhado.
dse5210 = catalog_for_model("DSE5210")
assert dse5210 and dse5210["application"] == "genset"
assert dse5210["provisionable"] is True
assert dse5210["onboardingMode"] == "production"
assert dse5210["packLifecycle"] == "production"
assert dse5210["capabilities"]["telemetry"] is True
assert dse5210["validatedTelemetry"] == []
for unavailable in (
    "oil_temperature",
    "power_kw",
    "power_factor",
    "engine_load",
    "maintenance_hours",
    "genset_kwh",
):
    assert unavailable not in dse5210["documentedTelemetry"], unavailable
dse5210_pack = pack_for_model("DSE5210")
assert dse5210_pack and dse5210_pack["model"] == "DSE5210"
assert dse5210_pack["mapping"]["readOnly"] is True
assert dse5210_pack["mapping"]["registers"]["controller_mode_raw"]["address"] == 772
assert dse5210_pack["mapping"]["registers"]["battery_voltage"]["address"] == 1029
assert dse5210_pack["mapping"]["registers"]["run_hours"]["address"] == 1798
assert not any(
    dse5210_pack["capabilities"].get(name)
    for name in (
        "start", "stop", "off", "auto", "manual", "test",
        "mcb_open", "mcb_close", "gcb_open", "gcb_close", "paralleling",
    )
)

# Equipamentos DSE com GenComm, mas que não são a controladora primária do
# gerador, não podem aparecer como genset nem herdar o pack compartilhado.
for model, application in (
    ("DSE7560", "ats"),
    ("DSE7570", "sync_lock"),
    ("DSE8660 MKII", "ats"),
    ("DSE8680", "bus_tie"),
):
    item = catalog_for_model(model)
    assert item and item["application"] == application, model
    assert item["provisionable"] is False, model
    assert item["registerable"] is False, model
    assert not item.get("packLifecycle"), model

# Legados sem evidência GenComm específica não são promovidos por semelhança.
for model in (
    "DSE3110",
    "DSE501",
    "DSE5110",
    "DSE710",
    "DSE720",
    "DSE7510",
    "DSE7520",
    "DSE5310",
    "DSE5510",
    "DSE5520",
):
    item = catalog_for_model(model)
    assert item and item["application"] == "genset", model
    assert item["registerable"] is True, model
    assert item["provisionable"] is False, model
    assert item["onboardingMode"] == "registration_open", model
    assert not item.get("packLifecycle"), model

# DSE antigas sem evidência suficiente de caminho GenComm continuam cadastráveis,
# mas o sistema não inventa telemetria nem as promove para provisionamento.
dse501 = catalog_for_model("DSE501")
assert dse501 and dse501["application"] == "genset"
assert dse501["registerable"] is True
assert dse501["provisionable"] is False
assert dse501["onboardingMode"] == "registration_open"
assert not dse501.get("packLifecycle")

# Compatibilidade: geradores legados ganham Asset/Controller/Connection estáveis.
generator = db.create_generator(
    {
        "tag": "GEN001",
        "name": "Gerador 01",
        "customer": "",
        "site": "Site A",
        "controller_type": "COMAP",
        "controller_model": "InteliGen 200",
        "transport": "reverse_tcp",
        "host": "",
        "listen_port": 15001,
        "modbus_unit": 2,
        "rapid_device_num": 200,
        "enabled": True,
    },
    actor="test",
)
assert domain_store.sync_legacy_generators() == 1
snapshot = domain_store.topology_snapshot()
assert snapshot["counts"] == {"assets": 1, "controllers": 1, "connections": 1, "links": 0}
legacy_asset = snapshot["assets"][0]
legacy_controller = legacy_asset["controllers"][0]
legacy_connection = legacy_controller["connections"][0]
assert legacy_asset["legacy_generator_id"] == generator["id"]
assert legacy_asset["kind"] == "genset"
assert legacy_controller["pack_lifecycle"] == "production"
assert legacy_connection["modbus_unit"] == 2

# O espelho continua estruturalmente somente leitura, mas precisa aceitar
# firmware/metadata de inventário para satisfazer readiness e rastreabilidade.
updated_legacy_controller = controller_update(
    legacy_controller["id"],
    ControllerUpdate(firmware="1.8.1.1", metadata={"source": "field-read"}),
    user=user,
)
assert updated_legacy_controller["firmware"] == "1.8.1.1"
assert updated_legacy_controller["metadata"]["source"] == "field-read"
assert domain_store.sync_legacy_generators() == 1
resynced_legacy_controller = domain_store.get_controller(legacy_controller["id"])
assert resynced_legacy_controller["firmware"] == "1.8.1.1"
assert resynced_legacy_controller["metadata"]["source"] == "field-read"

try:
    controller_update(
        legacy_controller["id"],
        ControllerUpdate(enabled=False),
        user=user,
    )
except HTTPException as exc:
    assert exc.status_code == 409
else:
    raise AssertionError("espelho legacy aceitou alteração estrutural via controller_update")

# Espelhos legacy não podem ser apagados pelo domínio v3.
for remover, item_id in (
    (asset_delete, legacy_asset["id"]),
    (controller_delete, legacy_controller["id"]),
    (connection_delete, legacy_connection["id"]),
):
    try:
        remover(item_id, user=user)
    except HTTPException as exc:
        assert exc.status_code == 409
    else:
        raise AssertionError(f"espelho legacy foi removido por {remover.__name__}")

# ATS pode existir como asset próprio sem virar "gerador" e sem obter poderes
# industriais apenas por estar no catálogo.
bundle = domain_bundle.create_equipment_bundle(
    {
        "asset": {"tag": "ATS001", "name": "ATS principal", "kind": "ats", "site": "Site A"},
        "controller": {"model": "DSE335"},
        "connection": {
            "transport": "modbus_tcp_direct",
            "host": "10.10.10.50",
            "listen_port": 502,
            "modbus_unit": 1,
        },
    },
    actor="test",
)
assert bundle["asset"]["kind"] == "ats"
assert bundle["controller"]["manufacturer"] == "DSE"
assert bundle["provisionable"] is False
assert bundle["pack"] is None

# Classificação errada deve falhar fechada.
try:
    domain_bundle.create_equipment_bundle(
        {
            "asset": {"tag": "BESS-ERRADO", "kind": "genset", "site": "Site A"},
            "controller": {"model": "InteliNeo 530 BESS"},
        },
        actor="test",
    )
except ValueError as exc:
    assert "asset kind bess" in str(exc)
else:
    raise AssertionError("bundle aceitou aplicação BESS como genset")

# Sincronização é idempotente: não duplica o legado nem altera o ATS.
assert domain_store.sync_legacy_generators() == 1
snapshot = domain_store.topology_snapshot()
assert snapshot["counts"]["assets"] == 2
assert snapshot["counts"]["controllers"] == 2
assert snapshot["counts"]["connections"] == 2

# Conexões v3 também precisam respeitar identidade industrial e transporte.
probe_asset = domain_store.create_asset(
    {"tag": "PROBE001", "name": "Probe", "kind": "genset", "site": "Lab"},
    actor="test",
)
probe_controller = domain_store.create_controller(
    {"asset_id": probe_asset["id"], "model": "InteliGen 200"},
    actor="test",
)
for invalid_connection in (
    {
        "controller_id": probe_controller["id"],
        "transport": "reverse_tcp",
        "listen_port": 15001,
        "modbus_unit": 2,
    },
    {
        "controller_id": probe_controller["id"],
        "transport": "reverse_tcp",
        "listen_port": 60000,
        "modbus_unit": 3,
    },
    {
        "controller_id": probe_controller["id"],
        "transport": "modbus_tcp_direct",
        "host": "",
        "listen_port": 502,
        "modbus_unit": 1,
    },
    {
        "controller_id": probe_controller["id"],
        "transport": "reverse_tcp",
        "listen_port": 15020,
        "modbus_unit": 3,
        "rapid_device_num": 200,
    },
):
    try:
        domain_store.create_connection(invalid_connection, actor="test")
    except ValueError:
        pass
    else:
        raise AssertionError(f"conexão inválida aceita: {invalid_connection}")
assert domain_store.delete_asset(probe_asset["id"], actor="test") is True

# Lifecycle de remoção v3: nada de cascade implícito nem remoção ativa.
try:
    asset_delete(bundle["asset"]["id"], user=user)
except HTTPException as exc:
    assert exc.status_code == 409
    assert "controladora" in str(exc.detail).lower()
else:
    raise AssertionError("asset com controladora foi removido por cascade")

try:
    connection_delete(bundle["connection"]["id"], user=user)
except HTTPException as exc:
    assert exc.status_code == 409
    assert "desative" in str(exc.detail).lower()
else:
    raise AssertionError("conexão ativa foi removida")

domain_store.update_connection(bundle["connection"]["id"], {"enabled": False}, actor="test")
assert connection_delete(bundle["connection"]["id"], user=user).status_code == 204
assert controller_delete(bundle["controller"]["id"], user=user).status_code == 204

# Vínculos de topologia também precisam de remoção explícita antes do asset.
link = domain_store.create_asset_link(
    bundle["asset"]["id"],
    legacy_asset["id"],
    "feeds",
    {},
    actor="test",
)
try:
    asset_delete(bundle["asset"]["id"], user=user)
except HTTPException as exc:
    assert exc.status_code == 409
    assert "topologia" in str(exc.detail).lower()
else:
    raise AssertionError("asset vinculado na topologia foi removido")
assert asset_link_delete(link["id"], user=user).status_code == 204
assert asset_delete(bundle["asset"]["id"], user=user).status_code == 204

snapshot = domain_store.topology_snapshot()
assert snapshot["counts"] == {"assets": 1, "controllers": 1, "connections": 1, "links": 0}

# O espelho legacy não pode silenciosamente duplicar uma identidade já usada no domínio v3.
conflict_asset = domain_store.create_asset(
    {"tag": "CONFLICT-V3", "name": "Conflict V3", "kind": "genset", "site": "Lab"},
    actor="test",
)
conflict_controller = domain_store.create_controller(
    {"asset_id": conflict_asset["id"], "model": "InteliGen 200"},
    actor="test",
)
domain_store.create_connection(
    {
        "controller_id": conflict_controller["id"],
        "transport": "reverse_tcp",
        "listen_port": 15040,
        "modbus_unit": 7,
        "rapid_device_num": 450,
    },
    actor="test",
)
try:
    db.create_generator(
        {
            "tag": "CONFLICT-LEGACY",
            "name": "Conflict Legacy",
            "customer": "",
            "site": "Lab",
            "controller_type": "COMAP",
            "controller_model": "InteliGen 200",
            "transport": "reverse_tcp",
            "host": "",
            "listen_port": 15040,
            "modbus_unit": 7,
            "rapid_device_num": 450,
            "enabled": True,
        },
        actor="test",
    )
except sqlite3.IntegrityError:
    pass
else:
    raise AssertionError("cadastro legacy aceitou identidade industrial já usada no domínio v3")
assert db.get_generator("CONFLICT-LEGACY") is None


# Modem-first: chegada observada -> aprovação -> cadastro -> vínculo com gerador.
traffic_store.record_bridge_peer(
    15110,
    "10.20.30.40",
    accepted=True,
    reason="admission_connected",
    now=10_000,
)
pending = next(
    item for item in platform_store.list_modem_admissions()
    if item["remotePort"] == 15110
)
assert pending["state"] == "pending"
assert pending["remoteIp"] == "10.20.30.40"

rejected = platform_store.reject_modem_admission(
    15110,
    "não reconhecido",
    actor="test",
)
assert rejected["state"] == "rejected"
reopened = platform_store.reopen_modem_admission(15110, actor="test")
assert reopened and reopened["state"] == "pending"

approved = platform_store.approve_modem_admission(
    15110,
    {
        "name": "MDM-15110",
        "manufacturer": "Teltonika",
        "model": "RUT",
        "serial": "SN-TEST",
        "imei": "000000000000001",
        "sim_phone": "+5500000000000",
        "sim_iccid": "8955000000000000001",
        "carrier": "Teste",
        "apn": "internet",
    },
    actor="test",
)
assert approved["state"] == "approved"
modem_id = approved["fieldDeviceId"]
modem = next(
    item for item in platform_store.list_field_devices("modem")
    if item["id"] == modem_id
)
assert modem["listen_port"] == 15110
assert modem["sim_phone"] == "+5500000000000"
assert modem["linked_generator_ids"] == []

generator = db.create_generator(
    {
        "tag": "MODEM-FIRST-01",
        "name": "Modem First",
        "customer": "",
        "site": "Lab",
        "controller_type": "COMAP",
        "controller_model": "InteliGen 200",
        "transport": "reverse_tcp",
        "host": "",
        "listen_port": 15110,
        "modbus_unit": 1,
        "rapid_device_num": None,
        "enabled": True,
    },
    actor="test",
)
assert platform_store.require_approved_modem(modem_id, 15110)["id"] == modem_id
platform_store.link_modem_to_generator(modem_id, generator["id"], actor="test")
modem = next(
    item for item in platform_store.list_field_devices("modem")
    if item["id"] == modem_id
)
assert modem["linked_generator_ids"] == [generator["id"]]

try:
    platform_store.delete_field_device(modem_id, actor="test")
except ValueError as exc:
    assert "vinculado" in str(exc).lower()
else:
    raise AssertionError("modem vinculado foi excluído")

print("RC Geradores domain v3 smoke: OK")
tmp.cleanup()

# RCG-06 B02/A08: sync de assets tolerante e tag de gerador x asset.
# Processo próprio: o teste isola banco e ambiente no import.
asset_sync = subprocess.run(
    [sys.executable, str(Path(__file__).resolve().parent / "asset_sync_resilience.py")],
    cwd=Path(__file__).resolve().parents[1],
    env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    text=True,
    timeout=300,
    check=False,
)
assert asset_sync.returncode == 0, asset_sync.stdout
print("Sync de assets tolerante (RCG-06 B02/A08): OK")

# RCG-06 B02/A08 (rotas): 409 para tag de asset alheio e boot com conflito no banco.
tag_guard = subprocess.run(
    [sys.executable, str(Path(__file__).resolve().parent / "generator_tag_guard.py")],
    cwd=Path(__file__).resolve().parents[1],
    env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1])},
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    text=True,
    timeout=300,
    check=False,
)
assert tag_guard.returncode == 0, tag_guard.stdout
print("Tag de gerador x asset nas rotas (RCG-06 B02/A08): OK")

# RCG-06 FAB-0071: IB-COM sem busy-loop (parser linear, teto por página, backoff).
ibcom_cpu = subprocess.run(
    [sys.executable, str(Path(__file__).resolve().parent / "ibcom_cpu_idle.py")],
    cwd=Path(__file__).resolve().parents[1],
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    text=True,
    timeout=240,
    check=False,
)
assert ibcom_cpu.returncode == 0, ibcom_cpu.stdout
print("IB-COM sem busy-loop com página truncada/timeout (RCG-06 FAB-0071): OK")

# FAB-0109 M9 (Q01 rev 74): reversão de gerador com compare-and-swap (processo separado).
import subprocess as _fab0109_cas_subprocess  # noqa: E402
import sys as _fab0109_cas_sys  # noqa: E402
from pathlib import Path as _Fab0109CasPath  # noqa: E402

_fab0109_cas = _fab0109_cas_subprocess.run(
    [_fab0109_cas_sys.executable, str(_Fab0109CasPath(__file__).resolve().parent / "db_generator_cas.py")],
    cwd=_Fab0109CasPath(__file__).resolve().parents[1], stdout=_fab0109_cas_subprocess.PIPE,
    stderr=_fab0109_cas_subprocess.STDOUT, text=True, timeout=120, check=False,
)
assert _fab0109_cas.returncode == 0, _fab0109_cas.stdout
print("Reversão de gerador com compare-and-swap (FAB-0109 M9): OK")

# RCG-09 CR-03 (Q01 rev 116/119): framing misto como invariante do banco (processo separado).
_rcg09_cr03_db = _fab0109_cas_subprocess.run(
    [_fab0109_cas_sys.executable, str(_Fab0109CasPath(__file__).resolve().parent / "rcg09_cr03_db_write_guard.py")],
    cwd=_Fab0109CasPath(__file__).resolve().parents[1], stdout=_fab0109_cas_subprocess.PIPE,
    stderr=_fab0109_cas_subprocess.STDOUT, text=True, timeout=300, check=False,
)
assert _rcg09_cr03_db.returncode == 0, _rcg09_cr03_db.stdout
print("Framing misto como invariante do banco, na transação (RCG-09 CR-03): OK")
