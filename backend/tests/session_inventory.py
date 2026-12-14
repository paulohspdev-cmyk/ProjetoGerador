import json
import os
import tempfile
from pathlib import Path

# O teste precisa isolar DB e bindings antes de importar app.config.
tmp = tempfile.TemporaryDirectory(prefix="rc-session-inventory-")
data_dir = Path(tmp.name)
bindings = data_dir / "bindings.json"
bindings.write_text("[]", encoding="utf-8")
os.environ["RC_DATA_DIR"] = str(data_dir)
os.environ["RC_DB_FILE"] = str(data_dir / "test.db")
os.environ["RC_BRIDGE_STATUS_FILE"] = str(data_dir / "bridge-status.json")
os.environ["RC_RAPID_BINDINGS"] = str(bindings)
os.environ["RC_ENABLE_IG200_CONTROL"] = "0"

from fastapi.testclient import TestClient  # noqa: E402

from app import db  # noqa: E402
from app.auth import hash_password  # noqa: E402
from app.main import app  # noqa: E402


def expect(response, code):
    if response.status_code != code:
        raise AssertionError(
            f"esperado HTTP {code}, recebido {response.status_code}: {response.text}"
        )
    return response


db.init_db()
admin, created = db.bootstrap_admin(
    "Administrador Teste",
    "admin@test.local",
    hash_password("Teste-Seguro-123"),
)
assert created and admin["role"] == "administrador"

expected_tags = []
for index in range(1, 6):
    tag = f"GEN{index:03d}"
    expected_tags.append(tag)
    db.create_generator(
        {
            "tag": tag,
            "name": f"Gerador {index}",
            "site": "Unidade Teste",
            "controller_type": "COMAP",
            "controller_model": "InteliGen 200",
            "transport": "reverse_tcp",
            "listen_port": 15000 + index,
            "modbus_unit": index,
            "rapid_device_num": 199 + index,
            "enabled": True,
        },
        actor="test",
    )

with TestClient(app) as client:
    # A aplicação deve exigir sessão antes de expor inventário.
    expect(client.get("/api/generators"), 401)

    expect(
        client.post(
            "/api/auth/login",
            json={"email": "admin@test.local", "password": "Teste-Seguro-123"},
        ),
        200,
    )
    expect(client.get("/api/auth/me"), 200)

    payload = expect(client.get("/api/generators"), 200).json()
    assert isinstance(payload, list), payload
    assert len(payload) == 5, json.dumps(payload, ensure_ascii=False, indent=2)
    assert [item["tag"] for item in payload] == expected_tags
    assert all(item["id"] for item in payload)
    assert all(item["site"] == "Unidade Teste" for item in payload)
    # Sem binding real, o inventário continua visível e apenas a telemetria degrada.
    assert all(item["status"] == "offline" for item in payload)
    assert all(item["lastError"] == "Controladora com perfil de produção, sem vínculo no motor de telemetria" for item in payload)

    # Também cobre uma superfície global usada logo após o login.
    bootstrap = expect(client.get("/api/ops/bootstrap"), 200).json()
    for key in ("clients", "sites", "workOrders", "agenda", "rules", "reports", "webhooks"):
        assert key in bootstrap, key

# FAB-0106 (auditoria FAB-0105): contrato de admissão de modem estava fora do CI.
import subprocess as _subprocess  # noqa: E402
import sys as _sys  # noqa: E402

_admission = _subprocess.run(
    [_sys.executable, str(Path(__file__).resolve().parent / "modem_admission_contract.py")],
    cwd=Path(__file__).resolve().parents[1],
    env={k: v for k, v in os.environ.items() if not k.startswith("RC_")},
    stdout=_subprocess.PIPE, stderr=_subprocess.STDOUT, text=True, timeout=180, check=False,
)
assert _admission.returncode == 0, _admission.stdout
print("Contrato de admissão de modem (FAB-0106): OK")

print("RC Geradores sessão + inventário: OK")
tmp.cleanup()

# FAB-0109 M8: bloqueio de login sem corrida; contadores por par, conta e IP (processo separado).
import subprocess as _fab0109_subprocess  # noqa: E402
import sys as _fab0109_sys  # noqa: E402
from pathlib import Path as _Fab0109Path  # noqa: E402

_fab0109 = _fab0109_subprocess.run(
    [_fab0109_sys.executable, str(_Fab0109Path(__file__).resolve().parent / "login_reserve_race.py")],
    cwd=_Fab0109Path(__file__).resolve().parents[1], stdout=_fab0109_subprocess.PIPE,
    stderr=_fab0109_subprocess.STDOUT, text=True, timeout=300, check=False,
)
assert _fab0109.returncode == 0, _fab0109.stdout
print("Bloqueio de login sem corrida (FAB-0109 M8): OK")

# RCG-08 F11-01: URL de webhook (token no caminho) não chega ao perfil visualização (processo separado).
import subprocess as _f11_subprocess  # noqa: E402
import sys as _f11_sys  # noqa: E402
from pathlib import Path as _F11Path  # noqa: E402

_f11_hook = _f11_subprocess.run(
    [_f11_sys.executable, str(_F11Path(__file__).resolve().parent / "webhook_url_not_exposed.py")],
    cwd=_F11Path(__file__).resolve().parents[1], stdout=_f11_subprocess.PIPE,
    stderr=_f11_subprocess.STDOUT, text=True, timeout=300, check=False,
)
assert _f11_hook.returncode == 0, _f11_hook.stdout
print("URL de webhook protegida para visualização (RCG-08 F11-01): OK")
