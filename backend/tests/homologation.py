import json
import os
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-homologation-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "test.db")
os.environ["RC_RAPID_BINDINGS"] = str(Path(tmp.name) / "bindings.json")

from app import db, domain_store  # noqa: E402
from app.controller_library import pack_for_model  # noqa: E402
from app.homologation import action_readiness, evidence_template, promotion_proposal, validate_evidence  # noqa: E402

db.init_db()

gen = db.create_generator(
    {
        "tag": "HOMO-IG200",
        "name": "Homologation IG200",
        "customer": "LAB",
        "site": "LAB",
        "controller_type": "COMAP",
        "controller_model": "InteliGen 200",
        "transport": "reverse_tcp",
        "listen_port": 15990,
        "modbus_unit": 7,
        "rapid_device_num": 490,
        "enabled": True,
    }
)
domain_store.sync_legacy_generators()
asset = next(a for a in domain_store.list_assets() if a.get("legacy_generator_id") == gen["id"])
controller = domain_store.list_controllers(asset["id"])[0]
domain_store.update_controller(controller["id"], {"firmware": "1.8.1.1"}, actor="test")

Path(os.environ["RC_RAPID_BINDINGS"]).write_text(
    json.dumps(
        [
            {
                "generator_id": gen["id"],
                "controller_type": "COMAP",
                "controller_model": "InteliGen 200",
                "transport": "reverse_tcp",
                "listen_port": 15990,
                "modbus_unit": 7,
                "rapid_line_num": 190,
                "rapid_device_num": 490,
                "status": "field_validated",
            }
        ]
    )
)

start = action_readiness(gen, "start")
assert start["status"] == "production_ready", start
assert start["gates"]["capabilityEnabled"] is True
assert start["gates"]["commandContractPresent"] is True
assert start["gates"]["firmwareApproved"] is True

off = action_readiness(gen, "off")
assert off["status"] == "action_field_validation_required", off
assert off["candidate"]["documented"] is True
assert off["gates"]["capabilityEnabled"] is False
assert off["gates"]["commandContractPresent"] is False

gcb = action_readiness(gen, "gcb_close")
assert gcb["status"] == "action_field_validation_required", gcb
assert gcb["candidate"]["documented"] is True
assert gcb["gates"]["capabilityEnabled"] is False
assert gcb["gates"]["commandContractPresent"] is False

template = evidence_template(gen, "gcb_close")
assert template["action"] == "gcb_close"
assert template["firmware"] == "1.8.1.1"
assert validate_evidence(template)

template.update(
    {
        "executedAt": "2026-09-28T15:00:00-03:00",
        "operator": "field-technician",
        "witness": "commissioning-witness",
        "physicalIsolationConfirmed": True,
        "emergencyStopAvailable": True,
        "controllerResponse": {"return": "0x000011F0"},
        "feedbackObserved": {"gcb_closed": True},
        "result": {
            "accepted": True,
            "feedbackConfirmed": True,
            "safeFinalStateConfirmed": True,
        },
    }
)
assert validate_evidence(template) == []
proposal = promotion_proposal(template)
assert proposal["proposedChanges"]["capabilities.gcb_close"] is True
assert "1.8.1.1" in proposal["proposedChanges"]["firmware.tested"]

pack = pack_for_model("InteliGen 200")
assert pack["capabilities"]["gcb_close"] is False
assert "1.8.1.1" in (pack.get("firmware") or {}).get("tested", [])



dse_evidence = {
    "schema": 1,
    "tag": "DSE-FIELD-TEST",
    "generatorId": "evidence-only",
    "controllerModel": "DSE4520 MKII",
    "firmware": "DSE-FW-EXAMPLE",
    "action": "start",
    "candidate": {"documented": True},
    "executedAt": "2026-09-28T15:00:00-03:00",
    "operator": "field-technician",
    "witness": "commissioning-witness",
    "physicalIsolationConfirmed": True,
    "emergencyStopAvailable": True,
    "preconditionsObserved": {"control_availability": True},
    "controllerResponse": {"accepted": True},
    "feedbackObserved": {"rpm": 1500},
    "result": {
        "accepted": True,
        "feedbackConfirmed": True,
        "safeFinalStateConfirmed": True,
    },
    "notes": "synthetic unit-test evidence only",
}
dse_proposal = promotion_proposal(dse_evidence)
assert dse_proposal["requiresModelSpecificPack"] is True
assert dse_proposal["packId"] == "dse/dse-gencomm-v1"
assert dse_proposal["proposedChanges"]["createModelSpecificProductionPackFor"] == "DSE4520 MKII"

print("Homologation evidence gates: OK")

# RCG-06 FAB-0071: alarmes com preservação por gerador e commit_guard (store).
import subprocess  # noqa: E402
import sys  # noqa: E402

alarms_fence = subprocess.run(
    [sys.executable, str(Path(__file__).resolve().parent / "alarms_store_fence.py")],
    cwd=Path(__file__).resolve().parents[1],
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    text=True,
    timeout=180,
    check=False,
)
assert alarms_fence.returncode == 0, alarms_fence.stdout
print("Alarmes: preservação por gerador e commit_guard (RCG-06 FAB-0071): OK")

# RCG-07 FAB-0089 (Q01 B5 / E01 N21): regra única de homologação de comando no pack.
command_rule = subprocess.run(
    [sys.executable, str(Path(__file__).resolve().parent / "command_homologation_rule.py")],
    cwd=Path(__file__).resolve().parents[1],
    stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT,
    text=True,
    timeout=180,
    check=False,
)
assert command_rule.returncode == 0, command_rule.stdout
print("Regra única de homologação de comando no pack (RCG-07 FAB-0089): OK")

# RCG-07 Setor 4 (5) / N02: pack_for_model em cache (processo separado).
import subprocess as _pc_subprocess  # noqa: E402
import sys as _pc_sys  # noqa: E402
from pathlib import Path as _PcPath  # noqa: E402

_pc = _pc_subprocess.run(
    [_pc_sys.executable, str(_PcPath(__file__).resolve().parent / "pack_cache.py")],
    cwd=_PcPath(__file__).resolve().parents[1], stdout=_pc_subprocess.PIPE,
    stderr=_pc_subprocess.STDOUT, text=True, timeout=180, check=False,
)
assert _pc.returncode == 0, _pc.stdout
print("pack_for_model em cache (RCG-07 Setor 4.5 / N02): OK")

# FAB-0109 M16: prazos float do ambiente em rapid.py validados (processo separado).
import subprocess as _fab0109_subprocess  # noqa: E402
import sys as _fab0109_sys  # noqa: E402
from pathlib import Path as _Fab0109Path  # noqa: E402

_fab0109 = _fab0109_subprocess.run(
    [_fab0109_sys.executable, str(_Fab0109Path(__file__).resolve().parent / "rapid_env_floats.py")],
    cwd=_Fab0109Path(__file__).resolve().parents[1], stdout=_fab0109_subprocess.PIPE,
    stderr=_fab0109_subprocess.STDOUT, text=True, timeout=600, check=False,
)
assert _fab0109.returncode == 0, _fab0109.stdout
print("Prazos float de rapid.py validados (FAB-0109 M16): OK")

# RCG-08 F10-01: respostas GET grandes comprimidas; POST com segredo nunca (processo separado).
import subprocess as _f10_subprocess  # noqa: E402
import sys as _f10_sys  # noqa: E402

_f10_gzip = _f10_subprocess.run(
    [_f10_sys.executable, str(Path(__file__).resolve().parent / "api_gzip_get_only.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_f10_subprocess.PIPE,
    stderr=_f10_subprocess.STDOUT, text=True, timeout=300, check=False,
)
assert _f10_gzip.returncode == 0, _f10_gzip.stdout
print("Compressão GET da API (RCG-08 F10-01): OK")

# RCG-09 CR-02: operação de ciclo de vida ativa por gerador (processo separado).
_cr02_db = _f10_subprocess.run(
    [_f10_sys.executable, str(Path(__file__).resolve().parent / "rcg09_cr02_active_operation.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_f10_subprocess.PIPE,
    stderr=_f10_subprocess.STDOUT, text=True, timeout=300, check=False,
)
assert _cr02_db.returncode == 0, _cr02_db.stdout
print("Operação de ciclo de vida ativa por gerador (RCG-09 CR-02): OK")

# AMF 9 tem mapa próprio e nenhum executor de comandos.
amf9 = pack_for_model("InteliLite 4 AMF 9 (G-246)")
assert amf9["lifecycle"] == "production" and amf9["commands"] == {}
_f10_subprocess.run(
    [_f10_sys.executable, str(Path(__file__).with_name("g246_amf9.py"))],
    check=True, timeout=60,
)

# IG4 200: extensão documental, sem promover canais a validados em campo.
_f10_subprocess.run(
    [_f10_sys.executable, str(Path(__file__).with_name("ig4_extended_telemetry.py"))],
    check=True, timeout=60,
)
