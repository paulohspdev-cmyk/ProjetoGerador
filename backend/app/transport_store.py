import json
import math
import os
import time

from . import db
from .binding_store import BindingStoreError, load_runtime_bindings


def _env_float(name: str, default: float, low: float, high: float) -> float:
    """Mesma leitura de bridge._env_float (FAB-0109 M16): inválido/não finito -> padrão."""
    raw = str(os.environ.get(name, "") or "").strip()
    try:
        value = float(raw) if raw else float(default)
    except ValueError:
        value = float(default)
    if not math.isfinite(value):
        value = float(default)
    return min(high, max(low, value))


def _bridge_timeout_s() -> float:
    return _env_float("RC_RAPID_BRIDGE_TIMEOUT", 4.0, 0.5, 30.0)


BRIDGE_TIMEOUT_MS = max(500, int(_bridge_timeout_s() * 1000))
# FAB-0109 M4 (Q01 rev 73): o padrão do timeout do Rapid cobre o PIOR CASO da bridge + folga.
# Cálculo (fórmulas de bridge_worst_case_ms, envs padrão): MBAP = fila (RC_BRIDGE_QUEUE_TIMEOUT,
# padrão = timeout = 4 s) + timeout (4 s) = 8 s -> padrão 9 s. RTU = fila 4 + drenagem
# max(1, 4 + 2 x 0,3) + 4 = 12,6 s -> 13,6 s por gerador (default_timeout_ms). Antes: 5,5 s,
# abaixo dos dois. Teto 30 s (mesma faixa aceita em set_transport_config). Configuração já
# gravada não muda: segue sinalizada por rapidTimeoutBelowBridgeWorstCase.
# Q01 rev 74: a faixa aceita da bridge vai além do teto (RC_RAPID_BRIDGE_TIMEOUT=30 +
# RC_BRIDGE_QUEUE_TIMEOUT=60 = 90 s). Nesse caso nenhum timeout do Rapid cobre o pior caso:
# validate_for_transport (chamado pelo provisionamento) RECUSA provisionar com timeout efetivo
# <= pior caso e diz o que reduzir. Para caber: MBAP fila + timeout <= 29 s; RTU fila +
# max(1, t + 2 x silêncio) + t <= 29 s.
DEVICE_TIMEOUT_MARGIN_MS = 1000
DEVICE_TIMEOUT_MAX_MS = 30000
DEFAULT_POLL_DELAY_MS = max(
    100,
    int(os.environ.get("RC_MODBUS_POLL_DELAY_MS", "100")),
)


def _env_int(name: str, default: int, low: int, high: int) -> int:
    """Mesma leitura de bridge._env_int (inválido -> padrão; limitado à faixa)."""
    try:
        value = int(os.environ.get(name, "") or default)
    except ValueError:
        value = default
    return min(high, max(low, value))


def _mbap_worst_case_ms() -> int:
    timeout_s = _bridge_timeout_s()
    queue_s = float(_env_int("RC_BRIDGE_QUEUE_TIMEOUT", int(max(1, timeout_s)), 1, 60))
    return int(math.ceil(round((queue_s + timeout_s) * 1000, 3)))


DEFAULT_DEVICE_TIMEOUT_MS = min(DEVICE_TIMEOUT_MAX_MS, max(
    BRIDGE_TIMEOUT_MS + 1000,
    _mbap_worst_case_ms() + DEVICE_TIMEOUT_MARGIN_MS,
    _env_int("RC_MODBUS_DEVICE_TIMEOUT_MS", 0, 0, DEVICE_TIMEOUT_MAX_MS),
))


def _remote_framing(generator: dict) -> str:
    from .controller_library import pack_for_model  # import tardio: evita ciclo no boot

    pack = pack_for_model(str(generator.get("controller_model") or "")) or {}
    return str(pack.get("reverseTcpFraming") or "modbus_tcp").strip().lower()


def bridge_worst_case_ms(generator: dict | None) -> int | None:
    """FAB-0109 M4: pior caso de resposta da bridge a uma leitura local do Rapid.

    Só ``reverse_tcp`` passa pela bridge (os demais transportes: None). Mesmas fórmulas e envs
    da bridge (bridge.py / bridge_runtime.py):
    - MBAP: espera na fila da porta (RC_BRIDGE_QUEUE_TIMEOUT) + timeout da requisição;
    - RTU (pack com reverseTcpFraming=modbus_rtu): fila + drenagem até silêncio
      (max(1, timeout + 2 x silêncio)) + timeout, com RC_RAPID_BRIDGE_TIMEOUT_<porta>.
    O drain de envio (RC_BRIDGE_DRAIN_TIMEOUT) não entra: vencido, a sessão é encerrada e o
    Rapid recebe falha, não uma resposta atrasada.
    """
    generator = generator or {}
    if str(generator.get("transport") or "reverse_tcp") != "reverse_tcp":
        return None
    timeout_s = _bridge_timeout_s()
    queue_s = float(_env_int("RC_BRIDGE_QUEUE_TIMEOUT", int(max(1, timeout_s)), 1, 60))
    if _remote_framing(generator) == "modbus_rtu":
        port = int(generator.get("listen_port") or 0)
        raw = str(os.environ.get(f"RC_RAPID_BRIDGE_TIMEOUT_{port}", "")).strip()
        try:
            rtu_timeout = float(raw) if raw else timeout_s
        except ValueError:
            rtu_timeout = timeout_s
        if not (math.isfinite(rtu_timeout) and 0.5 <= rtu_timeout <= 30.0):
            rtu_timeout = timeout_s  # a bridge recusa abrir a porta com esse valor
        quiet = _env_float("RC_RAPID_RTU_QUIET_MS", 300.0, 50.0, 2000.0) / 1000.0
        worst = queue_s + max(1.0, rtu_timeout + 2 * quiet) + rtu_timeout
    else:
        worst = queue_s + timeout_s
    return int(math.ceil(round(worst * 1000, 3)))


def default_timeout_ms(generator: dict | None) -> int:
    """Padrão do timeout do Rapid para o gerador: pior caso da bridge + folga (teto 30 s)."""
    worst = bridge_worst_case_ms(generator) if generator else None
    if worst is None:
        return DEFAULT_DEVICE_TIMEOUT_MS
    return min(DEVICE_TIMEOUT_MAX_MS, max(DEFAULT_DEVICE_TIMEOUT_MS, worst + DEVICE_TIMEOUT_MARGIN_MS))


def _generator_row(generator_id: str) -> dict | None:
    with db.connect() as conn:
        row = conn.execute(
            "SELECT id,transport,listen_port,controller_model FROM generators WHERE id=?",
            (generator_id,),
        ).fetchone()
    return dict(row) if row else None


def _with_worst_case(config: dict, generator: dict | None) -> dict:
    worst = bridge_worst_case_ms(generator) if generator else None
    effective = int(config.get("timeoutMs") or default_timeout_ms(generator))
    return {
        **config,
        "bridgeWorstCaseMs": worst,
        "rapidTimeoutBelowBridgeWorstCase": bool(worst is not None and effective <= worst),
    }


def init_transport_db():
    with db.connect() as conn:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS generator_transport_config(
                generator_id TEXT PRIMARY KEY,
                config_json TEXT NOT NULL DEFAULT '{}',
                updated_by TEXT NOT NULL DEFAULT 'system',
                updated_at INTEGER NOT NULL,
                FOREIGN KEY(generator_id) REFERENCES generators(id) ON DELETE CASCADE
            )"""
        )


def _defaults(generator: dict | None = None):
    return {
        "timeoutMs": default_timeout_ms(generator),
        "pollDelayMs": DEFAULT_POLL_DELAY_MS,
    }


def get_transport_config(generator_id: str):
    init_transport_db()
    with db.connect() as conn:
        row = conn.execute(
            "SELECT * FROM generator_transport_config WHERE generator_id=?",
            (generator_id,),
        ).fetchone()
    generator = _generator_row(generator_id)
    if not row:
        return _with_worst_case(_defaults(generator), generator)
    try:
        stored = json.loads(row["config_json"] or "{}")
        if not isinstance(stored, dict):
            stored = {}
    except Exception:
        stored = {}
    return _with_worst_case({**_defaults(generator), **stored}, generator)


def _assert_not_actively_bound(generator_id: str) -> None:
    try:
        bindings = load_runtime_bindings()
    except BindingStoreError as exc:
        raise ValueError(
            "Configuração de transporte bloqueada: bindings Rapid estão inválidos ou corrompidos"
        ) from exc
    if any(str(item.get("generator_id") or "") == generator_id for item in bindings):
        raise ValueError(
            "Gerador está provisionado no motor de telemetria. Retire/reconfigure pelo ciclo de vida "
            "industrial antes de alterar parâmetros de transporte; gravação isolada foi recusada "
            "para evitar divergência entre SQLite e Rapid."
        )


def set_transport_config(generator_id: str, config: dict, actor: str):
    init_transport_db()
    with db.connect() as conn:
        exists = conn.execute("SELECT 1 FROM generators WHERE id=?", (generator_id,)).fetchone()
    if not exists:
        raise ValueError("Gerador não encontrado")

    _assert_not_actively_bound(generator_id)

    allowed = {
        "baudRate", "dataBits", "parity", "stopBits", "dtrEnable", "rtsEnable",
        "tcpPort", "host", "transMode", "timeoutMs", "pollDelayMs"
    }
    clean = {key: value for key, value in (config or {}).items() if key in allowed and value is not None}

    if "timeoutMs" in clean:
        timeout_ms = int(clean["timeoutMs"])
        if not 1000 <= timeout_ms <= 30000:
            raise ValueError("timeoutMs deve ficar entre 1000 e 30000 ms")
        if timeout_ms <= BRIDGE_TIMEOUT_MS:
            raise ValueError(
                f"timeoutMs deve ser maior que o timeout da bridge ({BRIDGE_TIMEOUT_MS} ms)"
            )
        worst = bridge_worst_case_ms(_generator_row(generator_id))
        if worst is not None and timeout_ms <= worst:
            raise ValueError(
                f"timeoutMs deve ser maior que o pior caso da bridge para este gerador "
                f"({worst} ms: espera na fila + timeout, mais a drenagem no RTU)"
            )
        clean["timeoutMs"] = timeout_ms
    if "pollDelayMs" in clean:
        poll_delay_ms = int(clean["pollDelayMs"])
        if not 100 <= poll_delay_ms <= 60000:
            raise ValueError("pollDelayMs deve ficar entre 100 e 60000 ms")
        clean["pollDelayMs"] = poll_delay_ms

    now = int(time.time())
    with db.connect() as conn:
        conn.execute(
            """INSERT INTO generator_transport_config(generator_id,config_json,updated_by,updated_at) VALUES (?,?,?,?)
               ON CONFLICT(generator_id) DO UPDATE SET config_json=excluded.config_json,updated_by=excluded.updated_by,updated_at=excluded.updated_at""",
            (generator_id, json.dumps(clean, ensure_ascii=False), actor, now),
        )
    db.add_audit(actor, "update", "transport_config", generator_id, ",".join(sorted(clean.keys())))
    return {**_defaults(_generator_row(generator_id)), **clean}


def validate_for_transport(generator: dict, config: dict):
    transport = generator.get("transport")
    if transport == "reverse_tcp":
        port = int(generator.get("listen_port") or 0)
        if not 1 <= port <= 65535:
            raise ValueError("TCP reverso exige porta de escuta válida")
        local_offset = int(os.environ.get("RC_RAPID_LOCAL_OFFSET", "10000"))
        local_port = port + local_offset
        if local_offset <= 0 or not 1 <= local_port <= 65535:
            raise ValueError(
                "TCP reverso gera porta local inválida: "
                f"remote={port} offset={local_offset} local={local_port}"
            )
    elif transport in {"modbus_tcp_direct", "rtu_over_tcp"}:
        host = str(generator.get("host") or config.get("host") or "").strip()
        port = int(generator.get("listen_port") or config.get("tcpPort") or 502)
        if not host:
            raise ValueError("Transporte TCP direto exige host/IP")
        if not 1 <= port <= 65535:
            raise ValueError("Transporte TCP direto exige porta válida")
    elif transport == "modbus_rtu_serial":
        port_name = str(generator.get("host") or config.get("host") or "").strip()
        if not port_name:
            raise ValueError("Serial exige dispositivo, por exemplo /dev/ttyUSB0")
        baud = int(config.get("baudRate") or 0)
        if baud <= 0:
            raise ValueError("Serial exige baudRate explícito")
        if str(config.get("parity") or "") not in {"None", "Even", "Odd", "Mark", "Space"}:
            raise ValueError("Serial exige parity explícita: None, Even, Odd, Mark ou Space")
        if str(config.get("stopBits") or "") not in {"One", "Two", "OnePointFive"}:
            raise ValueError("Serial exige stopBits explícito")
    else:
        raise ValueError(f"Transporte não suportado: {transport}")

    timeout_ms = int(config.get("timeoutMs") or default_timeout_ms(generator))
    worst = bridge_worst_case_ms(generator)
    if worst is not None and timeout_ms <= worst:
        if worst + DEVICE_TIMEOUT_MARGIN_MS > DEVICE_TIMEOUT_MAX_MS:
            raise ValueError(
                f"Pior caso da bridge ({worst} ms) "
                f"excede o teto do timeout do Rapid ({DEVICE_TIMEOUT_MAX_MS} ms): reduza "
                "RC_BRIDGE_QUEUE_TIMEOUT / RC_RAPID_BRIDGE_TIMEOUT (ou RC_RAPID_BRIDGE_TIMEOUT_<porta>) "
                f"até pior caso + {DEVICE_TIMEOUT_MARGIN_MS} ms <= {DEVICE_TIMEOUT_MAX_MS} ms; "
                "provisionamento recusado"
            )
        raise ValueError(
            f"timeoutMs do Rapid ({timeout_ms} ms) não cobre o pior caso da bridge ({worst} ms); "
            f"grave timeoutMs > {worst} na configuração de transporte; provisionamento recusado"
        )
    if timeout_ms <= BRIDGE_TIMEOUT_MS:
        raise ValueError(
            f"timeoutMs do Rapid deve ser maior que o timeout da bridge ({BRIDGE_TIMEOUT_MS} ms)"
        )
    return True
