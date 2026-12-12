"""RCG-08 F10-01: só JSON de GET 200 >= 1 KiB sai comprimido. Cada exclusão tem um caso
(independente da versão do Starlette): POST, Range, 206, gzip/zip/octet-stream, streaming,
rotas de backup/download/artefato, resposta pequena e cliente sem gzip."""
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
os.environ["RC_IBCOM_WEB_STATUS_FILE"] = str(Path(tmp.name) / "ibcom-web-status.json")

import json  # noqa: E402

from fastapi.responses import JSONResponse, Response, StreamingResponse  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import db  # noqa: E402
from app.auth import hash_password  # noqa: E402
from app.main import app  # noqa: E402

db.init_db()
db.bootstrap_admin("Admin", "admin@test.local", hash_password("Teste-Seguro-123"))
BIG = [{"i": i, "texto": "x" * 40} for i in range(200)]  # ~10 KiB de JSON
BIG_BYTES = json.dumps(BIG).encode()


@app.get("/api/__test__/json206", include_in_schema=False)
def _json206():
    return JSONResponse(BIG, status_code=206)


@app.get("/api/__test__/blob/{kind}", include_in_schema=False)
def _blob(kind: str):
    media = {"gzip": "application/gzip", "zip": "application/zip", "octet": "application/octet-stream"}[kind]
    return Response(BIG_BYTES, media_type=media)


@app.get("/api/__test__/stream", include_in_schema=False)
def _stream():
    return StreamingResponse(iter([BIG_BYTES[:5000], BIG_BYTES[5000:]]), media_type="application/json")


@app.get("/api/backups/__test__/json", include_in_schema=False)
def _backup_like():
    return JSONResponse(BIG)


@app.get("/api/__test__/relatorio/download", include_in_schema=False)
def _report_download_like():
    return JSONResponse(BIG)


@app.get("/api/__test__/relatorio/artifact", include_in_schema=False)
def _artifact_like():
    return JSONResponse(BIG)


@app.get("/api/__test__/json200", include_in_schema=False)
def _json200():
    return JSONResponse(BIG)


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

    GZ = {"Accept-Encoding": "gzip"}

    def enc(resp):
        return resp.headers.get("content-encoding", "identity")

    ok = client.get("/api/__test__/json200", headers=GZ)
    assert enc(ok) == "gzip" and ok.json() == BIG, dict(ok.headers)
    print("5) controle: JSON 200 de teste comprimido: OK")

    r = client.get("/api/__test__/json200", headers={**GZ, "Range": "bytes=0-99"})
    assert enc(r) == "identity", dict(r.headers)
    r = client.get("/api/generators", headers={**GZ, "Range": "bytes=0-99"})
    assert enc(r) == "identity", dict(r.headers)
    print("6) requisição com Range nunca comprimida: OK")

    r = client.get("/api/__test__/json206", headers=GZ)
    assert r.status_code == 206 and enc(r) == "identity", dict(r.headers)
    print("7) resposta 206 nunca comprimida: OK")

    for kind in ("gzip", "zip", "octet"):
        r = client.get(f"/api/__test__/blob/{kind}", headers=GZ)
        assert enc(r) == "identity" and r.content == BIG_BYTES, (kind, dict(r.headers))
    print("8) application/gzip, application/zip e octet-stream nunca comprimidos: OK")

    r = client.get("/api/__test__/stream", headers=GZ)
    assert enc(r) == "identity" and r.content == BIG_BYTES, dict(r.headers)
    print("9) resposta em streaming (vários pedaços) nunca comprimida: OK")

    for path in ("/api/backups/__test__/json", "/api/__test__/relatorio/download", "/api/__test__/relatorio/artifact"):
        r = client.get(path, headers=GZ)
        assert r.status_code == 200 and enc(r) == "identity", (path, dict(r.headers))
    print("10) rotas de backup/download/artefato nunca comprimidas, mesmo com JSON: OK")

    for refused in ("gzip;q=0", "gzip; q=0.0", "gzip;q=0.000, identity"):
        r = client.get("/api/__test__/json200", headers={"Accept-Encoding": refused})
        assert enc(r) == "identity", (refused, dict(r.headers))
    r = client.get("/api/__test__/json200", headers={"Accept-Encoding": "gzip;q=0.5"})
    assert enc(r) == "gzip", dict(r.headers)
    print("11) Accept-Encoding gzip;q=0 (recusado) não comprime; q=0.5 comprime: OK")

print("RCG-08 F10-01 compressão GET da API: OK")
