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

# Q01 rev 112: a URL é reconstruída do parse (esquema + host + porta); nada do resto sobra.
from app.platform_store import _redact_urls  # noqa: E402

CASES = {
    # userinfo (usuário:senha@host)
    "https://usuario:SENHA-X1@hooks.exemplo.com/a: falhou": ("https://hooks.exemplo.com/…: falhou", ["usuario", "SENHA-X1"]),
    # ;params em caminho e depois do host
    "https://h.exemplo.com/p;token=SEG-X2/q: erro": ("https://h.exemplo.com/…: erro", ["SEG-X2", "token"]),
    "https://h.exemplo.com;sessao=SEG-X3": ("[URL oculta]", ["SEG-X3", "sessao"]),  # host inválido
    # query e fragmento
    "falha em https://h.exemplo.com:8443/x?chave=SEG-X4&b=1": ("falha em https://h.exemplo.com:8443/…", ["SEG-X4", "chave"]),
    "https://h.exemplo.com/#SEG-X5": ("https://h.exemplo.com/…", ["SEG-X5"]),
    # IPv6 com porta, userinfo e caminho
    "https://u:SEG-X6@[2001:db8::1]:8443/hook/SEG-X7": ("https://[2001:db8::1]:8443/…", ["SEG-X6", "SEG-X7"]),
    # inválidas: porta ruim, IPv6 malformado, esquema inesperado, sem host
    "https://h.exemplo.com:99999/SEG-X8": ("[URL oculta]", ["SEG-X8"]),
    "https://[2001:db8::1/SEG-X9": ("[URL oculta]", ["SEG-X9"]),
    "ftp://u:SEG-X10@h.exemplo.com/a": ("[URL oculta]", ["SEG-X10"]),
    "https:///SEG-X11": ("[URL oculta]", ["SEG-X11"]),
    # sem URL e só host: inalterado
    "Destino HTTP aponta para endereço não público": ("Destino HTTP aponta para endereço não público", []),
    "http://10.0.0.1:8080: recusado": ("http://10.0.0.1:8080: recusado", []),
    "https://a.exemplo.com/x: erro; https://b.exemplo.com/SEG-X12: erro": (
        "https://a.exemplo.com/…: erro; https://b.exemplo.com/…: erro", ["SEG-X12"]),
}
for raw, (expected, secrets) in CASES.items():
    got = _redact_urls(raw)
    assert got == expected, (raw, got, expected)
    for secret in secrets:
        assert secret not in got, (raw, got, secret)
print("2) userinfo, ;params, query, fragmento, IPv6 e URL inválida ([URL oculta]): OK")
print("RCG-08 F11-01 URL de webhook protegida: OK")
