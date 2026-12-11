"""FAB-0109 M16 (bridge): prazos float do ambiente sempre finitos e dentro da faixa.

Defeito (FAB-0105 M16): float(os.environ[...]) sem validação. "abc" derrubava o import da bridge
(ValueError); "inf" em RC_RAPID_BRIDGE_TIMEOUT dava OverflowError no import (int(inf) no
QUEUE_TIMEOUT); "nan"/"inf" nos demais viravam prazos inválidos (wait_for/sleep com nan ou inf).

Cada caso importa app.bridge e app.bridge_runtime num processo filho e confere os valores.
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
CHILD = r"""
import json, math
from app import bridge, bridge_runtime as rt
port = rt.HardenedRtuBridgePort(15999)
print("RESULT=" + json.dumps({
    "TIMEOUT": bridge.TIMEOUT, "QUEUE_TIMEOUT": bridge.QUEUE_TIMEOUT,
    "RECONCILE_SECONDS": bridge.RECONCILE_SECONDS, "STOP_TIMEOUT": bridge.STOP_TIMEOUT,
    "UNIT_BACKOFF_BASE": rt.UNIT_BACKOFF_BASE, "UNIT_BACKOFF_MAX": rt.UNIT_BACKOFF_MAX,
    "rtu_quiet": port.rtu_quiet,
}))
"""
NAMES = ("RC_RAPID_BRIDGE_TIMEOUT", "RC_RAPID_RECONCILE_SECONDS", "RC_RAPID_BRIDGE_STOP_TIMEOUT",
         "RC_RAPID_UNIT_BACKOFF_BASE", "RC_RAPID_UNIT_BACKOFF_MAX", "RC_RAPID_RTU_QUIET_MS")
DEFAULTS = {"TIMEOUT": 4.0, "QUEUE_TIMEOUT": 4.0, "RECONCILE_SECONDS": 5.0, "STOP_TIMEOUT": 5.0,
            "UNIT_BACKOFF_BASE": 5.0, "UNIT_BACKOFF_MAX": 30.0, "rtu_quiet": 0.3}


def load(value: str | None) -> dict:
    with tempfile.TemporaryDirectory(prefix="rc-m16b-", ignore_cleanup_errors=True) as tmp:
        env = {k: v for k, v in os.environ.items() if k not in NAMES and k != "RC_BRIDGE_QUEUE_TIMEOUT"}
        env.update({"RC_DATA_DIR": tmp, "RC_DB_FILE": str(Path(tmp) / "x.db"), "PYTHONPATH": str(BACKEND)})
        if value is not None:
            env.update({name: value for name in NAMES})
        proc = subprocess.run([sys.executable, "-c", CHILD], cwd=BACKEND, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, timeout=120, check=False)
        assert proc.returncode == 0, (value, proc.stdout[-2000:])
        line = [x for x in proc.stdout.splitlines() if x.startswith("RESULT=")][-1]
        return json.loads(line[len("RESULT="):])


assert load(None) == DEFAULTS, load(None)
for bad in ("inf", "-inf", "nan", "abc", "1e400"):
    assert load(bad) == DEFAULTS, (bad, load(bad))
print("inf, -inf, nan, abc, 1e400: import ok, todos os prazos voltam ao padrão: OK")

high = load("1e9")
assert high["TIMEOUT"] == 30.0 and high["RECONCILE_SECONDS"] == 300.0 and high["STOP_TIMEOUT"] == 120.0, high
assert high["UNIT_BACKOFF_MAX"] == 3600.0 and high["rtu_quiet"] == 2.0, high
low = load("0")
assert low["TIMEOUT"] == 0.5 and low["STOP_TIMEOUT"] == 0.1 and low["UNIT_BACKOFF_BASE"] == 0.5, low
assert load("7") == {**DEFAULTS, "TIMEOUT": 7.0, "QUEUE_TIMEOUT": 7.0, "RECONCILE_SECONDS": 7.0,
                     "STOP_TIMEOUT": 7.0, "UNIT_BACKOFF_BASE": 7.0, "UNIT_BACKOFF_MAX": 7.0,
                     "rtu_quiet": 0.05}
print("Fora da faixa: limitado (tetos 30/300/120/3600, pisos 0,5/0,1); valor válido preservado: OK")
print("RC Geradores prazos float da bridge validados (FAB-0109 M16): OK")
