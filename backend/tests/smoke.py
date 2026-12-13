import json
import os
import tempfile
from pathlib import Path

# Precisa ser definido antes de importar app.config/db.
tmp = tempfile.TemporaryDirectory(prefix="rc-geradores-test-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "test.db")
scada_root = Path(tmp.name) / "scada"
for rel in ("BaseDAT", "Config", "ScadaComm/Config"):
    target = scada_root / rel
    target.mkdir(parents=True, exist_ok=True)
    (target / "placeholder.txt").write_text("test")
os.environ["RC_RAPID_SCADA_ROOT"] = str(scada_root)
os.environ["RC_BRIDGE_STATUS_FILE"] = str(Path(tmp.name) / "bridge-status.json")
os.environ["RC_RAPID_CONTROL_SOCKET"] = str(Path(tmp.name) / "control.sock")
os.environ["RC_PROVISION_SOCKET"] = str(Path(tmp.name) / "provision.sock")
rapid_archive = Path(tmp.name) / "rapid-archive"
rapid_archive.mkdir(parents=True, exist_ok=True)
(rapid_archive / "history.bin").write_bytes(b"history")
os.environ["RC_RAPID_ARCHIVE_DIR"] = str(rapid_archive)
os.environ["RC_ENABLE_IG200_CONTROL"] = "0"

from fastapi.testclient import TestClient  # noqa: E402

from app import db  # noqa: E402
from app.auth import hash_password  # noqa: E402
from app.main import app, _visible_settings  # noqa: E402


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
for role in ("visualizacao", "operador", "cadastro"):
    assert _visible_settings({"role": role}, {"private": "secret", "switch.ui": True, "switch.private": "secret"}) == {"switch.ui": True}
assert _visible_settings({"role": "administrador"}, {"private": "secret"}) == {"private": "secret"}


@app.get("/api/__test__/request-id-boom", include_in_schema=False)
def _request_id_boom():
    raise RuntimeError("falha sintética para correlation id")


with TestClient(app) as client:
    # FAB-0099: a API inicia a bomba de snapshot IB-COM junto com o coletor (independe de GET).
    from app import rapid as _rapid_pump

    assert _rapid_pump.ibcom_snapshot_pump_stats()["running"], _rapid_pump.ibcom_snapshot_pump_stats()
    health = expect(client.get("/api/health"), 200)
    assert health.headers.get("x-request-id")

    boom = expect(client.get("/api/__test__/request-id-boom"), 500)
    boom_payload = boom.json()
    request_id = boom.headers.get("x-request-id")
    assert request_id
    assert boom_payload == {
        "detail": "Erro interno do servidor",
        "requestId": request_id,
    }
    assert "falha sintética" not in boom.text
    expect(client.get("/api/generators"), 401)

    login = expect(
        client.post(
            "/api/auth/login",
            json={"email": "admin@test.local", "password": "Teste-Seguro-123"},
        ),
        200,
    )
    assert login.json()["role"] == "administrador"
    assert "rc_session" in client.cookies

    me = expect(client.get("/api/auth/me"), 200).json()
    assert me["email"] == "admin@test.local"

    viewer = expect(
        client.post(
            "/api/users",
            json={
                "name": "Visualizador",
                "email": "viewer@test.local",
                "password": "Viewer-Seguro-123",
                "role": "visualizacao",
            },
        ),
        201,
    ).json()
    assert viewer["role"] == "visualizacao"

    modem = expect(
        client.post(
            "/api/field-devices",
            json={
                "kind": "modem",
                "name": "MDM-TEST-15001",
                "status": "approved_unlinked",
                "metadata": {
                    "admissionPort": 15001,
                    "admissionIp": "10.0.0.10",
                },
            },
        ),
        201,
    ).json()
    assert modem["status"] == "approved_unlinked"

    # CAD-05: valores compostos apenas de espaços não são campos válidos.
    base_generator = {
        "tag": "GEN-BLANK",
        "site": "Teste",
        "controller": "ComAp InteliGen 200",
        "transport": "reverse_tcp",
        "listenPort": 15001,
    }
    for invalid_field in ("tag", "site", "controller"):
        invalid_payload = {**base_generator, invalid_field: "   "}
        expect(client.post("/api/generators", json=invalid_payload), 422)

    generator = expect(
        client.post(
            "/api/generators",
            json={
                "tag": "GEN001",
                "name": "Gerador 01",
                "site": "Teste",
                "controller": "ComAp InteliGen 200",
                "transport": "reverse_tcp",
                "listenPort": 15001,
                "modbusUnit": 2,
            },
        ),
        201,
    ).json()
    assert generator["tag"] == "GEN001"
    # RCG-09 CR-01: o número do Rapid é do provisionamento, não do cadastro. O smoke representa
    # o runtime provisionado como o provisionador o deixa: número no banco (abaixo) e binding vivo.
    assert not generator.get("rapidDeviceNum")
    db.update_generator(generator["id"], {"rapid_device_num": 200}, actor="rapid-provisioner")
    generator["rapidDeviceNum"] = 200

    # CAD-13: PATCH genérico nunca pode alterar o estado de habilitação,
    # mesmo que o usuário possua permissão de edição cadastral.
    expect(client.patch(f"/api/generators/{generator['id']}", json={"enabled": False}), 409)
    assert db.get_generator(generator["id"])["enabled"] is True
    for invalid_field in ("tag", "name", "site"):
        expect(
            client.patch(
                f"/api/generators/{generator['id']}", json={invalid_field: "   "}
            ),
            422,
        )
    expect(
        client.patch(
            f"/api/generators/{generator['id']}", json={"name": generator["name"]}
        ),
        200,
    )

    # O smoke representa runtime provisionado; o binding vivo pertence ao DATA_DIR,
    # nunca ao rapid/bindings.json canônico do repositório.
    Path(tmp.name, "rapid-bindings.json").write_text(
        json.dumps(
            [
                {
                    "generator_id": generator["id"],
                    "controller_type": "COMAP",
                    "controller_model": "InteliGen 200",
                    "transport": "reverse_tcp",
                    "listen_port": 15001,
                    "modbus_unit": 2,
                    "rapid_line_num": 100,
                    "rapid_device_num": 200,
                    "channels": {},
                }
            ]
        )
    )

    # F10: o contrato HTTP de ciclo de vida deve ser assíncrono e rastreável.
    expect(
        client.post(
            "/api/field-devices",
            json={
                "kind": "modem",
                "name": "MDM-TEST-15009",
                "status": "approved_unlinked",
                "metadata": {
                    "admissionPort": 15009,
                    "admissionIp": "10.0.0.19",
                },
            },
        ),
        201,
    )
    queued_generator = expect(
        client.post(
            "/api/generators",
            json={
                "tag": "GENASYNC",
                "name": "Gerador Async",
                "site": "Teste",
                "controller": "ComAp InteliGen 200",
                "transport": "reverse_tcp",
                "listenPort": 15009,
                "modbusUnit": 1,
            },
        ),
        201,
    ).json()
    operation = expect(
        client.post(
            f"/api/generators/{queued_generator['id']}/provision",
            json={"confirmation": "PROVISION", "operationId": "op-smoke-http-0001"},
        ),
        202,
    ).json()
    # RCG-09 CR-02: o cadastro já enfileirou a provisão; pedir de novo devolve a mesma
    # operação (idempotente), sem criar "op-smoke-http-0001".
    assert queued_generator["provisionOperation"]["operationId"] == operation["operationId"]
    assert operation["operationId"] != "op-smoke-http-0001"
    assert operation["status"] == "queued"
    operation_status = expect(
        client.get(
            f"/api/generators/{queued_generator['id']}/operations/{operation['operationId']}"
        ),
        200,
    ).json()
    assert operation_status["operationId"] == operation["operationId"]
    assert operation_status["status"] == "queued"

    # Módulos de produto não podem depender de localStorage.
    client_row = expect(
        client.post("/api/clients", json={"name": "Cliente Teste", "units": 1, "gens": 1, "sla": "99,9%"}),
        201,
    ).json()
    site = expect(
        client.post(
            "/api/sites",
            json={
                "name": "Unidade Teste",
                "clientId": client_row["id"],
                "city": "São Paulo",
                "state": "SP",
                "latitude": -23.55,
                "longitude": -46.63,
            },
        ),
        201,
    ).json()
    assert site["clientId"] == client_row["id"]

    work_order = expect(
        client.post(
            "/api/work-orders",
            json={"generatorId": generator["id"], "type": "Preventiva", "due": 50, "tech": "Equipe campo"},
        ),
        201,
    ).json()
    assert work_order["gen"] == "GEN001"
    work_order = expect(
        client.patch(f"/api/work-orders/{work_order['id']}", json={"status": "Em andamento"}),
        200,
    ).json()
    assert work_order["status"] == "Em andamento"

    agenda = expect(
        client.post("/api/agenda", json={"title": "Inspeção", "when": "30/08 09:00", "site": "Unidade Teste"}),
        201,
    ).json()
    assert agenda["when"] == "30/08 09:00"

    # Regra nasce em rascunho, não pode ser ativada sem aprovação explícita.
    # Usa apenas gatilho/ação não industriais reconhecidos pelo motor seguro.
    rule = expect(
        client.post(
            "/api/automation/rules",
            json={
                "name": "Regra teste",
                "trigger": "generator_offline:GEN001",
                "action": "notify:panel",
            },
        ),
        201,
    ).json()
    assert rule["enabled"] is False
    expect(
        client.put(f"/api/automation/rules/{rule['id']}/enabled", json={"enabled": True}),
        409,
    )
    approved = expect(client.post(f"/api/automation/rules/{rule['id']}/approve"), 200).json()
    assert approved["safety_state"] == "approved_nonindustrial"
    rule = expect(
        client.put(f"/api/automation/rules/{rule['id']}/enabled", json={"enabled": True}),
        200,
    ).json()
    assert rule["enabled"] is True

    # Biblioteca e diagnóstico são APIs reais e autenticadas.
    expect(client.get("/api/library"), 200)
    expect(client.get("/api/system/diagnostics"), 200)
    homologation = expect(client.get("/api/system/controller-homologation"), 200).json()
    assert isinstance(homologation.get("items"), list)
    assert any(item.get("action") == "off" for item in homologation["items"])
    expect(client.get("/api/system/bridge-peers"), 200)
    expect(client.get("/api/system/version"), 200)

    report = expect(
        client.post("/api/reports", json={"name": "Parque", "period": "Hoje", "format": "CSV"}),
        201,
    ).json()
    download = expect(client.get(f"/api/reports/{report['id']}/download"), 200)
    assert "Gerador;Site" in download.text

    webhook = expect(
        client.post("/api/webhooks", json={"url": "https://example.test/hook", "event": "alarme.criado"}),
        201,
    ).json()
    webhook = expect(
        client.patch(f"/api/webhooks/{webhook['id']}", json={"status": "Ativo"}),
        200,
    ).json()
    assert webhook["status"] == "Ativo"

    expect(client.put("/api/settings/cfg.test", json={"value": True}), 200)
    expect(client.put("/api/settings/private.audit", json={"value": "private-fixture"}), 200)
    expect(client.put("/api/settings/switch.audit", json={"value": True}), 200)
    expect(client.put("/api/settings/switch.secret", json={"value": "private-fixture"}), 200)
    backup = expect(client.post("/api/backups"), 201).json()
    assert backup["result"] == "OK"
    assert Path(backup["path"]).exists()

    bootstrap = expect(client.get("/api/ops/bootstrap"), 200).json()
    assert len(bootstrap["clients"]) == 1
    assert len(bootstrap["workOrders"]) == 1
    assert len(bootstrap["agenda"]) == 1
    assert len(bootstrap["rules"]) == 1

    # Sem socket privilegiado, o endpoint deve falhar fechado.
    expect(
        client.post(
            f"/api/generators/{generator['id']}/commands/start",
            json={"confirmation": "START"},
        ),
        409,
    )

    expect(client.post("/api/auth/logout"), 204)
    expect(client.get("/api/auth/me"), 401)

with TestClient(app) as viewer_client:
    expect(
        viewer_client.post(
            "/api/auth/login",
            json={"email": "viewer@test.local", "password": "Viewer-Seguro-123"},
        ),
        200,
    )
    expect(viewer_client.get("/api/generators"), 200)
    bootstrap = expect(viewer_client.get("/api/ops/bootstrap"), 200).json()
    assert bootstrap["backups"] == [] and bootstrap["webhooks"] == []
    assert bootstrap["settings"] == {"switch.audit": True}
    assert expect(viewer_client.get("/api/settings"), 200).json() == {"switch.audit": True}
    expect(viewer_client.get("/api/backups"), 403)
    expect(viewer_client.get("/api/webhooks"), 403)
    expect(viewer_client.get("/api/system/controller-homologation"), 403)
    expect(viewer_client.get("/api/system/bridge-peers"), 403)
    expect(
        viewer_client.post(
            "/api/generators",
            json={
                "tag": "GEN002",
                "site": "Teste",
                "controller": "ComAp InteliGen 200",
                "listenPort": 15002,
                "modbusUnit": 2,
            },
        ),
        403,
    )
    expect(viewer_client.post("/api/clients", json={"name": "Bloqueado"}), 403)
    expect(viewer_client.post("/api/backups"), 403)
    expect(viewer_client.post("/api/alarms/ack", json={"alarmKey": "X"}), 403)
    expect(
        viewer_client.post(
            f"/api/generators/{generator['id']}/commands/stop",
            json={"confirmation": "STOP"},
        ),
        403,
    )

from app import rapid as _rapid_pump_end  # noqa: E402

assert not _rapid_pump_end.ibcom_snapshot_pump_stats()["running"], "bomba IB-COM deve parar com a API"
print("RC Geradores backend smoke: OK")
tmp.cleanup()

# FAB-0109: backup completo inclui a configuração Rapid Server/Web/Agent (processo separado).
import subprocess as _fab0109_subprocess  # noqa: E402
import sys as _fab0109_sys  # noqa: E402
from pathlib import Path as _Fab0109Path  # noqa: E402

_fab0109 = _fab0109_subprocess.run(
    [_fab0109_sys.executable, str(_Fab0109Path(__file__).resolve().parent / "backup_rapid_config.py")],
    cwd=_Fab0109Path(__file__).resolve().parents[1], stdout=_fab0109_subprocess.PIPE,
    stderr=_fab0109_subprocess.STDOUT, text=True, timeout=300, check=False,
)
assert _fab0109.returncode == 0, _fab0109.stdout
print("Backup da configuração Rapid Server/Web/Agent (FAB-0109): OK")

# RCG-09 CR-01: cadastro não grava rapid_device_num sem binding (processo separado).
import subprocess as _cr01_subprocess  # noqa: E402
import sys as _cr01_sys  # noqa: E402

_cr01 = _cr01_subprocess.run(
    [_cr01_sys.executable, str(Path(__file__).resolve().parent / "rcg09_cr01_device_num.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_cr01_subprocess.PIPE,
    stderr=_cr01_subprocess.STDOUT, text=True, timeout=300, check=False,
)
assert _cr01.returncode == 0, _cr01.stdout
print("Cadastro sem rapid_device_num órfão (RCG-09 CR-01): OK")

# RCG-09 CR-02: o cadastro enfileira a provisão e provisionar é idempotente (processo separado).
_cr02 = _cr01_subprocess.run(
    [_cr01_sys.executable, str(Path(__file__).resolve().parent / "rcg09_cr02_auto_provision.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_cr01_subprocess.PIPE,
    stderr=_cr01_subprocess.STDOUT, text=True, timeout=300, check=False,
)
assert _cr02.returncode == 0, _cr02.stdout
print("Provisão enfileirada pelo cadastro e idempotente (RCG-09 CR-02): OK")

# RCG-09 CR-03: cadastro recusa transporte não homologado e framing misto (processo separado).
_cr03 = _cr01_subprocess.run(
    [_cr01_sys.executable, str(Path(__file__).resolve().parent / "rcg09_cr03_connection_refusal.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_cr01_subprocess.PIPE,
    stderr=_cr01_subprocess.STDOUT, text=True, timeout=300, check=False,
)
assert _cr03.returncode == 0, _cr03.stdout
print("Cadastro recusa transporte não homologado e framing misto (RCG-09 CR-03): OK")

# RCG-09 CR-04: controllerType pelo fabricante do pack, sem mudar comando (processo separado).
_cr04 = _cr01_subprocess.run(
    [_cr01_sys.executable, str(Path(__file__).resolve().parent / "rcg09_cr04_controller_type.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_cr01_subprocess.PIPE,
    stderr=_cr01_subprocess.STDOUT, text=True, timeout=600, check=False,
)
assert _cr04.returncode == 0, _cr04.stdout
print("controllerType pelo fabricante do pack, comando inalterado (RCG-09 CR-04): OK")

# RCG-09 Fase 2: POR IP (modbus_tcp_direct) sem modem aprovado (processo separado).
_f2ip = _cr01_subprocess.run(
    [_cr01_sys.executable, str(Path(__file__).resolve().parent / "rcg09_f2_direct_ip_no_modem.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_cr01_subprocess.PIPE,
    stderr=_cr01_subprocess.STDOUT, text=True, timeout=300, check=False,
)
assert _f2ip.returncode == 0, _f2ip.stdout
print("POR IP sem modem aprovado (RCG-09 Fase 2): OK")

# RCG-09 Fase 7: as 8 combinações de cadastro pela API, com falha, recuperação e edição.
_f7 = _cr01_subprocess.run(
    [_cr01_sys.executable, str(Path(__file__).resolve().parent / "rcg09_f7_combinations.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_cr01_subprocess.PIPE,
    stderr=_cr01_subprocess.STDOUT, text=True, timeout=300, check=False,
)
assert _f7.returncode == 0, _f7.stdout
print("8 combinações de cadastro pela API (RCG-09 Fase 7): OK")
