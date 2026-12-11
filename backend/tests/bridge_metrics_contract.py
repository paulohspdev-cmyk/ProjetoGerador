"""Contrato de metricas da bridge v1 (RCG-07 FAB-0091, observabilidade).

Valida ops/bridge_metrics_check.py (usado pelo ops/vm-smoke.sh) com status
sinteticos: valido, legado, desatualizado, FDs acima de 75%, fila infinita,
contadores incoerentes, Unit sem metricas, chave sensivel e porta duplicada
entre instancias.
"""

from __future__ import annotations

import copy
import re
import json
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CHECK = ROOT / "ops" / "bridge_metrics_check.py"
SMOKE = ROOT / "ops" / "vm-smoke.sh"
DOC = ROOT / "docs" / "technical" / "BRIDGE_METRICS_CONTRACT.md"
NOW = 1_800_000_000

PCT = {"p50": 2.0, "p95": 8.0, "max": 40.0}
VALID = {
    "updatedAt": NOW - 5,
    "pid": 1234,
    "metricsVersion": 1,
    "instance": None,
    "process": {
        "startedAt": NOW - 3600, "fds": 55, "fdLimit": 16384, "tasks": 120, "rssBytes": 60_000_000,
        "loopLagMs": dict(PCT), "statusWriteMs": {"p50": 1.0, "p95": 3.0, "max": 9.0},
        "reloads": 2, "reloadErrors": 0,
    },
    "admissionPorts": [],
    "ports": [
        {
            "remotePort": 15001, "localPort": 25001, "connected": True,
            "generators": [{"generatorId": "g1", "tag": "G-001", "unit": 1}],
            "metrics": {
                "sessions": {"accepted": 3, "rejected": {"allowlist": 1, "rateLimit": 0, "activeProtected": 0, "identity": 0, "other": 0},
                             "replaced": 1, "closedFin": 1, "closedRst": 0, "closedIdle": 1},
                "requests": {"total": 1000, "ok": 990, "exception": 4, "timeout": 3, "expired": 1, "rejectedQueueFull": 0, "framingError": 2},
                "queue": {"depth": 0, "max": 3, "limit": 8, "waitMsP95": 12.0},
                "latencyMs": {"p50": 180.0, "p95": 420.0, "max": 1900.0},
                "lastValidResponseAt": NOW - 1,
                "rapidClients": 1,
            },
            "units": [{"unit": 1, "requests": 1000, "ok": 990, "exception": 4, "timeout": 3, "crcError": 0,
                       "lastOkAt": NOW - 1, "consecutiveFailures": 0, "backoffUntil": None}],
        }
    ],
}


def run(*statuses) -> tuple[int, str]:
    with tempfile.TemporaryDirectory(prefix="rc-metrics-") as tmp:
        paths = []
        for index, status in enumerate(statuses):
            path = Path(tmp, f"s{index}.json")
            path.write_text(json.dumps(status), encoding="utf-8")
            paths.append(str(path))
        result = subprocess.run([sys.executable, str(CHECK), "--now", str(NOW), *paths], capture_output=True, text=True)
        return result.returncode, result.stdout + result.stderr


def mutated(fn) -> dict:
    status = copy.deepcopy(VALID)
    fn(status)
    return status


rc, out = run(VALID)
assert rc == 0 and "OK metricas v1" in out, out

legacy = mutated(lambda s: [s.pop(k) for k in ("metricsVersion", "process", "instance")])
rc, out = run(legacy)
assert rc == 3 and "anterior ao contrato" in out, out

cases = {
    "desatualizado": (lambda s: s.update(updatedAt=NOW - 120), "status desatualizado"),
    "fds": (lambda s: s["process"].update(fds=13000), "acima de 75%"),
    "fila infinita": (lambda s: s["ports"][0]["metrics"]["queue"].update(limit=0), "fila deve ser finita"),
    "fila > 8": (lambda s: s["ports"][0]["metrics"]["queue"].update(limit=64), "fila deve ser finita"),
    "profundidade": (lambda s: s["ports"][0]["metrics"]["queue"].update(depth=9, limit=8), "acima do limite"),
    "contadores": (lambda s: s["ports"][0]["metrics"]["requests"].update(ok=2000), "maiores que total"),
    "negativo": (lambda s: s["ports"][0]["metrics"]["requests"].update(timeout=-1), "contador deve ser inteiro"),
    "percentis": (lambda s: s["ports"][0]["metrics"]["latencyMs"].update(p95=5000.0), "percentis fora de ordem"),
    "unit ausente": (lambda s: s["ports"][0].update(units=[]), "sem metricas por controladora"),
    "porta sem metricas": (lambda s: s["ports"][0].pop("metrics"), "metrics: ausente"),
    "payload": (lambda s: s["ports"][0]["metrics"].update(lastPayloadHex="010300000002"), "chave proibida"),
    "credencial": (lambda s: s["process"].update(accessCode="x"), "chave proibida"),
    "versao": (lambda s: s.update(metricsVersion=2), "metricsVersion"),
    "processo": (lambda s: s["process"].pop("fdLimit"), "campos ausentes"),
}
# Q01 adendo rev. 02: forma, presenca e limites obrigatorios.
cases.update({
    "sem ports": (lambda s: s.pop("ports"), "ports: ausente"),
    "ports vazio": (lambda s: s.update(ports=[]), "ports: ausente, vazio"),
    "ports [null]": (lambda s: s.update(ports=[None]), "item invalido"),
    "remotePort invalido": (lambda s: s["ports"][0].update(remotePort="x"), "remotePort invalido"),
    "fdLimit 0": (lambda s: s["process"].update(fdLimit=0), "fdLimit: deve ser > 0"),
    "updatedAt futuro": (lambda s: s.update(updatedAt=NOW + 3600), "no futuro"),
    "startedAt futuro": (lambda s: s["process"].update(startedAt=NOW + 3600), "startedAt"),
    "startedAt zero": (lambda s: s["process"].update(startedAt=0), "startedAt"),
    "units [null]": (lambda s: s["ports"][0].update(units=[None]), "item invalido"),
    "generators [5]": (lambda s: s["ports"][0].update(generators=[5]), "item invalido"),
    "process lista": (lambda s: s.update(process=[]), "process: ausente ou nao e objeto"),
})
# Q01 rev. 04: tipos estritos (bool nao e numero; texto nao e numero).
cases.update({
    "versao bool": (lambda s: s.update(metricsVersion=True), "metricsVersion True"),
    "versao texto": (lambda s: s.update(metricsVersion="1"), "metricsVersion '1'"),
    "versao float": (lambda s: s.update(metricsVersion=1.0), "metricsVersion 1.0"),
    "waitMsP95 texto": (lambda s: s["ports"][0]["metrics"]["queue"].update(waitMsP95="bad"), "waitMsP95: deve ser numero"),
    "waitMsP95 bool": (lambda s: s["ports"][0]["metrics"]["queue"].update(waitMsP95=True), "waitMsP95: deve ser numero"),
    "latencia texto": (lambda s: s["ports"][0]["metrics"]["latencyMs"].update(p95="420"), "p95: deve ser numero"),
    "lag bool": (lambda s: s["process"]["loopLagMs"].update(max=True), "max: deve ser numero"),
    "contador bool": (lambda s: s["ports"][0]["metrics"]["requests"].update(ok=True), "contador deve ser inteiro"),
    "contador float": (lambda s: s["process"].update(fds=55.0), "contador deve ser inteiro"),
    "updatedAt bool": (lambda s: s.update(updatedAt=True), "status desatualizado"),
    "lastValidResponseAt texto": (lambda s: s["ports"][0]["metrics"].update(lastValidResponseAt="ontem"), "lastValidResponseAt"),
    "lastOkAt bool": (lambda s: s["ports"][0]["units"][0].update(lastOkAt=False), "lastOkAt"),
    "backoffUntil texto": (lambda s: s["ports"][0]["units"][0].update(backoffUntil="x"), "backoffUntil"),
    "unit fora de faixa": (lambda s: s["ports"][0]["units"][0].update(unit=300), "fora de 0..255"),
    "instance numero": (lambda s: s.update(instance=5), "instance: deve ser texto"),
    "instance ausente": (lambda s: s.pop("instance"), "instance ausente"),
})
# FAB-0095 (rollback da 6e23bb80): proibicao de payload/quadro por SEGMENTO do nome.
# Contadores reais da bridge RTU (bridge_runtime snapshot) tem de passar...
RTU_COUNTERS = {
    "rtuTimeoutSeconds": 5.5, "rtuQuietSeconds": 0.05, "rtuSessionDirty": False, "rtuBlockedUnits": [],
    "rtuDiscardedFrames": 7, "rtuStaleFrames": 2, "rtuDrainedBytes": 120, "rtuLivenessProbes": 3,
    "rtuProbeExpired": 0, "rtuLastProbeExpired": None, "rtuSessionReopens": 1, "rtuBlockedWithoutProbe": 0,
    "rtuCorrelationResets": 0, "rtuPendingWriteCloses": 0,
}
rc, out = run(mutated(lambda s: s["ports"][0].update(RTU_COUNTERS)))
assert rc == 0 and "chave proibida" not in out, out
rc, out = run(mutated(lambda s: s["ports"][0].update(rtu_stale_frames=1, framingErrors=0)))
assert rc == 0 and "chave proibida" not in out, out
# ...e chave proibida real continua dando erro, mesmo ao lado dos contadores.
for bad in ("frame", "payload", "raw", "pdu", "rawFrame", "lastFrame", "lastRTUFrame", "frameHex",
            "last_payload", "rawhex", "requestPdu", "lastPayloadHex", "accessCode", "authToken"):
    rc, out = run(mutated(lambda s, k=bad: s["ports"][0].update({**RTU_COUNTERS, k: "x"})))
    assert rc == 1 and f".{bad}: chave proibida" in out and out.count("chave proibida") == 1, f"{bad}: rc={rc} {out}"

for name, (fn, expected) in cases.items():
    rc, out = run(mutated(fn))
    assert rc == 1 and expected in out, f"{name}: rc={rc} {out}"

# Q01 rev. 06: NaN/Infinity nunca sao aceitos (nem no JSON nem como numero).
import math

for label, setter in {
    "waitMsP95 Infinity": lambda s: s["ports"][0]["metrics"]["queue"].update(waitMsP95=math.inf),
    "latencia NaN": lambda s: s["ports"][0]["metrics"]["latencyMs"].update(p95=math.nan),
    "lag -Infinity": lambda s: s["process"]["loopLagMs"].update(max=-math.inf),
    "updatedAt Infinity": lambda s: s.update(updatedAt=math.inf),
    "backoffUntil NaN": lambda s: s["ports"][0]["units"][0].update(backoffUntil=math.nan),
}.items():
    rc, out = run(mutated(setter))  # json.dumps escreve NaN/Infinity literais
    assert rc == 1 and ("NaN/Infinity proibidos" in out), f"{label}: rc={rc} {out}"
# E a checagem numerica rejeita nao-finitos mesmo vindos de outro parser.
spec = __import__("importlib.util").util.spec_from_file_location("bridge_metrics_check", CHECK)
checker = __import__("importlib.util").util.module_from_spec(spec)
spec.loader.exec_module(checker)
for value in (math.inf, -math.inf, math.nan):
    assert not checker.is_number(value), value
assert checker.is_number(0) and checker.is_number(1.5) and not checker.is_number(True)

# Status que nao e objeto, legado com --require-v1 e excecao interna: sempre 1 com ERRO.
rc, out = run(None)
assert rc == 1 and "nao e objeto" in out, out
with tempfile.TemporaryDirectory(prefix="rc-metrics-") as tmp:
    legacy_path = Path(tmp, "legacy.json")
    legacy_path.write_text(json.dumps(legacy), encoding="utf-8")
    r = subprocess.run([sys.executable, str(CHECK), "--require-v1", "--now", str(NOW), str(legacy_path)], capture_output=True, text=True)
    assert r.returncode == 1 and "ERRO" in r.stdout and "--require-v1" in r.stdout, r
    r = subprocess.run([sys.executable, str(CHECK), "--now", "nao-e-numero", str(legacy_path)], capture_output=True, text=True)
    assert r.returncode == 1 and r.stdout.startswith("ERRO verificador de metricas falhou"), r
    assert "Traceback" not in r.stdout + r.stderr, r

# Alertas (H08) nao falham o smoke.
rc, out = run(mutated(lambda s: s["process"].update(loopLagMs={"p50": 5.0, "p95": 25.0, "max": 200.0})))
assert rc == 0 and "ALERTA" in out and "p95 25.0" in out and "max 200.0" in out, out

# Multi-instancia: a mesma porta em duas instancias e erro.
a = mutated(lambda s: s.update(instance="a"))
b = mutated(lambda s: s.update(instance="b"))
rc, out = run(a, b)
assert rc == 1 and "duas instancias" in out, out
b2 = mutated(lambda s: (s.update(instance="b"), s["ports"][0].update(remotePort=15002, localPort=25002)))
rc, out = run(a, b2)
assert rc == 0, out

# Bloco do vm-smoke executado de verdade com verificadores falsos: codigo 1 sem
# linha ERRO (traceback) tem de falhar; 3 (legado) nao; 0 passa.
import shutil

bash = shutil.which("bash")
if bash:
    block = SMOKE.read_text(encoding="utf-8")
    block = block[block.index("# RCG-07 FAB-0091: metricas da bridge"):]
    block = block[: block.index("\nfi\n") + 4]
    # Modo estrito sem verificador instalado = falha (sem evidencia do contrato).
    for strict, expect_fail in ((1, True), (0, False)):
        with tempfile.TemporaryDirectory(prefix="rc-smoke-") as tmp:
            status = Path(tmp, "status.json")
            status.write_text("{}", encoding="utf-8")
            script = (
                f"FAILURES=0\nREQUIRE_BRIDGE_METRICS={strict}\n"
                "ok(){ echo \"OK   $*\"; }\ninfo(){ echo \"INFO $*\"; }\nfail(){ echo \"ERRO $*\"; FAILURES=$((FAILURES+1)); }\n"
                f"BASE='{Path(tmp).as_posix()}'\nRC_BRIDGE_STATUS_FILE='{status.as_posix()}'\n"
                + block + "\necho FAILURES=$FAILURES\n"
            )
            result = subprocess.run([bash, "-c", script], capture_output=True, text=True)
            assert ("FAILURES=0" not in result.stdout) == expect_fail, (strict, result.stdout, result.stderr)
    for fake_rc, fake_out, expect_fail in ((1, "Traceback (most recent call last):\nKeyError: 'x'", True),
                                           (3, "INFO status sem metricsVersion", False),
                                           (0, "OK metricas v1 conferidas em 1 arquivo(s) de status", False),
                                           (2, "uso", True)):
        with tempfile.TemporaryDirectory(prefix="rc-smoke-") as tmp:
            ops = Path(tmp, "ops")
            ops.mkdir()
            (ops / "bridge_metrics_check.py").write_text(
                f"import sys\nprint({fake_out!r})\nsys.exit({fake_rc})\n", encoding="utf-8")
            status = Path(tmp, "status.json")
            status.write_text("{}", encoding="utf-8")
            py = Path(sys.executable).as_posix()
            script = (
                "FAILURES=0\nREQUIRE_BRIDGE_METRICS=0\n"
                "ok(){ echo \"OK   $*\"; }\ninfo(){ echo \"INFO $*\"; }\nfail(){ echo \"ERRO $*\"; FAILURES=$((FAILURES+1)); }\n"
                f"BASE='{Path(tmp).as_posix()}'\nRC_BRIDGE_STATUS_FILE='{status.as_posix()}'\n"
                + block.replace("python3 ", f"'{py}' ")
                + "\necho FAILURES=$FAILURES\n"
            )
            result = subprocess.run([bash, "-c", script], capture_output=True, text=True)
            failed = "FAILURES=0" not in result.stdout
            assert failed == expect_fail, f"rc={fake_rc}: {result.stdout} {result.stderr}"

# vm-smoke usa o verificador, mapeia os codigos e cobre as instancias.
smoke = SMOKE.read_text(encoding="utf-8")
assert "bridge_metrics_check.py" in smoke and "/run/rc-geradores/bridge-*-status.json" in smoke
assert "METRICS_RC -ne 3" in smoke, "bridge legada (codigo 3) nao pode falhar o smoke"
assert "METRICS_RC -ne 1" not in smoke, "codigo 1 (violacao/traceback) nunca pode ser ignorado"
assert "--require-bridge-metrics" in smoke and "--require-v1" in smoke
# O documento descreve cada campo validado.
doc = DOC.read_text(encoding="utf-8")
for field in ("metricsVersion", "loopLagMs", "fdLimit", "rejectedQueueFull", "framingError", "consecutiveFailures", "rapidClients", "closedIdle"):
    assert re.search(r"`[^`]*\b" + field + r"\b[^`]*`", doc), f"campo {field} sem documentacao no contrato"

print("RC Geradores bridge metrics contract: OK")

# FAB-0109 M16: prazos float do ambiente da bridge validados (processo separado).
from pathlib import Path as _Fab0109Path  # noqa: E402

_fab0109 = subprocess.run(
    [sys.executable, str(_Fab0109Path(__file__).resolve().parent / "bridge_env_floats.py")],
    cwd=_Fab0109Path(__file__).resolve().parents[1], stdout=subprocess.PIPE,
    stderr=subprocess.STDOUT, text=True, timeout=600, check=False,
)
assert _fab0109.returncode == 0, _fab0109.stdout
print("Prazos float da bridge validados (FAB-0109 M16): OK")

# FAB-0114: sessão meio-morta de outro IP não bloqueia a reconexão do modem (processo separado).
_fab0114 = subprocess.run(
    [sys.executable, str(Path(__file__).resolve().parent / "bridge_stale_session_takeover.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    text=True, timeout=180, check=False,
)
assert _fab0114.returncode == 0, _fab0114.stdout
print("Sessão meio-morta não bloqueia reconexão do modem (FAB-0114): OK")
