"""FAB-0106 A2 (auditoria FAB-0105): a remoção exige 2FA como as demais ações privilegiadas.

Antes, ``require_remove_permission`` só checava a permissão "remove": em produção com
RC_2FA_ENFORCED=1, um administrador SEM TOTP recebia 428 em "edit", mas retirava gerador e
apagava asset/controladora/conexão/asset-link. Aqui as rotas reais do app são chamadas com o
usuário injetado; nenhum handler deve rodar sem 2FA (a dependência barra antes).
"""

import os
import sys
import tempfile
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-remove-2fa-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "test.db")

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from fastapi.testclient import TestClient  # noqa: E402

from app import auth  # noqa: E402
from app.main import app  # noqa: E402

ADMIN = {"id": "u-admin", "role": "administrador", "name": "Admin", "email": "a@x", "active": True}
VIEWER = {"id": "u-view", "role": "visualizacao", "name": "Viewer", "email": "v@x", "active": True}

REMOVE_CALLS = [
    ("delete", "/api/assets/a-1", None),
    ("delete", "/api/controllers/c-1", None),
    ("delete", "/api/connections/k-1", None),
    ("delete", "/api/asset-links/l-1", None),
    ("post", "/api/generators/g-1/retire", {"reason": "teste", "confirm": "g-1"}),
]

state = {"user": ADMIN, "totp": False}
auth.TWO_FACTOR_ENFORCED = True
auth.production_mode = lambda: True
auth.two_factor_enabled = lambda user: state["totp"]
app.dependency_overrides[auth.current_user] = lambda: state["user"]

client = TestClient(app)  # sem "with": não sobe o lifespan (coletores/bomba)


def call(method, path, body):
    return getattr(client, method)(path, json=body) if body is not None else getattr(client, method)(path)


# 1) Admin sem TOTP em produção: toda remoção é barrada com 428, antes do handler.
for method, path, body in REMOVE_CALLS:
    response = call(method, path, body)
    assert response.status_code == 428, (method, path, response.status_code, response.text)
    assert "2FA" in response.json()["detail"], response.text
print("remoção sem 2FA barrada (428) em 5 rotas: OK")

# 2) Coerência: "edit" também é 428 para o mesmo usuário (a referência que já existia).
edit = auth.require("edit")
try:
    edit(ADMIN)
except auth.HTTPException as exc:
    assert exc.status_code == 428, exc.status_code
else:
    raise AssertionError("require('edit') deveria exigir 2FA")
print("edit e remove exigem a mesma 2FA: OK")

# 3) Com TOTP ativo a dependência libera (o handler roda e responde do domínio, não 428/403).
state["totp"] = True
for method, path, body in REMOVE_CALLS:
    response = call(method, path, body)
    assert response.status_code not in (403, 428), (method, path, response.status_code, response.text)
print("admin com 2FA passa pela dependência: OK")

# 4) Fora de produção não exige 2FA (comportamento de laboratório preservado).
state["totp"] = False
auth.production_mode = lambda: False
response = call(*REMOVE_CALLS[0])
assert response.status_code not in (403, 428), response.status_code
auth.production_mode = lambda: True

# 5) Sem permissão continua 403 (a checagem de permissão vem antes da de 2FA).
state["user"] = VIEWER
for method, path, body in REMOVE_CALLS:
    response = call(method, path, body)
    assert response.status_code == 403, (method, path, response.status_code)
print("perfil sem 'remove' continua 403: OK")

# 6) DELETE direto de gerador segue bloqueado (409) para quem tem 2FA.
state["user"], state["totp"] = ADMIN, True
response = client.delete("/api/generators/g-1")
assert response.status_code == 409, response.status_code

app.dependency_overrides.clear()
print("FAB-0106 A2 remoção exige 2FA: OK")
