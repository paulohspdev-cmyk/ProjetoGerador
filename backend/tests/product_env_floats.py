"""FAB-0109 M16 (produto): números do ambiente finitos e limitados (app/env_values.env_float).

Defeito (FAB-0105 M16): float(os.environ[...]) sem validação em config, ibcom_web,
provision_service, power_topology e controller_library. "abc" derrubava o import da API (config,
ibcom_web, provision_service); inf/nan viravam prazos sem fim (lock do provisionamento que nunca
expira, IB-COM que nunca envelhece, índice de topologia que nunca reconstrói).
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
EXPECT = {  # variável: (módulo, atributo, padrão, piso, teto)
    "RC_RAPID_CACHE_TTL": ("config", "RAPID_CACHE_TTL", 0.75, 0.05, 60.0),
    "RC_IBCOM_WEB_CACHE_TTL": ("ibcom_web", "_CACHE_TTL", 5.0, 3.0, 300.0),
    "RC_IBCOM_WEB_RETRY_SECONDS": ("ibcom_web", "_RETRY_AFTER", 60.0, 10.0, 3600.0),
    "RC_IBCOM_WEB_PAGE_DEADLINE_SECONDS": ("ibcom_web", "_PAGE_DEADLINE", 8.0, 2.0, 60.0),
    "RC_IBCOM_WEB_BUSY_RETRY_SECONDS": ("ibcom_web", "_BUSY_RETRY", 15.0, 5.0, 600.0),
    "RC_PROVISION_OPERATION_TIMEOUT": ("provision_service", "OPERATION_TIMEOUT", 90.0, 10.0, 3600.0),
    "RC_PROVISION_TERMINATE_GRACE": ("provision_service", "TERMINATE_GRACE", 30.0, 10.0, 120.0),
    "RC_PACK_INVENTORY_TTL": ("controller_library", "PACK_INVENTORY_TTL", 5.0, 0.0, 60.0),
}
DERIVED = {"RC_IBCOM_WEB_STALE_SECONDS": ("ibcom_web", "_STALE_AFTER"),
           "RC_IBCOM_WEB_RETRY_MAX_SECONDS": ("ibcom_web", "_RETRY_MAX")}
CHILD = r"""
import importlib, json
expect = %r
derived = %r
out = {}
for name, (mod, attr, *_rest) in list(expect.items()) + [(k, (*v,)) for k, v in derived.items()]:
    out[name] = getattr(importlib.import_module("app." + mod), attr)
from app import power_topology
out["topology"] = power_topology._env_seconds("RC_ASSET_TOPOLOGY_CHECK_SECONDS", 5.0, 1.0)
print("RESULT=" + json.dumps(out))
""" % (EXPECT, DERIVED)
ALL = list(EXPECT) + list(DERIVED) + ["RC_ASSET_TOPOLOGY_CHECK_SECONDS"]


def load(value):
    with tempfile.TemporaryDirectory(prefix="rc-m16p-", ignore_cleanup_errors=True) as tmp:
        env = {k: v for k, v in os.environ.items() if k not in ALL}
        env.update({"RC_DATA_DIR": tmp, "RC_DB_FILE": str(Path(tmp) / "x.db"), "PYTHONPATH": str(BACKEND)})
        if value is not None:
            env.update({name: value for name in ALL})
        proc = subprocess.run([sys.executable, "-c", CHILD], cwd=BACKEND, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, timeout=180, check=False)
        assert proc.returncode == 0, (value, proc.stdout[-2000:])
        line = [x for x in proc.stdout.splitlines() if x.startswith("RESULT=")][-1]
        return json.loads(line[len("RESULT="):])


defaults = load(None)
expected_defaults = {name: spec[2] for name, spec in EXPECT.items()}
expected_defaults.update({"RC_IBCOM_WEB_STALE_SECONDS": 20.0, "RC_IBCOM_WEB_RETRY_MAX_SECONDS": 300.0, "topology": 5.0})
assert defaults == expected_defaults, defaults
for bad in ("inf", "-inf", "nan", "abc", "1e400"):
    assert load(bad) == expected_defaults, (bad, load(bad))
print("inf, -inf, nan, abc, 1e400: import ok, todos no padrão: OK")
high, low = load("1e9"), load("-1")
for name, (_m, _a, _d, floor, ceiling) in EXPECT.items():
    assert high[name] == ceiling and low[name] == floor, (name, high[name], low[name])
assert high["RC_IBCOM_WEB_RETRY_MAX_SECONDS"] == 86400.0 and high["topology"] == 86400.0, high
assert low["RC_IBCOM_WEB_STALE_SECONDS"] == 9.0 and low["topology"] == 1.0, low  # 3 x cache TTL mínimo
print("Fora da faixa: limitado ao piso/teto de cada variável: OK")
print("RC Geradores números do ambiente do produto validados (FAB-0109 M16): OK")

# FAB-0115 (Q01 rev 86): o rollback do Rapid cabe antes do SIGKILL (processo separado).
import subprocess as _fab0115_subprocess  # noqa: E402

_fab0115 = _fab0115_subprocess.run(
    [sys.executable, str(Path(__file__).resolve().parent / "provision_terminate_grace.py")],
    cwd=BACKEND, stdout=_fab0115_subprocess.PIPE, stderr=_fab0115_subprocess.STDOUT, text=True,
    timeout=120, check=False,
)
assert _fab0115.returncode == 0, _fab0115.stdout
print("Rollback do Rapid cabe antes do SIGKILL do serviço privilegiado (FAB-0115): OK")
