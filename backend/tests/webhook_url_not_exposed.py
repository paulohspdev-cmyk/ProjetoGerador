"""RCG-08 F11-01: a URL de webhook (que pode trazer token no caminho, como em Slack/Teams) não chega
ao perfil visualização por GET /api/notifications, nem pelo erro de entrega nem pelo destino."""
import os
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-f11-webhook-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "test.db")
os.environ["RC_IBCOM_WEB_STATUS_FILE"] = str(Path(tmp.name) / "ibcom-web-status.json")
scada_root = Path(tmp.name) / "scada"
for rel in ("BaseDAT", "Config", "ScadaComm/Config"):
    (scada_root / rel).mkdir(parents=True, exist_ok=True)
os.environ["RC_RAPID_SCADA_ROOT"] = str(scada_root)
os.environ["RC_BRIDGE_STATUS_FILE"] = str(Path(tmp.name) / "bridge-status.json")
os.environ["RC_RAPID_CONTROL_SOCKET"] = str(Path(tmp.name) / "control.sock")
os.environ["RC_PROVISION_SOCKET"] = str(Path(tmp.name) / "provision.sock")
(Path(tmp.name) / "rapid-archive").mkdir()
os.environ["RC_RAPID_ARCHIVE_DIR"] = str(Path(tmp.name) / "rapid-archive")
os.environ["RC_ENABLE_IG200_CONTROL"] = "0"
os.environ["RC_ALLOW_PRIVATE_WEBHOOKS"] = "0"

from fastapi.testclient import TestClient  # noqa: E402

from app import db  # noqa: E402
from app.auth import hash_password  # noqa: E402
from app.main import app  # noqa: E402

SECRET = "SEGREDO-NO-CAMINHO-7Q3X"
# Endereço privado: a entrega falha antes de qualquer rede (bloqueio SSRF), gerando erro.
HOOK = f"https://10.255.255.1/services/T000/B000/{SECRET}"

db.init_db()
db.bootstrap_admin("Admin", "admin@test.local", hash_password("Teste-Seguro-123"))

with TestClient(app) as admin:
    assert admin.post("/api/auth/login", json={"email": "admin@test.local", "password": "Teste-Seguro-123"}).status_code == 200
    assert admin.post("/api/webhooks", json={"url": HOOK, "event": "system.test"}).status_code == 201
    assert admin.post("/api/users", json={"name": "Visor", "email": "visor@test.local",
                                          "password": "Visor-Seguro-123", "role": "visualizacao"}).status_code in (200, 201)
    # 1) webhook cadastrado para o evento; 2) destino explícito na notificação.
    for destination in ("", HOOK):
        r = admin.post("/api/notifications/test", json={"channel": "webhook", "destination": destination,
                                                       "subject": "t", "body": "t"})
        assert r.status_code == 201, r.text
    assert admin.post("/api/notifications/process").status_code == 200
    queue = admin.get("/api/notifications").json()
    assert any(item.get("last_error") for item in queue), queue  # houve erro de entrega a exibir

with TestClient(app) as viewer:
    assert viewer.post("/api/auth/login", json={"email": "visor@test.local", "password": "Visor-Seguro-123"}).status_code == 200
    body = viewer.get("/api/notifications").text
    assert SECRET not in body, body[:600]
    assert "10.255.255.1" in body  # o host continua visível para diagnóstico
print("1) visualização não recebe o caminho/token da URL de webhook (erro e destino): OK")
print("RCG-08 F11-01 URL de webhook protegida: OK")
