"""RCG-09 CR-01: o cadastro não grava rapid_device_num sem binding (deadlock do G-169).

rapid_device_num tem dois papéis no backend: número pedido ao provisionador e marca de
"provisionado". Gravado pelo cadastro (POST/PATCH) sem binding, o lifecycle bloqueava com 409
provision, reconfigure e retire. Agora o número é só do provisionador:
1. POST /api/generators com rapidDeviceNum -> 422 explícito, nenhum registro gravado;
2. POST sem rapidDeviceNum -> 201, lifecycle consistente e provisão sem 409;
3. PATCH com rapidDeviceNum em gerador não provisionado -> 422, banco intocado;
4. o provisionador (db, actor rapid-provisioner) continua gravando o número.
"""
import os
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-rcg09-cr01-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "test.db")
scada_root = Path(tmp.name) / "scada"
for rel in ("BaseDAT", "Config", "ScadaComm/Config"):
    (scada_root / rel).mkdir(parents=True, exist_ok=True)
os.environ["RC_RAPID_SCADA_ROOT"] = str(scada_root)
os.environ["RC_RAPID_BINDINGS"] = str(Path(tmp.name) / "rapid-bindings.json")
os.environ["RC_BRIDGE_STATUS_FILE"] = str(Path(tmp.name) / "bridge-status.json")
os.environ["RC_RAPID_CONTROL_SOCKET"] = str(Path(tmp.name) / "control.sock")
os.environ["RC_PROVISION_SOCKET"] = str(Path(tmp.name) / "provision.sock")
(Path(tmp.name) / "rapid-archive").mkdir()
os.environ["RC_RAPID_ARCHIVE_DIR"] = str(Path(tmp.name) / "rapid-archive")
os.environ["RC_ENABLE_IG200_CONTROL"] = "0"
os.environ["RC_IBCOM_WEB_STATUS_FILE"] = str(Path(tmp.name) / "ibcom-web-status.json")

from fastapi.testclient import TestClient  # noqa: E402

from app import db  # noqa: E402
from app.auth import hash_password  # noqa: E402
from app.domain_routes import _assert_industrial_state_consistent  # noqa: E402
from app.main import app  # noqa: E402

db.init_db()
db.bootstrap_admin("Admin", "admin@test.local", hash_password("Teste-Seguro-123"))

with TestClient(app) as client:
    login = client.post(
        "/api/auth/login", json={"email": "admin@test.local", "password": "Teste-Seguro-123"}
    )
    assert login.status_code == 200, login.text
    for port in (15201, 15202):
        response = client.post(
            "/api/field-devices",
            json={
                "kind": "modem",
                "name": f"MDM-CR01-{port}",
                "status": "approved_unlinked",
                "metadata": {"admissionPort": port, "admissionIp": "10.0.0.20"},
            },
        )
        assert response.status_code == 201, response.text

    base = {
        "site": "Teste",
        "controller": "ComAp InteliGen 200",
        "transport": "reverse_tcp",
        "modbusUnit": 1,
    }

    # 1) número de telemetria no cadastro: recusa explícita, nada gravado
    refused = client.post(
        "/api/generators",
        json={**base, "tag": "G-901", "listenPort": 15201, "rapidDeviceNum": 224},
    )
    assert refused.status_code == 422, (refused.status_code, refused.text)
    assert "provisionamento" in refused.text.lower(), refused.text
    assert not [g for g in db.list_generators() if g["tag"] == "G-901"], "registro órfão gravado"
    print("1) POST com rapidDeviceNum -> 422 explícito, nenhum registro: OK")

    # 2) cadastro normal: lifecycle consistente, provisão não trava
    created = client.post("/api/generators", json={**base, "tag": "G-902", "listenPort": 15202})
    assert created.status_code == 201, created.text
    gen = created.json()
    assert not gen.get("rapidDeviceNum"), gen
    lifecycle = client.get(f"/api/generators/{gen['id']}/lifecycle")
    assert lifecycle.status_code == 200, lifecycle.text
    body = lifecycle.json()
    assert body["industrialStateConsistent"] is True, body
    assert body["canDeleteSafely"] is True, body
    _assert_industrial_state_consistent(db.get_generator(gen["id"]), None)
    queued = client.post(
        f"/api/generators/{gen['id']}/provision",
        json={"confirmation": "PROVISION", "operationId": "op-cr01-0001"},
    )
    assert queued.status_code == 202, (queued.status_code, queued.text)
    print("2) POST sem número -> 201, lifecycle consistente, provisão enfileirada sem 409: OK")

    # 3) PATCH também não grava o número em gerador não provisionado
    patched = client.patch(f"/api/generators/{gen['id']}", json={"rapidDeviceNum": 225})
    assert patched.status_code == 422, (patched.status_code, patched.text)
    assert db.get_generator(gen["id"]).get("rapid_device_num") in (None, 0)
    print("3) PATCH com rapidDeviceNum -> 422, banco intocado: OK")

    # 4) o provisionador continua dono do número
    db.update_generator(gen["id"], {"rapid_device_num": 230}, actor="rapid-provisioner")
    assert int(db.get_generator(gen["id"])["rapid_device_num"]) == 230
    print("4) provisionador grava o número pelo caminho dele: OK")

print("RCG-09 CR-01 rapid_device_num só pelo provisionador: OK")
