"""RCG-08 F10-01: respostas GET grandes da API saem comprimidas; POST (que pode trazer segredo
de uso único, como token de API e segredo 2FA) e downloads já comprimidos não."""
import os
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-f10-gzip-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "test.db")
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

from fastapi.testclient import TestClient  # noqa: E402

from app import db  # noqa: E402
from app.auth import hash_password  # noqa: E402
from app.main import app  # noqa: E402

db.init_db()
db.bootstrap_admin("Admin", "admin@test.local", hash_password("Teste-Seguro-123"))
for i in range(20):
    db.create_generator(
        {"tag": f"GMG{i:03d}", "site": "Site", "controller_type": "DSE",
         "controller_model": "DSE 7320", "listen_port": 21000 + i}
    )

with TestClient(app) as client:
    login = client.post(
        "/api/auth/login",
        json={"email": "admin@test.local", "password": "Teste-Seguro-123"},
        headers={"Accept-Encoding": "gzip"},
    )
    assert login.status_code == 200, login.text
    # POST nunca comprimido (proteção contra BREACH em respostas com segredo).
    assert "gzip" not in login.headers.get("content-encoding", ""), login.headers

    big = client.get("/api/generators", headers={"Accept-Encoding": "gzip"})
    assert big.status_code == 200
    assert big.headers.get("content-encoding") == "gzip", dict(big.headers)
    assert len(big.json()) == 20  # o cliente descomprime: conteúdo intacto
    assert "accept-encoding" in big.headers.get("vary", "").lower()
    print("1) GET /api/generators com Accept-Encoding gzip: comprimido, conteúdo íntegro: OK")

    plain = client.get("/api/generators", headers={"Accept-Encoding": "identity"})
    assert "content-encoding" not in plain.headers and plain.json() == big.json()
    print("2) cliente sem gzip recebe sem compressão, mesmo conteúdo: OK")

    small = client.get("/api/auth/me", headers={"Accept-Encoding": "gzip"})
    assert small.status_code == 200 and "content-encoding" not in small.headers, (small.status_code, dict(small.headers), small.text[:200])
    print("3) resposta pequena (< 1 KiB) não é comprimida: OK")

    setup = client.post("/api/auth/2fa/setup", headers={"Accept-Encoding": "gzip"})
    assert "content-encoding" not in setup.headers, (setup.status_code, dict(setup.headers))
    print("4) POST com segredo de uso único (2FA setup) nunca comprimido: OK")

print("RCG-08 F10-01 compressão GET da API: OK")
