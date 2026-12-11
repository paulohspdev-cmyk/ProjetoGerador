"""FAB-0109 M16 (rapid): prazos float do ambiente em rapid.py sempre finitos e limitados.

Defeito (FAB-0105 M16): oito leituras float(os.environ[...]) sem validação além das corrigidas
no #332. "abc" derrubava o import da API; "inf"/"nan" viravam prazos sem fim (amostra nunca
envelhece, cache nunca recarrega). Dentro do caminho de leitura, um valor inválido gerava
ValueError a cada telemetria; o alerta agora sai uma vez por variável e valor.
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
NAMES = {
    "RC_RAPID_SAMPLE_MAX_AGE_SECONDS": ("RAPID_SAMPLE_MAX_AGE", 15.0),
    "RC_RAPID_READER_TIMEOUT": ("RAPID_READER_TIMEOUT", 4.0),
    "RC_BRIDGE_STATUS_STALE_SECONDS": ("BRIDGE_STATUS_STALE_SECONDS", 15.0),
    "RC_RAPID_BINDINGS_RECHECK_SECONDS": ("BINDINGS_RECHECK_SECONDS", 60.0),
    "RC_TELEMETRY_SNAPSHOT_MIN_SECONDS": ("SNAPSHOT_MIN_SECONDS", 30.0),
    "RC_TELEMETRY_SNAPSHOT_RELOAD_SECONDS": ("SNAPSHOT_RELOAD_SECONDS", 5.0),
}
RUNTIME = {"RC_RAPID_DEVICE_STALE_SECONDS": 60.0, "RC_IBCOM_WEB_STALE_SECONDS": 20.0}
CHILD = r"""
import json, os, sys
from app import rapid
for name in %r:
    if len(sys.argv) > 1:
        os.environ[name] = sys.argv[1]  # lidas em tempo de execução (ibcom_web lê no import; outro branch)
names = %r
runtime = %r
out = {const: getattr(rapid, const) for const, _ in names.values()}
for name, default in runtime.items():
    out[name] = [rapid._env_seconds(name, default, 5.0, 3600.0) for _ in range(3)]
print("RESULT=" + json.dumps(out))
""" % (list(RUNTIME), NAMES, RUNTIME)


def load(value):
    with tempfile.TemporaryDirectory(prefix="rc-m16r-", ignore_cleanup_errors=True) as tmp:
        env = {k: v for k, v in os.environ.items() if k not in NAMES and k not in RUNTIME}
        env.update({"RC_DATA_DIR": tmp, "RC_DB_FILE": str(Path(tmp) / "x.db"), "PYTHONPATH": str(BACKEND)})
        if value is not None:
            env.update({name: value for name in NAMES})
        argv = [value] if value is not None else []
        proc = subprocess.run([sys.executable, "-c", CHILD, *argv], cwd=BACKEND, env=env, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, timeout=180, check=False)
        assert proc.returncode == 0, (value, proc.stdout[-2000:])
        line = [x for x in proc.stdout.splitlines() if x.startswith("RESULT=")][-1]
        return json.loads(line[len("RESULT="):]), proc.stdout


defaults, _ = load(None)
assert defaults == {**{c: d for c, d in NAMES.values()}, **{n: [d] * 3 for n, d in RUNTIME.items()}}, defaults
for bad in ("inf", "-inf", "nan", "abc", "1e400"):
    got, out = load(bad)
    assert got == defaults, (bad, got)
    assert out.count("ALERTA: RC_IBCOM_WEB_STALE_SECONDS=") == 1, (bad, out)  # alerta uma vez, não por leitura
print("inf, -inf, nan, abc, 1e400: import ok, prazos no padrão, alerta uma vez por variável: OK")
high, _ = load("1e9")
assert all(v == 3600.0 or v == 60.0 for k, v in high.items() if k in {c for c, _ in NAMES.values()}), high
assert high["RAPID_READER_TIMEOUT"] == 60.0 and high["RC_RAPID_DEVICE_STALE_SECONDS"] == [3600.0] * 3, high
low, _ = load("0")
assert low["RAPID_SAMPLE_MAX_AGE"] == 1.0 and low["BRIDGE_STATUS_STALE_SECONDS"] == 5.0, low
print("Fora da faixa: limitado (tetos 60/3600, pisos 1/5): OK")
print("RC Geradores prazos float de rapid.py validados (FAB-0109 M16): OK")
