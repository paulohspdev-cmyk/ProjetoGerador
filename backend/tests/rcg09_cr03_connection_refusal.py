"""RCG-09 CR-03: o cadastro recusa combinações que o provisionador ou a bridge recusariam depois.

1. transporte não homologado pelo Controller Pack: 422 no cadastro (antes: 201 e falha
   silenciosa na provisão);
2. framing misto na mesma porta reverse_tcp (pack modbus_rtu x modbus_tcp): 409 (antes: 201
   e a bridge bloqueava a porta inteira, derrubando os dois geradores);
3. mesmo framing na mesma porta continua aceito; porta com override explícito de framing
   (RC_RAPID_PORT_FRAMING_OVERRIDES) não sofre a regra, porque a bridge usa um só framing;
4. PATCH e reconfiguração que levariam ao mesmo estado também são recusados;
5. (Q01 rev 116) concorrência: as duas checagens antes da gravação passam juntas (barreira) e
   mesmo assim só uma gravação passa, porque o guard revalida na transação do INSERT/UPDATE;
   a gravação da reconfiguração (worker) também é recusada se o estado mudou depois da fila.
   Contraprova: sem o guard registrado, as duas gravações concorrentes passam.
"""
import os
import tempfile
import threading
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-rcg09-cr03-")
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
os.environ["RC_RAPID_PORT_FRAMING_OVERRIDES"] = "15403=modbus_rtu"

from fastapi.testclient import TestClient  # noqa: E402

from app import db  # noqa: E402
from app.auth import hash_password  # noqa: E402
from fastapi import HTTPException  # noqa: E402

from app import domain_routes, main  # noqa: E402
from app.main import app  # noqa: E402

db.init_db()
db.bootstrap_admin("Admin", "admin@test.local", hash_password("Teste-Seguro-123"))


def tags() -> set[str]:
    return {g["tag"] for g in db.list_generators()}


with TestClient(app) as client:
    assert client.post(
        "/api/auth/login", json={"email": "admin@test.local", "password": "Teste-Seguro-123"}
    ).status_code == 200
    modems = {}
    for port in (15401, 15402, 15403, 502, 15404, 15405, 15406, 15407, 15408):
        created = client.post(
            "/api/field-devices",
            json={
                "kind": "modem",
                "name": f"MDM-CR03-{port}",
                "status": "approved_unlinked",
                "metadata": {"admissionPort": port, "admissionIp": "10.0.0.40"},
            },
        )
        assert created.status_code == 201, created.text
        modems[port] = created.json()["id"]

    def create(tag, controller, transport, port, **extra):
        body = {"tag": tag, "site": "T", "controller": controller, "transport": transport,
                "listenPort": port, "modbusUnit": extra.pop("unit", 1), **extra}
        return client.post("/api/generators", json=body)

    # 1) transporte não homologado pelo pack
    direct = create("G-931", "InteliCompact NT", "modbus_tcp_direct", 502,
                    ip="10.8.0.31", modemId=modems[502])
    assert direct.status_code == 422, (direct.status_code, direct.text)
    assert "homologado" in direct.text, direct.text
    only_direct = create("G-932", "InteliLite 4 AMF 25", "reverse_tcp", 15402)
    assert only_direct.status_code == 422, (only_direct.status_code, only_direct.text)
    assert not {"G-931", "G-932"} & tags()
    print("1) transporte não homologado pelo Controller Pack: 422, nada gravado: OK")

    # 2) framing misto na mesma porta reverse_tcp
    rtu = create("G-933", "IG4 200", "reverse_tcp", 15401)
    assert rtu.status_code == 201, rtu.text
    mixed = create("G-934", "InteliGen 200", "reverse_tcp", 15401, unit=2)
    assert mixed.status_code == 409, (mixed.status_code, mixed.text)
    assert "framing" in mixed.text.lower(), mixed.text
    assert "G-934" not in tags()
    print("2) framing misto na mesma porta reverse_tcp: 409, nada gravado: OK")

    # 3) mesmo framing aceito; porta com override explícito fora da regra
    same = create("G-935", "DSE GenComm Genset", "reverse_tcp", 15401, unit=3)
    assert same.status_code == 201, (same.status_code, same.text)
    over_a = create("G-936", "IG4 200", "reverse_tcp", 15403)
    over_b = create("G-937", "InteliGen 200", "reverse_tcp", 15403, unit=2)
    assert over_a.status_code == 201 and over_b.status_code == 201, (over_a.text, over_b.text)
    print("3) mesmo framing aceito; porta com override explícito não sofre a regra: OK")

    # 4) PATCH e reconfiguração para o estado misto também são recusados
    tcp = create("G-938", "InteliGen 200", "reverse_tcp", 15402)
    assert tcp.status_code == 201, tcp.text
    gen_id = tcp.json()["id"]
    patch = client.patch(f"/api/generators/{gen_id}", json={"listenPort": 15401})
    assert patch.status_code == 409, (patch.status_code, patch.text)
    assert "framing" in patch.text.lower(), patch.text
    assert int(db.get_generator(gen_id)["listen_port"]) == 15402
    reconf = client.post(
        f"/api/generators/{gen_id}/reconfigure",
        json={"transport": "reverse_tcp", "listenPort": 15401, "modbusUnit": 1,
              "confirmation": "RECONFIGURAR G-938", "operationId": "op-cr03-reconf"},
    )
    assert reconf.status_code == 409, (reconf.status_code, reconf.text)
    # o 409 tem de ser do framing (G-938 também tem a provisão do cadastro na fila, CR-02)
    assert "framing" in reconf.text.lower(), reconf.text
    print("4) PATCH e reconfiguração para framing misto: 409, banco intacto: OK")

    # 5) concorrência: as checagens antes da gravação passam juntas; o guard decide na transação
    original_refusal = main.connection_refusal

    def race(requests):
        barrier = threading.Barrier(len(requests), timeout=20)

        def gated(*args, **kwargs):
            result = original_refusal(*args, **kwargs)
            barrier.wait()  # as duas checagens terminam antes de qualquer gravação
            return result

        main.connection_refusal = gated
        codes, texts = [], []

        def run(call):
            response = call()
            codes.append(response.status_code)
            texts.append(response.text)

        threads = [threading.Thread(target=run, args=(call,)) for call in requests]
        try:
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(60)
        finally:
            main.connection_refusal = original_refusal
        return sorted(codes), texts

    def on_port(port):
        return sorted(
            g["controller_model"] for g in db.list_generators()
            if g.get("enabled") and int(g.get("listen_port") or 0) == port
        )

    # contraprova: sem o guard, as duas criações concorrentes gravam framing misto
    db._GENERATOR_WRITE_GUARDS.remove(domain_routes.connection_write_guard)
    try:
        codes, _ = race([
            lambda: create("G-951", "IG4 200", "reverse_tcp", 15404),
            lambda: create("G-952", "InteliGen 200", "reverse_tcp", 15404, unit=2),
        ])
    finally:
        db.register_generator_write_guard(domain_routes.connection_write_guard)
    assert codes == [201, 201] and len(on_port(15404)) == 2, (codes, on_port(15404))
    print("5a) contraprova: sem o guard, 2 criações concorrentes gravam framing misto: OK")

    codes, texts = race([
        lambda: create("G-953", "IG4 200", "reverse_tcp", 15405),
        lambda: create("G-954", "InteliGen 200", "reverse_tcp", 15405, unit=2),
    ])
    assert codes == [201, 409], (codes, texts)
    assert any("framing" in text.lower() for text in texts), texts
    assert len(on_port(15405)) == 1, on_port(15405)
    print("5b) 2 criações concorrentes, framings diferentes: uma 201, outra 409 na transação: OK")

    a = create("G-955", "IG4 200", "reverse_tcp", 15406)
    b = create("G-956", "InteliGen 200", "reverse_tcp", 15407)
    target = create("G-957", "DSE GenComm Genset", "reverse_tcp", 15408)
    assert a.status_code == b.status_code == target.status_code == 201, (a.text, b.text, target.text)
    codes, texts = race([
        lambda: client.patch(f"/api/generators/{a.json()['id']}", json={"listenPort": 15408, "modbusUnit": 2}),
        lambda: client.patch(f"/api/generators/{b.json()['id']}", json={"listenPort": 15408, "modbusUnit": 3}),
    ])
    assert codes[0] == 200 and codes[1] == 409, (codes, texts)
    assert len(set(domain_routes._reverse_tcp_framing(g) for g in db.list_generators()
                   if g.get("enabled") and int(g.get("listen_port") or 0) == 15408)) == 1
    print("5c) 2 PATCH concorrentes para a mesma porta: um passa, o outro 409; porta sem mistura: OK")

    # reconfiguração: a fila aceitou, o estado mudou depois; a gravação do worker revalida.
    # Porta 15401 tem framing modbus_rtu fixo (G-933/G-935); G-956 (InteliGen 200) é modbus_tcp.
    moved = db.get_generator(b.json()["id"])
    assert domain_routes._reverse_tcp_framing(moved) != domain_routes._reverse_tcp_framing(
        db.get_generator(rtu.json()["id"])
    )
    try:
        db.update_generator(
            moved["id"], {"listen_port": 15401, "modbus_unit": 9, "transport": "reverse_tcp"},
            actor="worker", allow_industrial_identity=True,
        )
        raise AssertionError("gravação da reconfiguração deveria ser recusada")
    except HTTPException as exc:
        assert exc.status_code == 409 and "framing" in str(exc.detail).lower(), exc.detail
    assert int(db.get_generator(moved["id"])["listen_port"]) == int(moved["listen_port"])
    print("5d) gravação da reconfiguração recusada na transação; registro intacto: OK")

    # editar o nome de um legado em porta já mista (5a) continua permitido
    legacy = next(g for g in db.list_generators() if g["tag"] == "G-951")
    renamed = client.patch(f"/api/generators/{legacy['id']}", json={"name": "Legado misto"})
    assert renamed.status_code == 200, renamed.text
    print("5e) editar nome de legado em porta já mista não é recusado: OK")

print("RCG-09 CR-03 cadastro recusa combinação que a bridge/provisionador recusariam: OK")
