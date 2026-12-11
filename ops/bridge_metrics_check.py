#!/usr/bin/env python3
"""Valida as metricas da bridge no arquivo de status (contrato v1, RCG-07 FAB-0091).

Contrato: docs/technical/BRIDGE_METRICS_CONTRACT.md. O codigo da bridge (E01) publica;
este verificador e usado pelo ops/vm-smoke.sh e pelo teste
backend/tests/bridge_metrics_contract.py. Somente leitura.

Uso: bridge_metrics_check.py [--now EPOCH] STATUS.json [STATUS-instancia.json ...]
Saida: 0 = contrato atendido; 1 = violacao ou erro interno (sempre falha; linhas
ERRO); 3 = status sem metricas (bridge anterior ao contrato: compatibilidade
operacional, NAO e evidencia do contrato v1; com --require-v1 vira 1).
Linhas ALERTA nao falham. Qualquer excecao vira ERRO e codigo 1.
"""

from __future__ import annotations

import json
import math
import re
import sys
import time

CONTRACT_VERSION = 1
MAX_STATUS_AGE_S = 60          # H09: frescor do status
FUTURE_TOLERANCE_S = 5         # relogio: status "do futuro" alem disso e invalido
FD_BUDGET = 0.75               # H12: pico <= 75% dos FDs efetivos
LOOP_LAG_P95_MS = 20           # H08
LOOP_LAG_MAX_MS = 150          # H08
# Credenciais: substring (nunca ha contador legitimo com esses nomes).
FORBIDDEN_KEY_PARTS = ("password", "senha", "secret", "token", "credential", "accesscode")
# Payload/quadro: SEGMENTO exato do nome (camelCase, snake_case, kebab ou ponto), para nao
# reprovar contadores como rtuDiscardedFrames/rtuStaleFrames (FAB-0095: falso positivo no
# vm-smoke da 6e23bb80). "frames" (plural) e contagem; "frame" (singular) e conteudo.
FORBIDDEN_KEY_SEGMENTS = frozenset((
    "payload", "payloads", "frame", "raw", "pdu", "pdus", "hex",
    "rawhex", "rawframe", "rawpdu", "payloadhex", "framehex",
))

PROCESS_KEYS = ("startedAt", "fds", "fdLimit", "tasks", "rssBytes", "loopLagMs", "statusWriteMs", "reloads", "reloadErrors")
PORT_KEYS = ("sessions", "requests", "queue", "latencyMs", "lastValidResponseAt", "rapidClients")
SESSION_KEYS = ("accepted", "rejected", "replaced", "closedFin", "closedRst", "closedIdle")
REJECT_KEYS = ("allowlist", "rateLimit", "activeProtected", "identity", "other")
REQUEST_KEYS = ("total", "ok", "exception", "timeout", "expired", "rejectedQueueFull", "framingError")
QUEUE_KEYS = ("depth", "max", "limit", "waitMsP95")
UNIT_KEYS = ("unit", "requests", "ok", "exception", "timeout", "crcError", "lastOkAt", "consecutiveFailures", "backoffUntil")
PCT_KEYS = ("p50", "p95", "max")


class Report:
    def __init__(self) -> None:
        self.errors: list[str] = []
        self.alerts: list[str] = []

    def error(self, msg: str) -> None:
        self.errors.append(msg)

    def alert(self, msg: str) -> None:
        self.alerts.append(msg)


def is_count(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def is_number(value) -> bool:
    return (
        isinstance(value, (int, float)) and not isinstance(value, bool)
        and math.isfinite(value) and value >= 0
    )


def nullable(obj: dict, key: str, check, where: str, rep: Report, kind: str) -> None:
    value = obj.get(key)
    if value is not None and not check(value):
        rep.error(f"{where}.{key}: deve ser {kind} ou null (recebido {value!r})")


def key_segments(key) -> list[str]:
    """Segmentos minusculos do nome: lastPayloadHex -> [last, payload, hex];
    rtu_stale_frames -> [rtu, stale, frames]; lastRTUFrame -> [last, rtu, frame]."""
    return [part.lower() for part in re.findall(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+", str(key))]


def forbidden_key(key) -> bool:
    low = str(key).lower().replace("_", "").replace("-", "").replace(".", "")
    if any(part in low for part in FORBIDDEN_KEY_PARTS):
        return True
    return any(segment in FORBIDDEN_KEY_SEGMENTS for segment in key_segments(key))


def scan_forbidden(node, path: str, rep: Report) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            if forbidden_key(key):
                rep.error(f"{path}.{key}: chave proibida no status (credencial ou payload)")
            scan_forbidden(value, f"{path}.{key}", rep)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            scan_forbidden(value, f"{path}[{index}]", rep)


def need(obj, keys, where: str, rep: Report) -> bool:
    if not isinstance(obj, dict):
        rep.error(f"{where}: ausente ou nao e objeto")
        return False
    missing = [k for k in keys if k not in obj]
    if missing:
        rep.error(f"{where}: campos ausentes {missing}")
        return False
    return True


def counts(obj: dict, keys, where: str, rep: Report) -> None:
    for key in keys:
        if not is_count(obj.get(key)):
            rep.error(f"{where}.{key}: contador deve ser inteiro >= 0")


def percentiles(obj, where: str, rep: Report) -> None:
    if need(obj, PCT_KEYS, where, rep):
        for key in PCT_KEYS:
            if obj[key] is not None and not is_number(obj[key]):
                rep.error(f"{where}.{key}: deve ser numero >= 0 ou null")
        if all(is_number(obj[k]) for k in PCT_KEYS) and not obj["p50"] <= obj["p95"] <= obj["max"]:
            rep.error(f"{where}: percentis fora de ordem (p50 <= p95 <= max)")


def check_status(status: dict, label: str, now: float, rep: Report) -> None:
    updated = status.get("updatedAt")
    if not is_number(updated) or now - updated > MAX_STATUS_AGE_S:
        rep.error(f"{label}: status desatualizado (updatedAt={updated}; limite {MAX_STATUS_AGE_S} s)")
    elif updated - now > FUTURE_TOLERANCE_S:
        rep.error(f"{label}: updatedAt {updated} no futuro (tolerancia {FUTURE_TOLERANCE_S} s)")
    version = status.get("metricsVersion")
    if type(version) is not int or version != CONTRACT_VERSION:  # True == 1 em Python: bool nao vale
        rep.error(f"{label}: metricsVersion {version!r} diferente de {CONTRACT_VERSION} (inteiro)")
        return
    scan_forbidden(status, label, rep)
    if "instance" not in status:
        rep.error(f"{label}: campo instance ausente (string ou null)")
    nullable(status, "instance", lambda v: isinstance(v, str) and v != "", label, rep, "texto nao vazio")

    proc = status.get("process")
    if need(proc, PROCESS_KEYS, f"{label}.process", rep):
        counts(proc, ("startedAt", "fds", "fdLimit", "tasks", "rssBytes", "reloads", "reloadErrors"), f"{label}.process", rep)
        if is_count(proc.get("fdLimit")) and proc["fdLimit"] == 0:
            rep.error(f"{label}.process.fdLimit: deve ser > 0")
        if is_count(proc.get("startedAt")):
            if proc["startedAt"] == 0 or proc["startedAt"] - now > FUTURE_TOLERANCE_S:
                rep.error(f"{label}.process.startedAt {proc['startedAt']} invalido (zero ou no futuro)")
            elif is_number(updated) and proc["startedAt"] > updated + FUTURE_TOLERANCE_S:
                rep.error(f"{label}.process.startedAt posterior ao updatedAt")
        percentiles(proc["loopLagMs"], f"{label}.process.loopLagMs", rep)
        percentiles(proc["statusWriteMs"], f"{label}.process.statusWriteMs", rep)
        if is_count(proc.get("fds")) and is_count(proc.get("fdLimit")) and proc["fdLimit"] > 0:
            if proc["fds"] > proc["fdLimit"] * FD_BUDGET:
                rep.error(f"{label}: FDs {proc['fds']} acima de {int(FD_BUDGET * 100)}% do limite {proc['fdLimit']}")
        lag = proc.get("loopLagMs") or {}
        if is_number(lag.get("p95")) and lag["p95"] >= LOOP_LAG_P95_MS:
            rep.alert(f"{label}: atraso do loop p95 {lag['p95']} ms (H08 < {LOOP_LAG_P95_MS})")
        if is_number(lag.get("max")) and lag["max"] >= LOOP_LAG_MAX_MS:
            rep.alert(f"{label}: atraso do loop max {lag['max']} ms (H08 < {LOOP_LAG_MAX_MS})")
        if is_count(proc.get("reloadErrors")) and proc["reloadErrors"] > 0:
            rep.alert(f"{label}: {proc['reloadErrors']} reload(s) de configuracao com erro")

    ports = status.get("ports")
    if not isinstance(ports, list) or not ports:
        rep.error(f"{label}.ports: ausente, vazio ou nao e lista (contrato v1 exige as portas da instancia)")
        return
    for item in ports:
        if not isinstance(item, dict):
            rep.error(f"{label}.ports: item invalido {item!r}")
            continue
        port = item.get("remotePort")
        if not is_count(port) or not 1 <= port <= 65535:
            rep.error(f"{label}.ports: remotePort invalido {port!r}")
            continue
        where = f"{label}.port[{port}]"
        metrics = item.get("metrics")
        if not need(metrics, PORT_KEYS, f"{where}.metrics", rep):
            continue
        if need(metrics["sessions"], SESSION_KEYS, f"{where}.sessions", rep):
            counts(metrics["sessions"], [k for k in SESSION_KEYS if k != "rejected"], f"{where}.sessions", rep)
            if need(metrics["sessions"]["rejected"], REJECT_KEYS, f"{where}.sessions.rejected", rep):
                counts(metrics["sessions"]["rejected"], REJECT_KEYS, f"{where}.sessions.rejected", rep)
        req = metrics["requests"]
        if need(req, REQUEST_KEYS, f"{where}.requests", rep):
            counts(req, REQUEST_KEYS, f"{where}.requests", rep)
            if all(is_count(req[k]) for k in REQUEST_KEYS):
                done = sum(req[k] for k in REQUEST_KEYS if k != "total")
                if done > req["total"]:
                    rep.error(f"{where}.requests: resultados ({done}) maiores que total ({req['total']})")
        queue = metrics["queue"]
        if need(queue, QUEUE_KEYS, f"{where}.queue", rep):
            counts(queue, ("depth", "max", "limit"), f"{where}.queue", rep)
            if is_count(queue.get("limit")) and (queue["limit"] == 0 or queue["limit"] > 8):
                rep.error(f"{where}.queue.limit {queue['limit']}: fila deve ser finita e <= 8 (H06)")
            if is_count(queue.get("depth")) and is_count(queue.get("limit")) and queue["depth"] > queue["limit"]:
                rep.error(f"{where}.queue: profundidade {queue['depth']} acima do limite {queue['limit']}")
            nullable(queue, "waitMsP95", is_number, f"{where}.queue", rep, "numero >= 0")
        percentiles(metrics["latencyMs"], f"{where}.latencyMs", rep)
        nullable(metrics, "lastValidResponseAt", is_count, where, rep, "epoch inteiro")
        if not is_count(metrics.get("rapidClients")):
            rep.error(f"{where}.rapidClients: contador deve ser inteiro >= 0")
        units = item.get("units")
        if not isinstance(units, list):
            rep.error(f"{where}.units: ausente (metricas por controladora)")
            continue
        seen = set()
        for unit in units:
            if not isinstance(unit, dict):
                rep.error(f"{where}.units: item invalido {unit!r}")
                continue
            if need(unit, UNIT_KEYS, f"{where}.unit", rep):
                uwhere = f"{where}.unit[{unit.get('unit')}]"
                counts(unit, ("unit", "requests", "ok", "exception", "timeout", "crcError", "consecutiveFailures"), uwhere, rep)
                nullable(unit, "lastOkAt", is_count, uwhere, rep, "epoch inteiro")
                nullable(unit, "backoffUntil", is_number, uwhere, rep, "epoch")
                if is_count(unit.get("unit")) and not 0 <= unit["unit"] <= 255:
                    rep.error(f"{uwhere}: Unit Modbus fora de 0..255")
                seen.add(unit.get("unit"))
        generators = item.get("generators") or []
        if not isinstance(generators, list):
            rep.error(f"{where}.generators: nao e lista")
            generators = []
        for generator in generators:
            if not isinstance(generator, dict):
                rep.error(f"{where}.generators: item invalido {generator!r}")
            elif generator.get("unit") not in seen:
                rep.error(f"{where}: gerador {generator.get('tag')} (Unit {generator.get('unit')}) sem metricas por controladora")


def _reject_constant(name: str):
    """O json do Python aceita NaN/Infinity/-Infinity por padrao; o contrato nao."""
    raise ValueError(f"{name} nao e numero JSON valido (NaN/Infinity proibidos)")


def main(argv: list[str]) -> int:
    now = time.time()
    require_v1 = False
    while argv and argv[0] in ("--now", "--require-v1"):
        if argv[0] == "--require-v1":
            require_v1, argv = True, argv[1:]
        else:
            now, argv = float(argv[1]), argv[2:]
    if not argv:
        print("uso: bridge_metrics_check.py [--now EPOCH] STATUS.json [...]", file=sys.stderr)
        return 2
    rep = Report()
    legacy = 0
    owners: dict[int, str] = {}
    for path in argv:
        try:
            with open(path, encoding="utf-8") as handle:
                status = json.load(handle, parse_constant=_reject_constant)
        except (OSError, ValueError) as exc:
            rep.error(f"{path}: status ilegivel: {type(exc).__name__}: {exc}")
            continue
        if not isinstance(status, dict):
            rep.error(f"{path}: status nao e objeto JSON")
            continue
        label = status.get("instance") or path
        if "metricsVersion" not in status:
            legacy += 1
            if require_v1:
                rep.error(f"{label}: sem metricsVersion (bridge anterior ao contrato v1; --require-v1)")
            continue
        check_status(status, str(label), now, rep)
        for item in status.get("ports") if isinstance(status.get("ports"), list) else []:
            port = item.get("remotePort") if isinstance(item, dict) else None
            if port is None:
                continue
            if port in owners:
                rep.error(f"porta {port} publicada por duas instancias ({owners[port]} e {label})")
            owners[port] = str(label)
    for line in rep.alerts:
        print(f"ALERTA {line}")
    for line in rep.errors:
        print(f"ERRO {line}")
    if rep.errors:
        return 1
    if legacy == len(argv):
        print("INFO status sem metricsVersion: bridge anterior ao contrato de metricas v1")
        return 3
    print(f"OK metricas v1 conferidas em {len(argv) - legacy} arquivo(s) de status")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except SystemExit:
        raise
    except BaseException as exc:  # qualquer falha interna e ERRO (o vm-smoke nao pode ignorar)
        print(f"ERRO verificador de metricas falhou: {type(exc).__name__}: {exc}")
        sys.exit(1)
