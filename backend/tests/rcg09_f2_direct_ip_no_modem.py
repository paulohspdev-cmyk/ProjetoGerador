"""RCG-09 Fase 2: "POR IP" (modbus_tcp_direct, MikroTik/VPN) não exige modem aprovado.

O provisionador usa só host e porta para IP direto (TcpClient do Rapid), sem modem nem bridge;
exigir modem aprovado era bloqueio artificial do cadastro (Fase 1, 3.1). Continua:
- modemId informado em IP direto é validado (aprovado) e vinculado;
- "POR PORTA" (reverse_tcp) continua exigindo modem aprovado na porta;
- gateway Ethernet (rtu_over_tcp, oculto no formulário) mantém a exigência.
"""
import os
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-rcg09-f2-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "test.db")
os.environ["RC_RAPID_BINDINGS"] = str(Path(tmp.name) / "rapid-bindings.json")
os.environ["RC_PROVISION_SOCKET"] = str(Path(tmp.name) / "provision.sock")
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

    def create(tag, transport, **extra):
        return client.post("/api/generators", json={
            "tag": tag, "site": "T", "controller": "InteliGen NT BaseBox",
            "transport": transport, "modbusUnit": 1, **extra})

    # 1) IP direto sem modem: 201
    ok = create("G-941", "modbus_tcp_direct", ip="10.8.0.41", listenPort=502)
    assert ok.status_code == 201, (ok.status_code, ok.text)
    assert ok.json()["transport"] == "modbus_tcp_direct" and ok.json()["ip"] == "10.8.0.41"
    print("1) POR IP sem modem aprovado: 201: OK")

    # 2) IP direto com modem não aprovado: recusado; com aprovado: vinculado
    pending = client.post("/api/field-devices", json={
        "kind": "modem", "name": "MDM-F2-PEND", "status": "pending_approval",
        "metadata": {"admissionPort": 502, "admissionIp": "10.8.0.42"}})
    assert pending.status_code == 201, pending.text
    bad = create("G-942", "modbus_tcp_direct", ip="10.8.0.42", listenPort=502, modemId=pending.json()["id"])
    assert bad.status_code == 409, (bad.status_code, bad.text)
    approved = client.post("/api/field-devices", json={
        "kind": "modem", "name": "MDM-F2-OK", "status": "approved_unlinked",
        "metadata": {"admissionPort": 502, "admissionIp": "10.8.0.43"}})
    linked = create("G-943", "modbus_tcp_direct", ip="10.8.0.43", listenPort=502, modemId=approved.json()["id"])
    assert linked.status_code == 201, linked.text
    modem = platform_store.require_approved_inventory_modem(approved.json()["id"])
    assert modem.get("generator_id") == linked.json()["id"] or modem.get("status") == "approved_linked", modem
    print("2) POR IP com modem: não aprovado recusado; aprovado vinculado: OK")

    # 3) POR PORTA e gateway continuam exigindo modem aprovado
    rev = client.post("/api/generators", json={
        "tag": "G-944", "site": "T", "controller": "InteliGen 200", "transport": "reverse_tcp",
        "listenPort": 15901, "modbusUnit": 1})
    assert rev.status_code == 409, (rev.status_code, rev.text)
    gw = client.post("/api/generators", json={
        "tag": "G-945", "site": "T", "controller": "DSE5210", "transport": "rtu_over_tcp",
        "ip": "10.8.0.45", "listenPort": 502, "modbusUnit": 1})
    assert gw.status_code == 409, (gw.status_code, gw.text)
    print("3) POR PORTA e gateway Ethernet continuam exigindo modem aprovado: OK")
print("RCG-09 Fase 2 POR IP sem modem: OK")
