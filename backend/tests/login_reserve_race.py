"""FAB-0109 M8: bloqueio de login sem corrida; contadores por par, por conta e por IP.

Defeito (FAB-0105 M8): login_allowed só LIA o contador e record_login_failure só gravava DEPOIS
do scrypt. 30 logins paralelos testaram 12 senhas com limite 5. A chave era só e-mail+IP: trocar
de IP renovava as tentativas contra a mesma conta.

Esperado:
  1) 30 tentativas paralelas com senha errada (mesmo e-mail e IP, scrypt lento): no máximo 5
     chegam a verificar a senha; as demais recebem 429;
  2) 5 falhas da conta a partir de 4 IPs diferentes, com limite por conta 10: a conta trava na
     11ª tentativa, qualquer que seja o IP;
  3) falhas de contas diferentes a partir do mesmo IP: o IP trava no limite por IP (20), também
     com as tentativas em paralelo (Q01 rev 73: a vaga do IP é reservada antes do scrypt);
  4) login correto dentro do limite zera o par e a conta (não trava o usuário legítimo), e
     logins corretos repetidos do mesmo IP não consomem o limite do IP.
"""

import os
import tempfile
import threading
import time
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-m8-", ignore_cleanup_errors=True)
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "m8.db")
os.environ["RC_LOGIN_MAX_FAILURES"] = "5"
os.environ.pop("RC_LOGIN_ACCOUNT_MAX_FAILURES", None)
os.environ.pop("RC_LOGIN_IP_MAX_FAILURES", None)
os.environ.pop("RC_TRUSTED_PROXY_CIDRS", None)

from fastapi.testclient import TestClient  # noqa: E402

from app import db, main, platform_store  # noqa: E402
from app.auth import hash_password  # noqa: E402

PWHASH = hash_password("Senha-Certa-123")

db.init_db()
platform_store.init_platform_db()
db.create_user({"name": "Op", "email": "op@example.invalid", "password_hash": PWHASH,
                "role": "operador"}, actor="test")
db.create_user({"name": "Op2", "email": "op2@example.invalid", "password_hash": PWHASH,
                "role": "operador"}, actor="test")

checks = []
real_authenticate = main.authenticate


def slow_authenticate(email, password):
    checks.append(email)
    time.sleep(0.15)  # scrypt lento: alarga a janela de corrida
    return real_authenticate(email, password)


main.authenticate = slow_authenticate
def post(email, password, ip="192.0.2.10"):
    client = TestClient(main.app, client=(ip, 50000))
    return client.post("/api/auth/login", json={"email": email, "password": password}).status_code


# 1) Corrida: 30 paralelas, mesmo par.
results = []
threads = [threading.Thread(target=lambda: results.append(post("op@example.invalid", "errada")))
           for _ in range(30)]
for t in threads:
    t.start()
for t in threads:
    t.join()
assert len(checks) <= 5, (len(checks), sorted(results))
assert results.count(401) == len(checks) and results.count(429) == 30 - len(checks), results
print(f"30 tentativas paralelas: {len(checks)} senhas verificadas (limite 5), demais 429: OK")

# 2) Por conta, de IPs diferentes (limite por conta = 2 x 5 = 10).
checks.clear()
statuses = []
for i in range(12):
    statuses.append(post("op2@example.invalid", "errada", ip=f"198.51.100.{i // 3 + 1}"))
assert statuses[:10] == [401] * 10 and statuses[10:] == [429, 429], statuses
assert post("op2@example.invalid", "errada", ip="203.0.113.77") == 429  # IP novo: conta travada
print("Conta travada no limite por conta (10) mesmo trocando de IP: OK")

# 3) Por IP, contas diferentes (limite por IP = 4 x 5 = 20).
statuses = [post(f"ninguem{i}@example.invalid", "errada", ip="192.0.2.99") for i in range(21)]
assert statuses[:20] == [401] * 20 and statuses[20] == 429, statuses
print("IP travado no limite por IP (20) com contas diferentes: OK")

# 3b) Q01 rev 73: contas diferentes, mesmo IP, EM PARALELO. Antes o IP só contava a falha depois
# do scrypt e as 30 verificavam a senha; agora a vaga é reservada antes: no máximo 20.
checks.clear()
results = []
threads = [threading.Thread(target=lambda i=i: results.append(post(f"paralelo{i}@example.invalid", "errada", ip="192.0.2.120")))
           for i in range(30)]
for t in threads:
    t.start()
for t in threads:
    t.join()
assert len(checks) <= 20, (len(checks), sorted(results))
assert results.count(401) == len(checks) and results.count(429) == 30 - len(checks), results
assert post("outra@example.invalid", "errada", ip="192.0.2.120") == 429  # IP travado depois
print(f"30 contas diferentes em paralelo no mesmo IP: {len(checks)} senhas verificadas (limite 20): OK")

# 3c) Vaga devolvida: se o par/conta recusa, a vaga do IP não fica presa.
for _ in range(10):
    assert post("op2@example.invalid", "errada", ip="192.0.2.130") == 429  # conta travada (caso 2)
for i in range(20):
    assert post(f"livre{i}@example.invalid", "errada", ip="192.0.2.130") == 401
print("Recusa por conta devolve a vaga do IP (20 falhas reais ainda cabem): OK")

# 4) Login correto dentro do limite zera par e conta; logins corretos não consomem o IP.
db.create_user({"name": "Op3", "email": "op3@example.invalid", "password_hash": PWHASH,
                "role": "operador"}, actor="test")
for _ in range(4):
    assert post("op3@example.invalid", "errada", ip="192.0.2.50") == 401
assert post("op3@example.invalid", "Senha-Certa-123", ip="192.0.2.50") == 200
for _ in range(4):
    assert post("op3@example.invalid", "errada", ip="192.0.2.50") == 401  # contador zerado
assert post("op3@example.invalid", "Senha-Certa-123", ip="192.0.2.50") == 200
for _ in range(25):
    assert post("op3@example.invalid", "Senha-Certa-123", ip="192.0.2.51") == 200
print("Login correto zera par e conta; 25 logins corretos do mesmo IP sem travar: OK")
print("RC Geradores bloqueio de login sem corrida (FAB-0109 M8): OK")
