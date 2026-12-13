import asyncio
import sqlite3
import os
import tempfile
from pathlib import Path

from fastapi import HTTPException

tmp = tempfile.TemporaryDirectory(prefix="rc-reconfigure-transaction-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "reconfigure.db")

from app import db, domain_routes, domain_store  # noqa: E402

db.init_db()
domain_store.init_domain_db()
generator = db.create_generator(
    {
        "tag": "GEN901",
        "name": "Teste transação",
        "site": "Bancada",
        "controller_type": "COMAP",
        "controller_model": "InteliGen 200",
        "transport": "reverse_tcp",
        "host": "",
        "listen_port": 15004,
        "modbus_unit": 4,
        "rapid_device_num": 901,
        "enabled": True,
    }
)
# CAD-13-DB: mesmo uma chamada direta à persistência não pode contornar
# o fluxo industrial privilegiado de ativação/desativação.
try:
    db.update_generator(generator["id"], {"enabled": False}, actor="test")
except sqlite3.IntegrityError:
    pass
else:
    raise AssertionError("update_generator permitiu alterar enabled fora do lifecycle")
assert db.get_generator(generator["id"])["enabled"] is True

user = {"email": "admin@test", "role": "administrador"}
state = {"active": True, "provisions": 0}


def active_binding(_generator_id):
    return {"generator_id": generator["id"]} if state["active"] else None


async def deprovision(_generator_id):
    state["active"] = False
    return {"ok": True, "historyPreserved": True}


async def provision(_generator_id, operation):
    assert operation == "provision"
    state["provisions"] += 1
    state["active"] = True
    return {"ok": True}


domain_routes._active_binding = active_binding
domain_routes._privileged_deprovision = deprovision
domain_routes._privileged_operation = provision

payload = domain_routes.GeneratorReconfigureRequest(
    transport="reverse_tcp",
    ip="",
    listenPort=15006,
    modbusUnit=10,
    confirmation="RECONFIGURAR GEN901",
)
result = asyncio.run(domain_routes._execute_generator_reconfigure(generator["id"], payload, user))
assert result["ok"] is True and result["reprovisioned"] is True
current = db.get_generator(generator["id"])
assert current["listen_port"] == 15006 and current["modbus_unit"] == 10


async def fail_then_restore(_generator_id, operation):
    state["provisions"] += 1
    if state["provisions"] == 2:
        raise RuntimeError("falha simulada na configuração nova")
    state["active"] = True
    return {"ok": True}


domain_routes._privileged_operation = fail_then_restore
payload = domain_routes.GeneratorReconfigureRequest(
    transport="reverse_tcp",
    ip="",
    listenPort=15007,
    modbusUnit=11,
    confirmation="RECONFIGURAR GEN901",
)
try:
    asyncio.run(domain_routes._execute_generator_reconfigure(generator["id"], payload, user))
except HTTPException as exc:
    assert exc.status_code == 502
    assert "anterior restaurada" in exc.detail
else:
    raise AssertionError("falha de reprovisionamento não foi propagada")

restored = db.get_generator(generator["id"])
assert restored["listen_port"] == 15006 and restored["modbus_unit"] == 10
assert state["active"] is True


# FAB-0097 R3: reconciliação de Device órfão (caso G-169), em processo e Rapid simulado isolados.
import subprocess as _subprocess  # noqa: E402
import sys as _sys  # noqa: E402

_env = {k: v for k, v in os.environ.items() if not k.startswith("RC_")}
_env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
_r3 = _subprocess.run(
    [_sys.executable, str(Path(__file__).resolve().parent / "rapid_orphan_device_reconcile.py")],
    cwd=Path(__file__).resolve().parents[1], env=_env, stdout=_subprocess.PIPE,
    stderr=_subprocess.STDOUT, text=True, timeout=600, check=False,
)
assert _r3.returncode == 0, _r3.stdout
print("Reconciliação de Device órfão (FAB-0097 R3): OK")
print("RC Geradores transação de reconfiguração: OK")

# FAB-0110: CLI root "generator remap" pela mesma fila/execução da API (processo separado).
import subprocess as _fab0110_subprocess  # noqa: E402
import sys as _fab0110_sys  # noqa: E402

_fab0110 = _fab0110_subprocess.run(
    [_fab0110_sys.executable, str(Path(__file__).resolve().parent / "cli_generator_remap.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_fab0110_subprocess.PIPE,
    stderr=_fab0110_subprocess.STDOUT, text=True, timeout=300, check=False,
)
assert _fab0110.returncode == 0, _fab0110.stdout
print("CLI generator remap e --revert (FAB-0110): OK")

# FAB-0115 (1): lifecycle nunca termina succeeded sem todos os passos (processo separado).
_fab0115 = _fab0110_subprocess.run(
    [_fab0110_sys.executable, str(Path(__file__).resolve().parent / "lifecycle_no_false_success.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_fab0110_subprocess.PIPE,
    stderr=_fab0110_subprocess.STDOUT, text=True, timeout=300, check=False,
)
assert _fab0115.returncode == 0, _fab0115.stdout
print("Lifecycle sem sucesso falso (FAB-0115): OK")

# RCG-09 CR-06: prazo do cliente de provisão cobre o pior caso do serviço (processo separado).
_cr06 = _fab0110_subprocess.run(
    [_fab0110_sys.executable, str(Path(__file__).resolve().parent / "rcg09_cr06_provision_grace.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_fab0110_subprocess.PIPE,
    stderr=_fab0110_subprocess.STDOUT, text=True, timeout=600, check=False,
)
assert _cr06.returncode == 0, _cr06.stdout
print("Prazo do cliente de provisão cobre o serviço (RCG-09 CR-06): OK")
