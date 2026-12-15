"""Regressão HTTP isolada, sem Rapid, VM ou credenciais de produção."""
import os
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

tmp = tempfile.TemporaryDirectory()
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "customer.db")

from fastapi.testclient import TestClient
from app import auth, db, main, migrations
from app.local_time import format_local

db.init_db()
with db.connect() as conn:
    conn.execute("DROP TABLE users")
    conn.execute("""CREATE TABLE users(id TEXT PRIMARY KEY, name TEXT, email TEXT UNIQUE,
        password_hash TEXT, role TEXT CHECK(role IN ('administrador','visualizacao')),
        active INTEGER, last_access INTEGER, created_at INTEGER, updated_at INTEGER)""")
    conn.execute("CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY, applied_at INTEGER, description TEXT)")
    conn.execute("INSERT INTO schema_migrations VALUES (6,0,'v6')")
admin = db.create_user(dict(name="Admin", email="admin@test", password_hash="x", role="administrador"))


def session(uid):
    client = TestClient(main.app, base_url="https://testserver")
    db.create_session(auth.token_hash(uid), uid, int(time.time()) + 600)
    client.cookies.set(auth.AUTH_COOKIE_NAME, uid)
    return client


manager = session(admin["id"])
assert migrations.run_migrations() == migrations.run_migrations() == 7
main.platform_store.init_platform_db()
assert manager.get("/api/auth/me").status_code == 200
today = format_local(time.time(), "%Y-%m-%d")
items = []
clients = []
for i in (1, 2):
    gid = f"g{i}"
    db.create_generator(dict(id=gid, tag=f"TEST{i}", site="Teste", controller_type="COMAP",
        controller_model="InteliGen 200", transport="modbus_tcp_direct", host=f"10.0.0.{i}",
        listen_port=502, modbus_unit=1))
    items.append(dict(id=gid, tag=f"TEST{i}", ip="privado", customer="privado", capabilities={"operate": True}, communicating=True,
                      metricUnits={"fuel_level": "L"}, metrics={"fuel_level": 125, "rpm": 1200, "secret": 123, "power_kw": 10}, staleMetrics=["power_kw"]))
    res = manager.post("/api/users", json=dict(name=f"Locador {i}",
        password="Exemplo!1234", role="cliente", rentals={gid: today}))
    assert res.status_code == 201, res.text
    client = TestClient(main.app, base_url="https://testserver")
    credentials = dict(tag=f"test{i}", password="Exemplo!1234")
    login = "/api/auth/login/customer"
    assert client.post(login, json={**credentials, "password":"incorreta"}).status_code == 401
    assert client.post(login, json=credentials).status_code == 200
    assert client.get("/api/auth/me").json()["email"] == ""
    clients.append((res.json()["id"], client))

url = "/api/customer/generators"
with patch.object(main, "live_generators", return_value=items):
    for i, (uid, client) in enumerate(clients, 1):
        assert "rentals" not in client.get("/api/auth/me").json()
        assert any(u.get("rentals") == {f"g{i}": today} for u in manager.get("/api/users").json())
        data = client.get(url).json()
        assert [x["tag"] for x in data] == [f"TEST{i}"]
        assert data[0]["metrics"]["rpm"] == 1200 and data[0]["metrics"]["power_kw"] is None
        assert data[0]["fuelUnit"] == "L" and data[0]["metrics"]["fuel_level"] == 125
        card = data[0]["card"]
        assert card["id"] == f"TEST{i}" and card["metrics"] == {"fuel_level": 125, "rpm": 1200}
        assert card["metricUnits"]["fuel_level"] == "L" and "capabilities" not in card
        assert not {"ip", "host", "site", "lastError", "customer", "listenPort"} & card.keys()
        items[i-1]["telemetryStale"] = True
        assert not client.get(url).json()[0]["card"]["metrics"]
        # Só os três campos com proveniência last-known sobrevivem; nunca RPM,
        # potência, alarmes, inventário ou campos privados.
        items[i-1]["metricStates"] = {"fuel_level": {"lastKnown": True}}
        items[i-1]["metrics"].update(maintenance_hours=-16, run_hours=1234.5)
        items[i-1]["staleMetrics"] = ["power_kw", "maintenance_hours", "run_hours"]
        saved = client.get(url).json()[0]["card"]
        assert saved["metrics"] == {"fuel_level": 125, "maintenance_hours": -16, "run_hours": 1234.5}
        assert saved["definedMetrics"] == []
        assert set(saved["staleMetrics"]) == {"fuel_level", "maintenance_hours", "run_hours"}
        items[i-1]["metricStates"] = {}
        items[i-1]["metrics"].pop("maintenance_hours")
        items[i-1]["metrics"].pop("run_hours")
        items[i-1]["staleMetrics"] = ["power_kw"]
        items[i-1]["telemetryStale"] = False
        assert "privado" not in str(data) and "secret" not in str(data)
        for path in ("generators", "generators/g2", "users", "ops/bootstrap", "dashboard"):
            assert client.get("/api/" + path).status_code == 403, path
        assert client.patch("/api/users/" + uid, json={"role": "administrador"}).status_code == 403
    path = "/api/users/" + uid
    assert manager.patch(path, json={"rentals":{"g1":today}}).status_code == 422
    first = "/api/users/" + clients[0][0]
    assert manager.patch(first, json={"active":False}).status_code == 200
    assert clients[0][1].get(url).status_code == 401
    for rentals, count in [({"g1": today, "g2": today}, 2), ({"g1": "2000-01-01"}, 0), ({}, 0)]:
        assert manager.patch(path, json={"rentals": rentals}).status_code == 200
        assert len(client.get(url).json()) == count
    assert manager.patch(path, json={"rentals": {"g1": today, "bad": today}}).status_code == 422
    assert not client.get(url).json()
    assert client.post(login, json=credentials).status_code == 401
    assert manager.patch(path, json={"role": "visualizacao"}).status_code == 422
    assert manager.patch(path, json={"rentals":{"g2":today}, "password":"Substituida123"}).status_code == 200
    assert client.post(login, json=credentials).status_code == 401
    assert client.get("/api/generators").status_code == 401
print("OK: migração, isolamento, escopo múltiplo, expiração, revogação e troca de senha")
