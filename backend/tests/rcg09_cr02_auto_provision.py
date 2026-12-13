"""RCG-09 CR-02: o cadastro enfileira a provisão no backend, e provisionar é idempotente.

Antes, POST /api/generators só gravava o cadastro; a provisão dependia de o navegador ficar
no modal e completar um segundo POST. Agora:
1. pack production + transporte homologado: o POST já devolve provisionOperation (na fila);
2. pack não production (LAB): nenhuma operação; provisionRefusal explica;
3. pedir provisão com uma já ativa devolve a MESMA operação (sem 409, sem duplicar);
4. /lifecycle informa provisionRefusal ("" quando o pack permite);
5. serial: parâmetros vêm depois do cadastro, então nada é enfileirado ao salvar.
"""
import os
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-rcg09-cr02-")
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

from app import db, platform_store  # noqa: E402
from app.auth import hash_password  # noqa: E402
from app.main import app  # noqa: E402

db.init_db()
db.bootstrap_admin("Admin", "admin@test.local", hash_password("Teste-Seguro-123"))

with TestClient(app) as client:
    assert client.post(
        "/api/auth/login", json={"email": "admin@test.local", "password": "Teste-Seguro-123"}
    ).status_code == 200
    for port in (15301, 15302):
        assert client.post(
            "/api/field-devices",
            json={
                "kind": "modem",
                "name": f"MDM-CR02-{port}",
                "status": "approved_unlinked",
                "metadata": {"admissionPort": port, "admissionIp": "10.0.0.30"},
            },
        ).status_code == 201

    # 1) pack production: a provisão já sai do cadastro
    prod = client.post(
        "/api/generators",
        json={"tag": "G-921", "site": "T", "controller": "InteliGen 200",
              "transport": "reverse_tcp", "listenPort": 15301, "modbusUnit": 1},
    )
    assert prod.status_code == 201, prod.text
    body = prod.json()
    op = body.get("provisionOperation")
    assert op and op.get("operationId") and op.get("status") == "queued", body.get("provisionOperation")
    assert body.get("provisionRefusal") == "", body.get("provisionRefusal")
    stored = platform_store.get_lifecycle_operation(op["operationId"], body["id"])
    assert stored and stored["kind"] == "provision", stored
    print("1) pack production: POST devolve a provisão já enfileirada no backend: OK")

    # 2) pack LAB: nada enfileirado, motivo explícito
    lab = client.post(
        "/api/generators",
        json={"tag": "G-922", "site": "T", "controller": "AMF 25",
              "transport": "reverse_tcp", "listenPort": 15302, "modbusUnit": 1},
    )
    assert lab.status_code == 201, lab.text
    lab_body = lab.json()
    assert lab_body.get("provisionOperation") is None, lab_body.get("provisionOperation")
    assert "production" in (lab_body.get("provisionRefusal") or ""), lab_body.get("provisionRefusal")
    assert platform_store.get_active_lifecycle_operation(lab_body["id"]) is None
    print("2) pack LAB: nenhuma operação; provisionRefusal explica: OK")

    # 3) provisão idempotente: devolve a operação ativa, sem 409 e sem duplicar
    again = client.post(
        f"/api/generators/{body['id']}/provision",
        json={"confirmation": "PROVISION", "operationId": "op-cr02-retry"},
    )
    assert again.status_code == 202, (again.status_code, again.text)
    assert again.json()["operationId"] == op["operationId"], again.json()
    assert platform_store.get_lifecycle_operation("op-cr02-retry") is None
    print("3) provisão com outra já ativa devolve a mesma operação (sem 409, sem duplicar): OK")

    # 4) /lifecycle informa se o pack permite provisionar
    assert client.get(f"/api/generators/{body['id']}/lifecycle").json()["provisionRefusal"] == ""
    assert "production" in client.get(f"/api/generators/{lab_body['id']}/lifecycle").json()["provisionRefusal"]
    print("4) /lifecycle informa provisionRefusal: OK")

    # 5) serial: os parâmetros vêm depois do cadastro; nada é enfileirado ao salvar
    serial = client.post(
        "/api/generators",
        json={"tag": "G-923", "site": "T", "controller": "DSE5210",
              "transport": "modbus_rtu_serial", "ip": "/dev/ttyUSB9", "modbusUnit": 3},
    )
    assert serial.status_code == 201, serial.text
    assert serial.json().get("provisionOperation") is None
    assert platform_store.get_active_lifecycle_operation(serial.json()["id"]) is None
    print("5) serial: nenhuma provisão automática antes dos parâmetros: OK")

print("RCG-09 CR-02 provisão pelo backend e idempotente: OK")
