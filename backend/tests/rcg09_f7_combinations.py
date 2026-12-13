"""RCG-09 Fase 7: as 8 combinações de cadastro pela API real, com provisão, falha, recuperação e edição.

DSE e ComAp x POR PORTA (reverse_tcp com modem aprovado) e POR IP (modbus_tcp_direct)
x com rede (mains_genset) e sem rede (genset_only). Para cada uma:
- cadastro 201 com transporte e topologia gravados como respondidos (sem padrão escondido);
- a provisão sai do cadastro (CR-02), /lifecycle sem recusa, e o gerador NÃO aparece
  comunicando só por estar salvo;
Depois, sobre uma combinação: falha da provisão (operação failed, sem vínculo, sem sucesso
falso), recuperação (nova provisão, uma só ativa, repetir devolve a mesma) e edição (nome
muda, topologia e conexão preservadas; topologia trocada explicitamente persiste).
"""
import os
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-rcg09-f7-")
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

MODELS = {"DSE": "DSE GenComm Genset", "ComAp": "InteliGen 200"}
TOPOLOGY = {"com rede": "mains_genset", "sem rede": "genset_only"}

with TestClient(app) as client:
    assert client.post(
        "/api/auth/login", json={"email": "admin@test.local", "password": "Teste-Seguro-123"}
    ).status_code == 200

    created = {}
    port = 15700
    ip = 40
    for maker, model in MODELS.items():
        for mode in ("porta", "ip"):
            for mains_label, topology in TOPOLOGY.items():
                key = f"{maker}/{mode}/{mains_label}"
                body = {"tag": f"G-7{len(created):02d}", "site": "F7", "name": key, "controller": model,
                        "modbusUnit": 1, "powerTopology": topology}
                if mode == "porta":
                    port += 1
                    assert client.post("/api/field-devices", json={
                        "kind": "modem", "name": f"MDM-F7-{port}", "status": "approved_unlinked",
                        "metadata": {"admissionPort": port, "admissionIp": "10.0.0.70"},
                    }).status_code == 201
                    body |= {"transport": "reverse_tcp", "listenPort": port}
                else:
                    ip += 1
                    body |= {"transport": "modbus_tcp_direct", "ip": f"10.8.7.{ip}", "listenPort": 502}
                res = client.post("/api/generators", json=body)
                assert res.status_code == 201, (key, res.status_code, res.text)
                row = res.json()
                assert row["transport"] == body["transport"], (key, row["transport"])
                assert row.get("powerTopology") == topology, (key, row.get("powerTopology"))
                op = row.get("provisionOperation")
                assert op and op.get("status") == "queued", (key, op, row.get("provisionRefusal"))
                life = client.get(f"/api/generators/{row['id']}/lifecycle").json()
                assert life["provisionRefusal"] == "", (key, life["provisionRefusal"])
                assert not life.get("provisioned"), (key, "provisionado só por salvar")
                listed = next(g for g in client.get("/api/generators").json() if g["id"] == row["id"])
                assert listed.get("communicating") is not True, (key, "comunicando só por salvar")
                assert listed.get("powerTopology") == topology, (key, listed.get("powerTopology"))
                created[key] = (row, op)
    assert len(created) == 8
    print("1) 8 combinações (DSE/ComAp x porta/IP x com/sem rede): 201, transporte e topologia "
          "gravados, provisão enfileirada, nada provisionado nem comunicando só por salvar: OK")

    # 2) falha da provisão: a operação termina com erro; sem vínculo, sem sucesso falso
    # O executor assume operações da fila até chegar à desta combinação; ela falha. A ordem da
    # fila (created_at em segundos) pode empatar, então o teste não depende dela (Q01 rev 125).
    # As demais assumidas terminam sem tocar nesta combinação.
    row, op = created["DSE/porta/com rede"]
    gid = row["id"]
    for _ in range(len(created)):
        claimed = platform_store.claim_lifecycle_operation()
        assert claimed, "operação da combinação não estava na fila"
        if claimed["operationId"] == op["operationId"]:
            break
        assert platform_store.finish_lifecycle_operation(claimed["operationId"], error="fora deste teste")
    else:
        raise AssertionError("operação da combinação não foi assumida")
    assert platform_store.finish_lifecycle_operation(op["operationId"], error="Rapid SCADA indisponível")
    failed = platform_store.get_lifecycle_operation(op["operationId"], gid)
    assert failed["status"] == "failed", failed
    assert platform_store.get_active_lifecycle_operation(gid) is None
    life = client.get(f"/api/generators/{gid}/lifecycle").json()
    assert not life.get("provisioned") and not life.get("binding"), life
    print("2) falha de provisão: operação failed, sem vínculo e sem provisionado: OK")

    # 3) recuperação: nova provisão (uma só ativa); repetir devolve a mesma, sem duplicar
    retry = client.post(f"/api/generators/{gid}/provision",
                        json={"confirmation": "PROVISION", "operationId": "op-f7-retry-1"})
    assert retry.status_code == 202, (retry.status_code, retry.text)
    retry_id = retry.json()["operationId"]
    assert retry_id != op["operationId"]
    again = client.post(f"/api/generators/{gid}/provision",
                        json={"confirmation": "PROVISION", "operationId": "op-f7-retry-2"})
    assert again.status_code == 202 and again.json()["operationId"] == retry_id, again.text
    assert platform_store.get_lifecycle_operation("op-f7-retry-2") is None
    assert platform_store.get_active_lifecycle_operation(gid)["operationId"] == retry_id
    print("3) recuperação: nova provisão após a falha; repetir devolve a mesma (sem duplicar): OK")

    # 4) edição: nome muda; conexão e topologia preservadas; troca explícita da topologia persiste
    row, _ = created["DSE/ip/com rede"]
    gid = row["id"]
    edited = client.patch(f"/api/generators/{gid}", json={"name": "DSE IP editado"})
    assert edited.status_code == 200, edited.text
    after = edited.json()
    assert after["name"] == "DSE IP editado"
    for field in ("transport", "ip", "listenPort", "modbusUnit", "controller", "powerTopology"):
        assert after.get(field) == row.get(field), (field, row.get(field), after.get(field))
    topo = client.patch(f"/api/generators/{gid}", json={"powerTopology": "genset_only"})
    assert topo.status_code == 200 and topo.json()["powerTopology"] == "genset_only", topo.text
    listed = next(g for g in client.get("/api/generators").json() if g["id"] == gid)
    assert listed["powerTopology"] == "genset_only"
    print("4) edição: nome muda, conexão e topologia preservadas; troca explícita persiste: OK")

print("RCG-09 Fase 7 combinações pela API: OK")
