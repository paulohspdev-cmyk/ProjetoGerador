import json
import math
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from datetime import datetime, timedelta, timezone

from . import binding_store
from .binding_store import load_runtime_bindings
from .config import (
    BRIDGE_STATUS_FILE,
    RAPID_CACHE_TTL,
    RAPID_COMM_CONFIG,
    RAPID_READER_DLL,
)
from .controller_library import pack_for_model
from .power_topology import resolve_power_topology
from . import db, ig4_prod, ibcom_web, ignt_basebox, il4_amf25, icnt
from .production_guard import production_mode

_cache = {"at": 0.0, "channels": {}, "error": "", "requested": set()}
# Q01 R2 #293: amostra POR CANAL, cada uma com o próprio carimbo ("at" = epoch do fim do
# reader que a produziu). Um lote novo só sobrescreve os canais que leu; erro não apaga
# nada. Canal lido sem valor fica {"defined": False, "at": ...} (coberto, sem dado).
_channel_store: dict[int, dict] = {}
_cache_lock = threading.Lock()
_collector_cache = {"at": 0.0, "error": ""}
_collector_lock = threading.Lock()
_collector_inflight = False
# Incidente FAB-0071 (convoy): nenhum lock é segurado durante subprocessos. Um único
# líder consulta; quem chega durante a consulta recebe o último resultado conhecido.
_reader_inflight = threading.Event()
_reader_launches = 0


def _env_seconds(name: str, default: float, minimum: float, maximum: float) -> float:
    """Prazo/intervalo em segundos vindo do ambiente, sempre finito e dentro de [minimum, maximum].

    FAB-0106 (Q01 rev 53): ``float("inf")`` era aceito e ``Thread.join``/``Event.wait`` lançam
    OverflowError com prazos acima de ~9,2e9 s; valor não numérico derrubava o import da API.
    Valor inválido ou não finito volta ao padrão, com alerta.
    """
    raw = os.environ.get(name)
    value = float(default)
    if raw is not None and raw.strip():
        try:
            parsed = float(raw)
        except ValueError:
            parsed = math.nan
        if math.isfinite(parsed):
            value = parsed
        elif (name, raw) not in _ENV_WARNED:
            # FAB-0109 M16: também lido no caminho da telemetria; alerta uma vez por valor.
            _ENV_WARNED.add((name, raw))
            print(f"[rapid] ALERTA: {name}={raw!r} inválido; usando {default:g}s", flush=True)
    return min(float(maximum), max(float(minimum), value))


_ENV_WARNED: set[tuple[str, str]] = set()


# Idade máxima de uma amostra do reader para ainda valer como leitura atual. O carimbo é o
# instante real da amostra (fim do reader), nunca o instante em que o cache foi servido.
RAPID_SAMPLE_MAX_AGE = _env_seconds("RC_RAPID_SAMPLE_MAX_AGE_SECONDS", 15.0, 1.0, 3600.0)
READER_BUSY_ERROR = "Motor de telemetria em consulta; sem dado ainda"
# Q01 R3 #293: 1ª verificação do coletor ainda em curso (cold start) = estado pendente, não
# falha: não comprova frescor, mas também não pode virar stale/COMM_LOSS.
COLLECTOR_PENDING_ERROR = "Verificação do coletor Rapid em andamento; frescor não comprovado"


def _collector_error():
    """Fail closed in production: Server cache alone cannot prove collection."""
    global _collector_inflight
    if not production_mode():
        return ""
    with _collector_lock:
        now = time.monotonic()
        if _collector_cache["at"] and (now - _collector_cache["at"] < 1.0 or _collector_inflight):
            return _collector_cache["error"]
        if _collector_inflight:  # 1ª consulta ainda em curso: não espera o systemctl
            return COLLECTOR_PENDING_ERROR
        _collector_inflight = True
    try:
        proc = subprocess.run(
            ["systemctl", "is-active", "scadacomm6.service"],
            capture_output=True, text=True, timeout=1.0, check=False,
        )
        error = "" if proc.returncode == 0 and proc.stdout.strip() == "active" else "Coletor Rapid indisponível; cache do Server não comprova telemetria atual"
    except (OSError, subprocess.TimeoutExpired):
        error = "Não foi possível verificar o coletor Rapid; frescor não comprovado"
    finally:
        with _collector_lock:
            _collector_inflight = False
    with _collector_lock:
        _collector_cache.update(at=time.monotonic(), error=error)
    return error


# FAB-0097 R1: janela de mutação anunciada pelo provisionador (rapid/provisioning/rapid_apply.py)
# enquanto reinicia o mínimo necessário. Dentro dela, Server/Comm reiniciando por plano não viram
# falha do parque: o reader indisponível é substituído pelas amostras já coletadas (cada uma com o
# próprio carimbo) e o coletor parado não vira erro. A frescura continua valendo: amostra mais
# velha que RAPID_SAMPLE_MAX_AGE e sessão de device expirada seguem stale. Janela vencida, maior
# que o teto ou ilegível é ignorada (regras normais).
RAPID_MUTATION_FILE = Path(
    os.environ.get("RC_RAPID_MUTATION_FILE", "/run/rc-geradores/rapid-mutation.json")
)
RAPID_MUTATION_MAX_SECONDS = 120
_mutation_unreadable_warned = False


def _mutation_window():
    global _mutation_unreadable_warned
    try:
        payload = json.loads(RAPID_MUTATION_FILE.read_text(encoding="utf-8"))
    except PermissionError as exc:
        # FAB-0106 A7: antes engolido em silêncio; a janela nunca era vista em produção.
        if not _mutation_unreadable_warned:
            _mutation_unreadable_warned = True
            print(f"[rapid] ALERTA: janela de mutação ilegível ({exc}); verifique dono/modo", flush=True)
        return None
    except (OSError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    try:
        started = float(payload.get("startedAt"))
        deadline = float(payload.get("deadline"))
    except (TypeError, ValueError):
        return None
    now = time.time()
    if not (started <= now + 5 and now <= deadline and 0 < deadline - started <= RAPID_MUTATION_MAX_SECONDS):
        return None
    return payload


def _device_collection_at(generator):
    """Use the Communicator session time, never HTTP query time, in production."""
    if not production_mode():
        return None, ""
    device = int(generator.get("rapid_device_num") or 0)
    if device <= 0:
        return None, "Device Rapid não identificado"
    root = Path(os.environ.get("RC_RAPID_COMM_LOG_DIR", "/var/log/scada/ScadaComm/Log"))
    try:
        with (root / f"device{device:03d}.txt").open(encoding="utf-8-sig") as stream:
            header = stream.read(1024)
        fields = dict(line.split(":", 1) for line in header.splitlines() if ":" in line)
        fields = {key.strip(): value.strip() for key, value in fields.items()}
        if fields.get("Status") != "Normal":
            return None, "Sessão do device Rapid não está Normal"
        at = int(datetime.strptime(fields["Session time"], "%d/%m/%Y %H:%M:%S").timestamp())
        max_age = _env_seconds("RC_RAPID_DEVICE_STALE_SECONDS", 60.0, 5.0, 3600.0)
        if not 0 <= time.time() - at <= max_age:
            return at, "Sessão do device Rapid expirada; valores em cache"
        return at, ""
    except (OSError, ValueError, KeyError):
        return None, "Frescor da sessão do device Rapid não comprovado"

_COMAP_UNDEFINED = {-32768.0, 32768.0, -2147483648.0, 2147483648.0}
_DSE_16_UNDEFINED = {float(value) for value in range(0xFFF8, 0x10000)} | {
    float(value) for value in range(0x7FF8, 0x8000)
}
_DSE_32_UNDEFINED = {float(value) for value in range(0xFFFFFFF8, 0x100000000)} | {
    float(value) for value in range(0x7FFFFFF8, 0x80000000)
}
DSE_NAMED_ALARM_COUNT_KEY = "dse_named_alarm_count"
DSE_NAMED_ALARM_WORD_KEYS = tuple(f"dse_named_alarm_{offset}" for offset in range(1, 16))
DSE_NAMED_ALARM_KEYS = frozenset({DSE_NAMED_ALARM_COUNT_KEY, *DSE_NAMED_ALARM_WORD_KEYS})
# Bitfields/palavras de estado: todo valor 0..0xFFFF é válido (na page 154, 0xF = "unimplemented").
_DSE_STATUS_KEYS = {"controller_mode_raw", "controller_status_flags_raw", *DSE_NAMED_ALARM_KEYS}

_COMAP_SENTINEL_KEYS = {
    "fuel_rate",
    "coolant_temperature",
    "intake_temperature",
    "oil_pressure",
    "intake_pressure",
    "engine_load",
    "power_kw",
    "power_kvar",
    "power_kva",
    "power_factor",
    "mains_power_kw",
    "mains_power_kvar",
    "mains_power_factor",
    "battery_voltage",
    "alternator_voltage",
    "fuel_level",
    "maintenance_hours",
}
# RCG-08 F05-02: no InteliGen 200, 0x8000 (16 bits) e 0x80000000 (32 bits) = N/D, nunca número.
# Fonte: controllers/production/comap/inteligen-200/MODBUS_EXPORT.md ("Regras de segurança") e
# manifest.json ("notes"). Aqui entram os canais de medição do mapa do pack que ainda não estão em
# _COMAP_SENTINEL_KEYS, fora das palavras de estado *_raw. Vale só para os modelos
# cuja documentação confirma a regra; outros ComAp não são generalizados.
_IG200_MODELS = frozenset({"inteligen 200", "ig200", "ig 200", "comap inteligen 200"})
_IG200_SENTINEL_KEYS = frozenset({
    "rpm",
    "frequency",
    "voltage_l1",
    "voltage_l2",
    "voltage_l3",
    "voltage_l1_l2",
    "voltage_l2_l3",
    "voltage_l3_l1",
    "current_l1",
    "current_l2",
    "current_l3",
    "mains_frequency",
    "mains_voltage_l1",
    "mains_voltage_l2",
    "mains_voltage_l3",
    "mains_voltage_l1_l2",
    "mains_voltage_l2_l3",
    "mains_voltage_l3_l1",
    "nominal_voltage",
    "nominal_current",
    "nominal_power_kw",
    "number_starts",
    "genset_kwh",
    "run_hours",
})
RAPID_READER_TIMEOUT = _env_seconds("RC_RAPID_READER_TIMEOUT", 4.0, 1.0, 60.0)
BRIDGE_STATUS_STALE_SECONDS = _env_seconds("RC_BRIDGE_STATUS_STALE_SECONDS", 15.0, 5.0, 3600.0)
_CONTROLLER_HEALTH_KEYS = (
    "rpm",
    "battery_voltage",
    "controller_mode_raw",
    "engine_state_raw",
)

# Somente estas métricas podem sobreviver à perda de leitura no overlay do card.
# O histórico completo continua pertencendo ao Rapid SCADA.
_LAST_KNOWN_CARD_METRICS = {"fuel_level", "maintenance_hours", "run_hours"}


# FAB-0097 R2: o arquivo de bindings era relido e revalidado a cada overlay (~40 ms com 1000
# geradores). Agora só é relido quando muda (inode/mtime/tamanho: o provisionador grava com
# os.replace) ou a cada BINDINGS_RECHECK_SECONDS. Arquivo inválido continua levantando erro a
# cada chamada (nunca fica em cache). A lista devolvida é nova; os dicts são compartilhados e
# devem ser tratados como somente leitura (todos os chamadores atuais apenas leem).
BINDINGS_RECHECK_SECONDS = _env_seconds("RC_RAPID_BINDINGS_RECHECK_SECONDS", 60.0, 1.0, 3600.0)
_bindings_cache: dict = {"signature": None, "items": None, "loaded_at": 0.0}
_bindings_cache_lock = threading.Lock()
bindings_cache_stats = {"loads": 0, "hits": 0}


def _bindings_signature():
    try:
        stat = Path(binding_store.RAPID_BINDINGS_FILE).stat()
    except FileNotFoundError:
        return ("absent",)
    except OSError:
        return None
    return (stat.st_ino, stat.st_mtime_ns, stat.st_size)


def load_bindings():
    """Bindings ausentes significam VM ainda não provisionada; corrupção é erro real."""
    signature = _bindings_signature()
    now = time.monotonic()
    with _bindings_cache_lock:
        if (
            signature is not None
            and _bindings_cache["items"] is not None
            and _bindings_cache["signature"] == signature
            and now - _bindings_cache["loaded_at"] < BINDINGS_RECHECK_SECONDS
        ):
            bindings_cache_stats["hits"] += 1
            return list(_bindings_cache["items"])
    items = load_runtime_bindings()
    with _bindings_cache_lock:
        _bindings_cache.update(signature=signature, items=list(items), loaded_at=now)
        bindings_cache_stats["loads"] += 1
    return list(items)


def invalidate_bindings_cache() -> None:
    with _bindings_cache_lock:
        _bindings_cache.update(signature=None, items=None, loaded_at=0.0)


def _binding_identity_matches(generator, item):
    return (
        str(item.get("controller_type", "")).upper()
        == str(generator.get("controller_type", "")).upper()
        and str(item.get("controller_model", "")).strip().lower()
        == str(generator.get("controller_model", "")).strip().lower()
        and str(item.get("transport") or "") == str(generator.get("transport") or "")
        and int(item.get("listen_port") or 0) == int(generator.get("listen_port") or 0)
        and int(item.get("modbus_unit") or 0) == int(generator.get("modbus_unit") or 0)
        and (
            not generator.get("rapid_device_num")
            or int(item.get("rapid_device_num") or 0)
            == int(generator.get("rapid_device_num") or 0)
        )
    )


def binding_for(generator, bindings):
    """Resolve binding por generator_id e só usa fallback para legado sem dono.

    Um binding já associado a outro generator_id nunca pode ser adotado apenas
    porque porta/Unit/Device coincidem.
    """
    generator_id = str(generator.get("id") or "")
    if generator_id:
        exact = next(
            (
                item
                for item in bindings
                if str(item.get("generator_id") or "") == generator_id
            ),
            None,
        )
        if exact is not None:
            return exact if _binding_identity_matches(generator, exact) else None

    for item in bindings:
        if item.get("generator_id"):
            continue
        if _binding_identity_matches(generator, item):
            return item
    return None


class _BindingIndex:
    """Índice de uma passada do overlay: mesma regra de binding_for, sem varrer a lista por gerador."""

    def __init__(self, bindings):
        self.by_generator: dict[str, dict] = {}
        self.ownerless: list[dict] = []
        for item in bindings:
            owner = str(item.get("generator_id") or "")
            if owner:
                self.by_generator.setdefault(owner, item)  # 1º vence, como em binding_for
            else:
                self.ownerless.append(item)

    def binding_for(self, generator):
        generator_id = str(generator.get("id") or "")
        if generator_id:
            exact = self.by_generator.get(generator_id)
            if exact is not None:
                return exact if _binding_identity_matches(generator, exact) else None
        for item in self.ownerless:
            if _binding_identity_matches(generator, item):
                return item
        return None


def _reader_ready():
    if not RAPID_READER_DLL.exists():
        return f"Leitor do motor de telemetria não instalado: {RAPID_READER_DLL}"
    if not RAPID_COMM_CONFIG.exists():
        return f"Configuração do motor de telemetria não encontrada: {RAPID_COMM_CONFIG}"
    return ""


def _is_undefined_raw(generator, key, raw_value):
    """Filtra sentinelas Modbus sem transformar N/D em grandezas físicas.

    ComAp usa sentinelas próprias. DSE GenComm reserva os oito valores no
    topo das faixas signed/unsigned de 16 e 32 bits para estados especiais
    de instrumentação (unimplemented, range, transducer fault, bad data,
    entradas digitais e reserved). Campos de status da página 3 não usam
    esse contrato e ficam fora do filtro.
    """
    controller_type = str(generator.get("controller_type") or "").strip().upper()
    try:
        value = float(raw_value)
    except (TypeError, ValueError, OverflowError):
        return False

    if controller_type == "COMAP":
        if value not in _COMAP_UNDEFINED:
            return False
        if key in _COMAP_SENTINEL_KEYS:
            return True
        model = " ".join(str(generator.get("controller_model") or "").casefold().split())
        return model in _IG200_MODELS and key in _IG200_SENTINEL_KEYS
    if controller_type == "DSE":
        return key not in _DSE_STATUS_KEYS and (
            value in _DSE_16_UNDEFINED or value in _DSE_32_UNDEFINED
        )
    return False


def _cache_hit(nums, now):
    if now - _cache["at"] >= RAPID_CACHE_TTL:
        return False
    # O reader pode omitir canais sem valor definido. Isso também é uma
    # resposta válida para a consulta e deve permanecer em cache; exigir que
    # todos os canais apareçam em _cache["channels"] causa relançamento
    # contínuo do processo .NET quando existe qualquer canal ausente.
    requested = set(_cache.get("requested") or set())
    return set(nums).issubset(requested)


def _cache_result(nums, channels, error="", sampled_at=None):
    _cache["at"] = time.monotonic()
    _cache["sampled_at"] = sampled_at
    _cache["channels"] = dict(channels)
    _cache["error"] = str(error or "")
    _cache["requested"] = set(nums)
    if not error and sampled_at is not None:
        for n in nums:
            _channel_store[n] = channels.get(n) or {
                "val": None, "stat": 0, "defined": False, "at": sampled_at,
            }


def _parse_reader_channels(payload):
    """Normaliza a resposta do reader sem transformar ausência de valor em zero físico."""
    channels = {}
    for item in payload.get("channels", []):
        defined = bool(item.get("defined", False))
        has_value = "val" in item and item.get("val") is not None
        channels[int(item["cnl"])] = {
            "val": item.get("val"),
            "stat": int(item.get("stat", 0)),
            "defined": bool(defined and has_value),
        }
    return channels


def _cached_channels(nums):
    """Amostras por canal já conhecidas, cada uma com o próprio carimbo (sem renovar)."""
    return {n: dict(_channel_store[n]) for n in nums if n in _channel_store}


def read_channels(channel_nums):
    """Lê canais em lote, com cache positivo e negativo contra stampede .NET.

    Incidente FAB-0071: o lock só protege o cache; o processo .NET roda FORA dele, com um
    único líder por vez. Quem chega durante a consulta NUNCA espera: recebe o cache anterior,
    cujos canais carregam ``at`` (epoch real da amostra), ou, sem cache, ({}, READER_BUSY_ERROR).
    Servir cache não renova ``at``: o frescor é calculado pelo consumidor a partir dele.
    """
    global _reader_launches
    nums = sorted({int(n) for n in channel_nums})
    if not nums:
        return {}, ""

    with _cache_lock:
        now = time.monotonic()
        if _cache_hit(nums, now):
            if _cache["error"]:
                return {}, _cache["error"]
            return _cached_channels(nums), ""
        if _reader_inflight.is_set():
            known = _cached_channels(nums)
            # Sem erro: canal fora do que já foi amostrado fica AUSENTE (não coberto), e o
            # consumidor não pode tratar ausência como perda de comunicação.
            return (known, "") if known else ({}, READER_BUSY_ERROR)
        _reader_inflight.set()
        _reader_launches += 1

    channels, error = {}, ""
    try:
        ready_error = _reader_ready()
        if ready_error:
            error = ready_error
        else:
            cmd = [
                "dotnet",
                str(RAPID_READER_DLL),
                str(RAPID_COMM_CONFIG),
                "current",
                *[str(n) for n in nums],
            ]
            try:
                proc = subprocess.run(
                    cmd,
                    capture_output=True,
                    text=True,
                    timeout=RAPID_READER_TIMEOUT,
                    check=False,
                )
            except Exception as exc:
                error = f"Falha ao consultar motor de telemetria: {exc}"
            else:
                if proc.returncode != 0:
                    detail = (proc.stderr or proc.stdout or "erro desconhecido").strip()
                    error = f"Motor de telemetria: {detail[:300]}"
                else:
                    try:
                        channels = _parse_reader_channels(json.loads(proc.stdout))
                    except Exception as exc:
                        error = f"Resposta inválida do motor de telemetria: {exc}"
    finally:
        sampled_at = time.time()
        channels = {cnl: {**item, "at": sampled_at} for cnl, item in channels.items()}
        with _cache_lock:
            _cache_result(nums, channels, error, sampled_at=sampled_at)
            _reader_inflight.clear()
    return dict(channels), error


def _sample_at(binding, channel_data):
    """Epoch da amostra mais antiga entre os canais do gerador (None se nenhum carimbo)."""
    stamps = []
    for cfg in (binding.get("channels") or {}).values():
        item = channel_data.get(int(cfg["cnl"])) if "cnl" in cfg else None
        if item and item.get("at") is not None:
            stamps.append(float(item["at"]))
    return min(stamps) if stamps else None


# Incidente FAB-0071: o GET não grava no SQLite. Snapshots vão para um gravador de fundo
# que guarda só o mais recente por gerador e grava no máximo 1 vez a cada
# RC_TELEMETRY_SNAPSHOT_MIN_SECONDS por gerador.
#
# FAB-0097 R2:
# - um ÚNICO produtor persiste (o worker operacional, que roda o overlay a cada 10 s com ou sem
#   usuário). A API e os demais processos só atualizam o last-known em memória e leem o banco.
#   RC_TELEMETRY_SNAPSHOT_PRODUCER=1/0 força o papel; sem a variável, produtor = processo
#   iniciado como ``python -m app.worker``;
# - FAB-0099: exceção por FONTE: o IB-COM é coletado só no processo do coletor (API) e é
#   persistido ali; o worker em RC_IBCOM_WEB_MODE=snapshot só lê e não regrava o eco;
# - cada ciclo do gravador grava TODOS os snapshots vencidos numa única transação;
# - cada métrica carrega o próprio carimbo (metric_at): last-known herdado não rejuvenesce;
# - o overlay pré-carrega todos os snapshots do banco numa consulta (no máximo a cada
#   RC_TELEMETRY_SNAPSHOT_RELOAD_SECONDS), em vez de 1 SELECT por gerador sem memória.
SNAPSHOT_MIN_SECONDS = _env_seconds("RC_TELEMETRY_SNAPSHOT_MIN_SECONDS", 30.0, 1.0, 3600.0)
SNAPSHOT_RELOAD_SECONDS = _env_seconds("RC_TELEMETRY_SNAPSHOT_RELOAD_SECONDS", 5.0, 1.0, 3600.0)
_snapshot_pending: dict[str, tuple] = {}
# FAB-0099: intervalo mínimo por gerador quando difere do geral (IB-COM: a validade do snapshot
# no worker é RC_IBCOM_WEB_STALE_SECONDS, 20 s; o intervalo geral de 30 s o deixaria stale).
IBCOM_SNAPSHOT_MIN_SECONDS = _env_seconds("RC_IBCOM_SNAPSHOT_MIN_SECONDS", 5.0, 1.0, 3600.0)
_snapshot_min_seconds: dict[str, float] = {}
_snapshot_last_write: dict[str, float] = {}
_snapshot_cv = threading.Condition()
_snapshot_thread = None
_snapshot_stats = {
    "queued": 0, "written": 0, "throttled": 0, "errors": 0, "retries": 0, "batches": 0,
    "memoryOnly": 0,
}
# Último snapshot por gerador em memória (mesmo formato de db.get_telemetry_snapshot): a
# overlay seguinte enxerga o last-known imediatamente, antes de o gravador persistir.
_snapshot_latest: dict[str, dict] = {}
# Pré-carga do banco: {"at": monotonic|None, "items": {gid: snapshot}, "ok": bool}
_snapshot_db: dict = {"at": None, "items": {}, "ok": False}
_snapshot_db_lock = threading.Lock()


def _main_module_name() -> str:
    main = sys.modules.get("__main__")
    spec = getattr(main, "__spec__", None)
    return str(getattr(spec, "name", "") or "")


def snapshot_producer() -> bool:
    """True só no processo que persiste snapshots (um por instalação)."""
    forced = os.environ.get("RC_TELEMETRY_SNAPSHOT_PRODUCER", "").strip().lower()
    if forced in {"1", "true", "yes", "on"}:
        return True
    if forced in {"0", "false", "no", "off"}:
        return False
    return _main_module_name() == "app.worker"


# Carimbo 0 = proveniência DESCONHECIDA (snapshot anterior à v6): nunca é tratado como
# recente; a métrica fica stale até chegar amostra real (Q01 rev 48).
UNKNOWN_METRIC_AT = 0


def _known_at(stamp) -> int | None:
    """Carimbo utilizável (> 0) ou None quando a proveniência é desconhecida."""
    try:
        value = int(stamp)
    except (TypeError, ValueError, OverflowError):
        return None
    return value if value > UNKNOWN_METRIC_AT else None


def _normalized_metric_at(values: dict, metric_at, updated_at: int, *, missing=None) -> dict[str, int]:
    """``missing``: carimbo de métrica sem carimbo informado. Na amostra do próprio chamador é
    ``updated_at``; em snapshot lido (memória/banco) é desconhecido."""
    fallback = updated_at if missing is None else missing
    stamps: dict[str, int] = {}
    for key in values:
        raw = (metric_at or {}).get(key)
        if raw is None:
            stamps[key] = fallback
            continue
        known = _known_at(raw)
        stamps[key] = min(known, updated_at) if known is not None else UNKNOWN_METRIC_AT
    return stamps


def _reload_snapshot_preload(force: bool = False) -> None:
    now = time.monotonic()
    with _snapshot_db_lock:
        at = _snapshot_db["at"]
        if not force and at is not None and now - at < SNAPSHOT_RELOAD_SECONDS:
            return
        try:
            items = db.list_telemetry_snapshots()
        except Exception as exc:  # noqa: BLE001 - sem pré-carga: cai na consulta unitária
            if _snapshot_db["ok"] or at is None:  # loga só a transição, não a cada passada
                print(f"[rapid] pré-carga de snapshots falhou: {type(exc).__name__}: {exc}", flush=True)
            _snapshot_db.update(at=now, items={}, ok=False)
            return
        _snapshot_db.update(at=now, items=items, ok=True)


def _copy_snapshot(item: dict) -> dict:
    values = dict(item.get("values") or {})
    updated_at = int(item.get("updated_at") or 0)
    return {
        "values": values,
        "defined": list(item.get("defined") or []),
        "updated_at": updated_at,
        "metric_at": _normalized_metric_at(
            values, item.get("metric_at"), updated_at, missing=UNKNOWN_METRIC_AT
        ),
    }


def latest_telemetry_snapshot(generator_id):
    gid = str(generator_id)
    with _snapshot_cv:
        cached = _snapshot_latest.get(gid)
    with _snapshot_db_lock:
        preload_ok = bool(_snapshot_db["ok"])
        stored = _snapshot_db["items"].get(gid) if preload_ok else None
    if not preload_ok and cached is None:
        stored = db.get_telemetry_snapshot(generator_id)
    candidates = [item for item in (cached, stored) if item]
    if not candidates:
        return None
    # Memória do próprio processo x banco gravado pelo produtor: vale a amostra mais nova.
    return _copy_snapshot(max(candidates, key=lambda item: int(item.get("updated_at") or 0)))


def queue_telemetry_snapshot(
    generator_id, values, defined=None, metric_at=None, *, persist=None, min_seconds=None, **kwargs
) -> None:
    """Não bloqueia: registra o snapshot mais recente do gerador; só o produtor persiste.

    ``persist``: None = papel do processo (snapshot_producer); True = este processo é a fonte
    da leitura (IB-COM coletado aqui); False = só memória (eco de um snapshot já gravado).
    ``min_seconds``: intervalo mínimo de gravação deste gerador (padrão SNAPSHOT_MIN_SECONDS)."""
    global _snapshot_thread
    safe_values = {
        str(key): value
        for key, value in dict(values or {}).items()
        if isinstance(value, (int, float)) and not isinstance(value, bool)
    }
    if not safe_values:
        return  # db.save_telemetry_snapshot também ignora snapshot sem valor numérico
    updated_at = int(kwargs.get("updated_at") or time.time())
    stamps = _normalized_metric_at(safe_values, metric_at, updated_at)
    producer = snapshot_producer() if persist is None else bool(persist)
    with _snapshot_cv:
        _snapshot_latest[str(generator_id)] = {
            "values": safe_values,
            "defined": sorted(set(defined or safe_values.keys())),
            "updated_at": updated_at,
            "metric_at": stamps,
        }
        _snapshot_stats["queued"] += 1
        if not producer:
            _snapshot_stats["memoryOnly"] += 1
            return
        if min_seconds is None:
            _snapshot_min_seconds.pop(str(generator_id), None)
        else:
            _snapshot_min_seconds[str(generator_id)] = max(1.0, float(min_seconds))
        _snapshot_pending[str(generator_id)] = (
            dict(values or {}),
            list(defined or []),
            {**dict(kwargs), "updated_at": updated_at, "metric_at": stamps},
        )
        if _snapshot_thread is None or not _snapshot_thread.is_alive():
            _snapshot_thread = threading.Thread(
                target=_snapshot_writer, name="rc-telemetry-snapshot", daemon=True
            )
            _snapshot_thread.start()
        _snapshot_cv.notify()


def _snapshot_writer() -> None:
    while True:
        with _snapshot_cv:
            while not _snapshot_pending:
                _snapshot_cv.wait()
            now = time.monotonic()
            due = {
                gid: item for gid, item in _snapshot_pending.items()
                if now - _snapshot_last_write.get(gid, -1e9)
                >= _snapshot_min_seconds.get(gid, SNAPSHOT_MIN_SECONDS)
            }
            if not due:
                wait = min(
                    _snapshot_min_seconds.get(gid, SNAPSHOT_MIN_SECONDS)
                    - (now - _snapshot_last_write.get(gid, -1e9))
                    for gid in _snapshot_pending
                )
                _snapshot_cv.wait(timeout=max(0.05, wait))
                continue
            for gid in due:
                _snapshot_pending.pop(gid, None)
                _snapshot_last_write[gid] = now
        batch = [(gid, values, defined or None, kwargs) for gid, (values, defined, kwargs) in due.items()]
        try:
            written = db.save_telemetry_snapshots(batch)
            with _snapshot_cv:
                _snapshot_stats["written"] += int(written)
                _snapshot_stats["batches"] += 1
        except Exception as exc:  # noqa: BLE001 - o gravador nunca morre
            with _snapshot_cv:
                _snapshot_stats["errors"] += 1
                # Não perde o dado: o lote inteiro sofreu rollback; quem não foi substituído
                # por algo mais novo volta à fila e é regravado após o intervalo mínimo.
                for gid, item in due.items():
                    if gid not in _snapshot_pending:
                        _snapshot_pending[gid] = item
                        _snapshot_stats["retries"] += 1
            print(
                f"[rapid] falha ao persistir lote de {len(batch)} snapshot(s): "
                f"{type(exc).__name__}: {exc}; nova tentativa em {SNAPSHOT_MIN_SECONDS:.0f}s",
                flush=True,
            )


def snapshot_writer_stats() -> dict:
    with _snapshot_cv:
        return {**_snapshot_stats, "pending": len(_snapshot_pending), "producer": snapshot_producer()}


def _load_bridge_status():
    try:
        payload = json.loads(BRIDGE_STATUS_FILE.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            return {}
        return payload
    except Exception:
        return {}


def _bridge_port_index(bridge_status) -> dict[int, dict]:
    """remotePort -> 1ª linha da porta no status da bridge (mesma regra do next() anterior)."""
    index: dict[int, dict] = {}
    for row in bridge_status.get("ports", []) or []:
        try:
            port = int(row.get("remotePort") or 0)
        except (TypeError, ValueError, AttributeError):
            continue
        index.setdefault(port, row)
    return index


def _transport_health(generator, bridge_status, port_index=None):
    transport = str(generator.get("transport") or "reverse_tcp")
    base = {
        "transport": "unknown",
        "controller": "unknown",
        "telemetry": "unknown",
        "bridgeStatusFresh": None,
        "bridgeUpdatedAt": None,
        "portLastRxAt": None,
        "portLastTxAt": None,
        "portTimeouts": None,
        "portErrors": None,
    }
    if transport != "reverse_tcp":
        return base

    updated_at = int(bridge_status.get("updatedAt") or 0)
    fresh = bool(updated_at and time.time() - updated_at <= BRIDGE_STATUS_STALE_SECONDS)
    base["bridgeStatusFresh"] = fresh
    base["bridgeUpdatedAt"] = updated_at or None
    if not fresh:
        return base

    port = int(generator.get("listen_port") or 0)
    if port_index is None:
        port_index = _bridge_port_index(bridge_status)
    item = port_index.get(port)
    if not item:
        base["transport"] = "disconnected"
        return base

    base.update(
        {
            "transport": "connected" if bool(item.get("connected")) else "disconnected",
            "portLastRxAt": item.get("lastRxAt"),
            "portLastTxAt": item.get("lastTxAt"),
            "portTimeouts": int(item.get("timeouts") or 0),
            "portErrors": int(item.get("errors") or 0),
        }
    )
    return base


def _downsample_points(points: list[dict], max_points: int = 2000) -> list[dict]:
    max_points = max(2, int(max_points))
    if len(points) <= max_points:
        return points
    last = len(points) - 1
    indexes = [round(i * last / (max_points - 1)) for i in range(max_points)]
    return [points[index] for index in indexes]


def _display_metric_alias(generator, configured):
    """The G-246 export names the D+ input differently from the other ComAp packs.

    Expose the same reading under the card contract without allocating another
    Rapid channel or overwriting a genuinely configured alternator reading.
    """
    if (
        str(generator.get("controller_model") or "").strip().casefold()
        == "intelilite 4 amf 9 (g-246)"
        and "dplus_voltage" in configured
        and "alternator_voltage" not in configured
    ):
        return {"alternator_voltage": "dplus_voltage"}
    return {}


def trend_for_generator(generator, metric, hours=24, archive_bit=1):
    hours = max(1, min(int(hours), 24 * 31))
    archive_bit = int(archive_bit)
    if archive_bit not in {1, 2, 3}:
        raise ValueError("ArchiveBit permitido: 1 minuto, 2 horário ou 3 diário")

    binding = binding_for(generator, load_bindings())
    if not binding:
        raise ValueError("Gerador sem vínculo no motor de telemetria")
    channels = binding.get("channels") or {}
    source_metric = _display_metric_alias(generator, channels).get(metric, metric)
    channel_cfg = channels.get(source_metric)
    if not channel_cfg or "cnl" not in channel_cfg:
        available = ", ".join(sorted((binding.get("channels") or {}).keys()))
        raise ValueError(f"Métrica não disponível neste Controller Pack. Disponíveis: {available}")

    ready_error = _reader_ready()
    if ready_error:
        raise ConnectionError(ready_error)

    cnl = int(channel_cfg["cnl"])
    scale = float(channel_cfg.get("scale", 1.0))
    end = datetime.now(timezone.utc)
    start = end - timedelta(hours=hours)
    cmd = [
        "dotnet",
        str(RAPID_READER_DLL),
        str(RAPID_COMM_CONFIG),
        "trend",
        str(archive_bit),
        str(cnl),
        start.isoformat(),
        end.isoformat(),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False)
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError("Timeout ao consultar histórico do motor de telemetria") from exc
    except Exception as exc:
        raise ConnectionError(f"Falha ao consultar histórico do motor de telemetria: {exc}") from exc

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "erro desconhecido").strip()
        raise ConnectionError(f"Motor de telemetria: {detail[:500]}")

    try:
        payload = json.loads(proc.stdout)
    except Exception as exc:
        raise ConnectionError(f"Resposta inválida do histórico do motor de telemetria: {exc}") from exc

    points = []
    for item in payload.get("points", []):
        if not item.get("defined"):
            continue
        raw_value = item.get("val", 0)
        if _is_undefined_raw(generator, source_metric, raw_value):
            continue
        try:
            value = float(raw_value) * scale
        except (TypeError, ValueError, OverflowError):
            continue
        if not math.isfinite(value) or not _metric_value_in_documented_range(generator, source_metric, value):
            continue
        points.append(
            {
                "timestamp": item.get("timestamp"),
                "value": round(value, 4),
                "stat": int(item.get("stat", 0)),
            }
        )

    # Evenly sample the complete time window and always preserve both ends.
    # The old integer-step + truncation could discard hours from the tail.
    points = _downsample_points(points, 2000)

    return {
        "generatorId": generator["id"],
        "tag": generator["tag"],
        "metric": metric,
        "cnl": cnl,
        "scale": scale,
        "archiveBit": archive_bit,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "points": points,
    }


def available_metrics(generator):
    binding = binding_for(generator, load_bindings())
    if not binding:
        return []
    channels = dict(binding.get("channels") or {})
    for alias, source in _display_metric_alias(generator, channels).items():
        channels[alias] = channels[source]
    return [
        {
            "key": key,
            "cnl": int(cfg["cnl"]),
            "scale": float(cfg.get("scale", 1.0)),
        }
        for key, cfg in channels.items()
        if "cnl" in cfg
    ]


def _mode(generator, values):
    if "controller_mode_raw" not in values:
        if str(generator.get("controller_model") or "").strip().casefold() == "intelilite 4 amf 25":
            return "N/D"
        # FAB-0139: o pack DEIF não tem registrador de modo; "OFF" seria estado inventado.
        if str((_pack(generator) or {}).get("manufacturer") or "").strip().upper() == "DEIF":
            return "N/D"
        return "OFF"
    raw = values.get("controller_mode_raw")
    model = str(generator.get("controller_model") or "").strip().casefold()
    if model == "inteligen nt basebox":
        return {0: "OFF", 1: "MANUAL", 2: "SEM", 3: "AUTO"}.get(raw, "N/D")
    vendor = str(generator.get("controller_type") or "").strip().upper()
    if vendor == "DSE":
        # GenComm control modes: 0 Stop, 1 Auto, 2 Manual, 3 Test on load,
        # 4 Auto with manual restore, 5 User config, 6 Test off load, 7 Off.
        return {
            0: "OFF",
            1: "AUTO",
            2: "MANUAL",
            3: "TESTE",
            4: "AUTO",
            5: "CONFIG",
            6: "TESTE",
            7: "OFF",
        }.get(raw, "N/D")
    return {0: "OFF", 1: "MANUAL", 2: "AUTO", 3: "TESTE"}.get(raw, "N/D")


# FAB-0097 R2: dentro de uma passada do overlay o pack de cada modelo é resolvido uma vez
# (antes: ~20 consultas por gerador, uma por métrica validada).
_overlay_scope = threading.local()


def _pack(generator):
    model = str(generator.get("controller_model") or "").strip()
    if not model:
        return None
    memo = getattr(_overlay_scope, "packs", None)
    if memo is None:
        return pack_for_model(model)
    if model not in memo:
        memo[model] = pack_for_model(model)
    return memo[model]


def _metric_units(generator, configured: list[str]) -> dict[str, str]:
    pack = _pack(generator)
    if not pack:
        return {}
    allowed = set(configured)
    units = dict(pack.get("metricUnits") or {})
    for spec in (pack.get("rapid") or {}).get("channels") or []:
        key = str(spec.get("key") or "")
        unit = str(spec.get("unit") or "")
        if key and unit:
            units.setdefault(key, unit)
    return {str(key): str(unit) for key, unit in units.items() if key in allowed and str(unit)}


def _metric_limits(generator) -> dict:
    pack = _pack(generator)
    limits = (pack or {}).get("metricLimits") or {}
    return dict(limits) if isinstance(limits, dict) else {}


def _metric_value_in_documented_range(generator, key: str, value: float) -> bool:
    """Reject values outside explicit physical bounds from the controller export.

    These are validity bounds for the mapped register, not tank capacity or
    protection setpoints.
    """
    if key in {"power_factor", "power_factor_l1", "power_factor_l2", "power_factor_l3", "mains_power_factor", "bus_power_factor"} and not -1.001 <= value <= 1.001:
        return False
    pack = _pack(generator)
    registers = ((pack or {}).get("mapping") or (pack or {}).get("modbusMapping") or {}).get("registers") or {}
    spec = registers.get(key) if isinstance(registers, dict) else None
    if not isinstance(spec, dict):
        return True
    minimum = spec.get("validMin")
    maximum = spec.get("validMax")
    if minimum is not None and value < float(minimum):
        return False
    if maximum is not None and value > float(maximum):
        return False
    return True


def _effective_capabilities(generator, status: str, binding_present: bool) -> dict[str, bool]:
    pack = _pack(generator)
    declared = (pack or {}).get("capabilities") or {}
    production_pack = bool(pack and pack.get("lifecycle") == "production")
    field_validated = bool(production_pack and pack.get("status") == "field_validated")
    online = status == "online"
    commands = dict((pack or {}).get("commands") or {})

    result = {
        "telemetry": bool(production_pack and binding_present and declared.get("telemetry")),
    }
    for action in (
        "start",
        "stop",
        "off",
        "auto",
        "manual",
        "test",
        "mcb_open",
        "mcb_close",
        "gcb_open",
        "gcb_close",
        "paralleling",
    ):
        declared_contract = bool(
            declared.get(action) and isinstance(commands.get(action), dict)
        )
        ig4_target_contract = bool(
            action in ig4_prod.ACTIONS
            and ig4_prod.is_target(generator)
            and isinstance((pack or {}).get("homologationCandidates", {}).get(action), dict)
            and (pack or {}).get("homologationCandidates", {}).get(action, {}).get("documented")
        )
        basebox_documented_contract = bool(
            action in ignt_basebox.ACTIONS
            and ignt_basebox.is_target(generator)
            and ignt_basebox.documented_command_ready(pack or {}, action)
            and declared_contract
        )
        il4_documented_contract = bool(
            action in il4_amf25.ACTIONS
            and il4_amf25.is_target(generator)
            and il4_amf25.documented_command_ready(pack or {}, action)
            and declared_contract
        )
        icnt_documented_contract = bool(
            action in icnt.ACTIONS
            and icnt.is_target(generator)
            and icnt.documented_command_ready(pack or {}, action)
            and declared_contract
        )
        generic_field_contract = bool(field_validated and (declared_contract or ig4_target_contract))
        if (
            str(generator.get("controller_model") or "").strip().casefold() == icnt.MODEL.casefold()
            and action in icnt.ACTIONS
        ):
            generic_field_contract = False
        result[action] = bool(
            online
            and binding_present
            and (
                generic_field_contract
                or basebox_documented_contract
                or il4_documented_contract
                or icnt_documented_contract
            )
        )
    return result


def _derive_breaker_feedback(values):
    """Deriva feedbacks apenas para estados agregados semanticamente inequívocos."""
    raw = values.get("breaker_state_raw")
    mapping = {
        1: (False, False),
        2: (False, True),
        3: (True, False),
        4: (True, True),
        10: (False, True),
        11: (True, True),
    }
    if raw not in mapping:
        return []
    mcb, gcb = mapping[raw]
    values["mcb_closed"] = 1 if mcb else 0
    values["gcb_closed"] = 1 if gcb else 0
    return ["mcb_closed", "gcb_closed"]


# FAB-0123: decodificação somente leitura dos alarmes DSE GenComm. Duas fontes, ambas lidas por
# FC03 pelo motor de telemetria (nunca escrita/reset):
# 1. page 3/offset 6 (controller_status_flags_raw): diz QUAL classe de alarme está ativa
#    (warning, electrical trip, shutdown, control-unit failure), mas não qual alarme;
# 2. page 154 (registro 39424, 16 palavras), "named alarm conditions" do DSE61xx MKII
#    (modelNumber 32807 = DSE6120 MKII): palavra 0 = quantidade; palavras 1..15 = 4 alarmes por
#    palavra, 4 bits cada, com o código de condição. Mesmo mapa da sonda
#    controllers/tools/dse_gencomm_probe.py. Canais: dse_named_alarm_count e dse_named_alarm_1.._15.
#    Só decodificados por nome em modelo 61xx MKII com a página completa; nada é inventado.
# page 3 / offset 6. 0x0200 (telemetry alarm) não é alarme de processo: fica de fora.
_DSE_STATUS_FLAG_BITS = (
    (0x2000, "control_unit_failure", "fault", "Falha da unidade de controle (Control Unit Failure)"),
    (0x1000, "shutdown", "fault", "Parada por alarme (Shutdown)"),
    (0x0800, "electrical_trip", "alarm", "Desarme elétrico (Electrical Trip)"),
    (0x0400, "warning", "warning", "Aviso (Warning)"),
)

DSE61XX_MKII_NAMED_ALARMS = {
    1: ("Emergency stop", "Low oil pressure", "High coolant temperature", "Low coolant temperature"),
    2: ("Under speed", "Over speed", "Generator under frequency", "Generator over frequency"),
    3: ("Generator low voltage", "Generator high voltage", "Battery low voltage", "Battery high voltage"),
    4: ("Charge alternator failure", "Fail to start", "Fail to stop", "Generator fail to close"),
    5: ("Mains fail to close", "Oil pressure sender fault", "Loss of magnetic pickup", "Magnetic pickup open circuit"),
    6: ("Generator high current", "Calibration lost", "Low fuel level", "CAN ECU Warning"),
    7: ("CAN ECU Shutdown", "CAN ECU Data fail", "Low oil level switch", "High temperature switch"),
    8: ("Low fuel level switch", "Expansion unit watchdog alarm", "kW overload alarm", "Negative phase sequence current alarm"),
    9: ("Earth fault trip alarm", "Generator phase rotation alarm", "Auto Voltage Sense Fail", "Maintenance alarm"),
    10: ("Loading frequency alarm", "Loading voltage alarm", "Fuel usage running", "Fuel usage stopped"),
    11: ("Protections disabled", "Protections blocked", "Generator Short Circuit", "Mains High Current"),
    12: ("Mains Earth Fault", "Mains Short Circuit", "ECU protect", "ECU Malfunction"),
    13: ("ECU Information", "ECU Shutdown", "ECU Warning", "ECU Electrical Trip"),
    14: ("ECU After treatment", "ECU Water In Fuel", "Generator Reverse Power", "Generator Positive VAr"),
    15: ("Generator Negative VAr", "LCD Heater Low Voltage", "LCD Heater High Voltage", "DEF Level Low"),
}

# Código de condição (4 bits) da page 154, conforme GenComm (Q01 rev 92):
# 2/3/4 = alarme ativo (warning, shutdown, electrical trip). 10 = indicação ativa: só
# informativa, nunca conta como alarme. 5 e demais códigos reservados/inativos são ignorados.
_DSE_NAMED_ALARM_CONDITIONS = {
    2: ("warning", "warning", "aviso"),
    3: ("shutdown", "fault", "parada"),
    4: ("electrical_trip", "alarm", "desarme elétrico"),
}
_DSE_NAMED_INDICATION_CODE = 10

_DSE61XX_MKII_MODELS = {"DSE6110MKII", "DSE6120MKII", "6110MKII", "6120MKII"}


def _is_dse(generator) -> bool:
    return str(generator.get("controller_type") or "").strip().upper() == "DSE"


def _dse_has_named_alarm_map(generator) -> bool:
    model = "".join(str(generator.get("controller_model") or "").upper().split())
    return model.replace("-", "") in _DSE61XX_MKII_MODELS


def _dse_word(value):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if not math.isfinite(number) or number != int(number) or not 0 <= number <= 0xFFFF:
        return None
    return int(number)  # bitfield: sem sentinela (ver _DSE_STATUS_KEYS)


def dse_status_flag_alarms(raw):
    """Bits de alarme ativos em page 3/offset 6, do mais grave ao menos grave."""
    flags = _dse_word(raw)
    if flags is None:
        return None
    return [
        {"code": f"0x{mask:04X}", "kind": kind, "severity": severity, "text": text}
        for mask, kind, severity, text in _DSE_STATUS_FLAG_BITS
        if flags & mask
    ]


def _dse_page154(generator, values):
    """(alarmes, indicações) ativos da page 154, ou None se a página não está disponível."""
    if not _is_dse(generator) or not _dse_has_named_alarm_map(generator):
        return None
    words = {offset: _dse_word(values.get(key)) for offset, key in enumerate(DSE_NAMED_ALARM_WORD_KEYS, start=1)}
    if any(word is None for word in words.values()):
        return None  # página incompleta: não afirma ausência de alarme
    alarms, indications = [], []
    for offset, word in words.items():
        states = ((word >> 12) & 0xF, (word >> 8) & 0xF, (word >> 4) & 0xF, word & 0xF)
        for name, state in zip(DSE61XX_MKII_NAMED_ALARMS[offset], states):
            if state in _DSE_NAMED_ALARM_CONDITIONS:
                kind, severity, label = _DSE_NAMED_ALARM_CONDITIONS[state]
                alarms.append(
                    {
                        "name": name,
                        "condition": kind,
                        "conditionCode": state,
                        "severity": severity,
                        "text": f"{name} ({label})",
                        "registerOffset": offset,
                    }
                )
            elif state == _DSE_NAMED_INDICATION_CODE:
                indications.append(
                    {
                        "name": name,
                        "condition": "active_indication",
                        "conditionCode": state,
                        "severity": "info",
                        "text": f"{name} (indicação)",
                        "registerOffset": offset,
                    }
                )
    return alarms, indications


def dse_named_alarms(generator, values):
    """Alarmes nomeados ativos da page 154 (sem indicações), ou None se a página não está disponível."""
    page = _dse_page154(generator, values)
    return None if page is None else page[0]


def dse_named_indications(generator, values):
    """Indicações ativas da page 154 (só informativas), ou None se a página não está disponível."""
    page = _dse_page154(generator, values)
    return None if page is None else page[1]


def dse_alarm_state(generator, values):
    """Estado de alarme DSE para a API. None quando não há bitfield nem page 154."""
    if not _is_dse(generator):
        return None
    flags = dse_status_flag_alarms(values.get("controller_status_flags_raw"))
    named = dse_named_alarms(generator, values)
    if flags is None and named is None:
        return None
    flags = flags or []
    active = bool(flags) or bool(named)
    if named:
        source = "dse_page154"
        text = "; ".join(item["text"] for item in named)
    elif flags:
        source = "dse_status_flags"
        text = "; ".join(item["text"] for item in flags)
        text += (
            " — alarme específico não disponível (page 154 não lida para este perfil)"
            if named is None
            else " — nenhum alarme nomeado ativo na page 154"
        )
    else:
        source = "dse_page154" if named is not None else "dse_status_flags"
        text = ""
    return {
        "active": active,
        "source": source,
        "flags": flags,
        "named": named,
        # indicações da page 154: só informativas, nunca contam como alarme
        "indications": dse_named_indications(generator, values),
        "text": text,
        "acknowledgeLocally": active,  # reconhecimento/reset só no display da controladora
    }


def _derive_dse_status(generator, values):
    """Deriva apenas estados DSE inequívocos do bitfield GenComm page 3/offset 6.

    O bit de telemetry alarm (0x0200) não representa necessariamente um alarme
    de processo. Warning, electrical trip, shutdown e control-unit failure são
    tratados como condição ativa. A contagem exata exige page 154; portanto só
    materializamos alarm_count=0 quando o bitfield garante ausência desses estados,
    ou a contagem real quando a page 154 (FAB-0123) foi lida por inteiro.
    """
    if not _is_dse(generator):
        return []
    flags = dse_status_flag_alarms(values.get("controller_status_flags_raw"))
    named = dse_named_alarms(generator, values)
    if flags is None and named is None:
        return []
    active = bool(flags) or bool(named)
    values["alarm_active"] = 1 if active else 0
    derived = ["alarm_active"]
    if named:
        values["alarm_count"] = len(named)
        derived.append("alarm_count")
    elif not active:
        values["alarm_count"] = 0
        derived.append("alarm_count")
    return derived


def _has_controller_health(values, configured):
    preferred = [key for key in _CONTROLLER_HEALTH_KEYS if key in set(configured)]
    if preferred:
        return any(key in values for key in preferred)
    # Sem uma métrica explicitamente classificada como health, qualquer valor
    # periférico prova apenas telemetria parcial — nunca comunicação saudável.
    return False


def _positive_finite_number(value):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _frontend_generator(
    generator,
    values,
    status,
    error="",
    defined=None,
    configured_metrics=None,
    binding_present=False,
    health=None,
    telemetry_at=None,
    telemetry_stale=False,
    stale_metrics=None,
    telemetry_source=None,
    metric_at=None,
):
    enabled = bool(generator.get("enabled"))
    online = status == "online"
    # FAB-0123: comunicação e alarme são eixos separados. Uma controladora que responde com
    # telemetria atual está comunicando mesmo com alarme ativo (status "alerta", nunca offline).
    communicating = bool(
        enabled
        and status in {"online", "fault"}
        and (health or {}).get("controller") == "responding"
        and not telemetry_stale
    )
    alarm_state = dse_alarm_state(generator, values) if not telemetry_stale else None
    warning = status in {"fault", "connected", "partial"}
    defined_metrics = sorted(set(defined or []))
    configured_metrics = sorted(set(configured_metrics or []))
    stale_metrics = sorted(set(stale_metrics or []))
    units = _metric_units(generator, configured_metrics)
    aliases = _display_metric_alias(generator, configured_metrics)
    if aliases:
        values = dict(values)
        metric_at = dict(metric_at or {})
        for alias, source in aliases.items():
            configured_metrics.append(alias)
            if source in units:
                units[alias] = units[source]
            if source in values:
                values[alias] = values[source]
                if source in metric_at:
                    metric_at[alias] = metric_at[source]
                if source in defined_metrics:
                    defined_metrics.append(alias)
                if source in stale_metrics:
                    stale_metrics.append(alias)
        configured_metrics.sort()
        defined_metrics.sort()
        stale_metrics.sort()
    live_nominal_power = (
        _positive_finite_number(values.get("nominal_power_kw"))
        if not telemetry_stale and "nominal_power_kw" in defined_metrics
        else None
    )
    cadastral_nominal_power = _positive_finite_number(generator.get("nominal_power_kw"))
    nominal_power = (
        live_nominal_power if live_nominal_power is not None else cadastral_nominal_power
    )
    nominal_power_source = (
        "telemetry"
        if live_nominal_power is not None
        else "cadastral"
        if cadastral_nominal_power is not None
        else None
    )
    live_fuel_capacity = None
    if not telemetry_stale:
        for capacity_key in ("fuel_capacity_l", "fuel_capacity"):
            if capacity_key not in defined_metrics:
                continue
            live_fuel_capacity = _positive_finite_number(values.get(capacity_key))
            if live_fuel_capacity is not None:
                break
    cadastral_fuel_capacity = _positive_finite_number(generator.get("fuel_capacity_l"))
    fuel_capacity = (
        live_fuel_capacity if live_fuel_capacity is not None else cadastral_fuel_capacity
    )
    fuel_capacity_source = (
        "telemetry"
        if live_fuel_capacity is not None
        else "cadastral"
        if cadastral_fuel_capacity is not None
        else None
    )
    metric_states = {
        key: {
            "configured": True,
            "defined": key in defined_metrics,
            "value": values.get(key),
            "unit": units.get(key),
            "lastKnown": key in stale_metrics or bool(telemetry_stale and key in values),
            # FAB-0097 R2: carimbo real da amostra desta métrica (None se desconhecido).
            "at": _known_at((metric_at or {}).get(key)) if key in values else None,
        }
        for key in configured_metrics
    }
    power_topology, power_topology_source = resolve_power_topology(
        generator,
        configured_metrics,
        binding_present,
    )

    ui_status = (
        "nao_configurado"
        if not enabled or status == "not_configured"
        else "online"
        if online
        else "alerta"
        if warning
        else "offline"
    )

    return {
        "id": generator["id"],
        "tag": generator["tag"],
        "name": generator.get("name") or generator["tag"],
        "customer": generator.get("customer") or "",
        "controller": generator.get("controller_model") or generator.get("controller_type") or "",
        "controllerType": generator.get("controller_type") or "",
        "powerTopology": power_topology,
        "powerTopologySource": power_topology_source,
        "site": generator.get("site") or "",
        "enabled": enabled,
        "status": ui_status,
        "communicating": communicating,
        "communication": (
            "online" if communicating else ui_status if ui_status in {"offline", "nao_configurado"} else "degraded"
        ),
        "alarmState": alarm_state,
        "mode": _mode(generator, values),
        "ip": generator.get("host")
        or (f"TCP {generator.get('listen_port')}" if generator.get("listen_port") else "—"),
        "transport": generator.get("transport") or "reverse_tcp",
        "listenPort": generator.get("listen_port"),
        "modbusUnit": generator.get("modbus_unit"),
        "battery": values.get("battery_voltage"),
        "frequency": values.get("frequency"),
        "mainsFrequency": values.get("mains_frequency"),
        "nominalPower": nominal_power,
        "nominalPowerConfigured": cadastral_nominal_power,
        "nominalPowerSource": nominal_power_source,
        "fuelCapacityLiters": fuel_capacity,
        "fuelCapacityConfigured": cadastral_fuel_capacity,
        "fuelCapacitySource": fuel_capacity_source,
        "rpm": values.get("rpm"),
        "load": values.get("power_kw"),
        "oilPressure": values.get("oil_pressure"),
        "coolantTemp": values.get("coolant_temperature"),
        "fuelLevel": values.get("fuel_level"),
        "alternatorVoltage": values.get("alternator_voltage"),
        "maintenance": values.get("maintenance_hours"),
        "runHours": values.get("run_hours"),
        "latency": None,
        # RCG-08 F06-03: sem alarm_count nem alarm_active, None (N/D), nunca 0.
        "alarms": int(values.get("alarm_count") or 0)
        if "alarm_count" in values
        else (1 if values.get("alarm_active") else 0)
        if "alarm_active" in values
        else None,
        "mcb": bool(values.get("mcb_closed", False)),
        "gcb": bool(values.get("gcb_closed", False)),
        "mains": {
            "l1": values.get("mains_voltage_l1"),
            "l2": values.get("mains_voltage_l2"),
            "l3": values.get("mains_voltage_l3"),
            "l12": values.get("mains_voltage_l1_l2"),
        },
        "gen": {
            "l1": values.get("voltage_l1"),
            "l2": values.get("voltage_l2"),
            "l3": values.get("voltage_l3"),
            "l12": values.get("voltage_l1_l2"),
        },
        "metrics": dict(values),
        "availableMetrics": sorted(values.keys()),
        "definedMetrics": defined_metrics,
        "configuredMetrics": configured_metrics,
        "metricStates": metric_states,
        "metricUnits": units,
        "metricLimits": _metric_limits(generator),
        "capabilities": _effective_capabilities(generator, status, binding_present),
        "telemetrySource": telemetry_source
        if telemetry_source
        else "last_known"
        if telemetry_stale and values
        else "rapid_scada"
        if not telemetry_stale and binding_present and status in {"online", "fault", "connected", "partial"}
        else "none",
        "rapidDeviceNum": generator.get("rapid_device_num"),
        "telemetryStale": bool(telemetry_stale),
        "staleMetrics": stale_metrics,
        "lastTelemetryAt": telemetry_at,
        "dataAgeSeconds": max(0, int(time.time()) - int(telemetry_at)) if telemetry_at else None,
        "lastError": error,
        "health": health or {},
    }


def _overlay_generators(generators, *, ibcom_only=False):
    previous_scope = getattr(_overlay_scope, "packs", None)
    _overlay_scope.packs = {} if previous_scope is None else previous_scope
    try:
        return _overlay_generators_body(generators, ibcom_only=ibcom_only)
    finally:
        _overlay_scope.packs = previous_scope


def _overlay_generators_body(generators, *, ibcom_only=False):
    bindings = load_bindings()
    bridge_status = _load_bridge_status()
    port_index = _bridge_port_index(bridge_status)
    binding_index = _BindingIndex(bindings)
    _reload_snapshot_preload()
    matched = []
    all_channels = []

    for generator in generators:
        binding = binding_index.binding_for(generator)
        matched.append(binding)
    # Q01 R2 #293: o reader lê sempre os canais de TODOS os bindings, mesmo numa consulta
    # filtrada por gerador. Assim um líder filtrado nunca deixa o cache cobrindo só parte
    # do parque para a consulta ampla seguinte.
    for item in bindings:
        for cfg in (item.get("channels") or {}).values():
            if "cnl" in cfg:
                all_channels.append(int(cfg["cnl"]))

    if ibcom_only:
        # Bomba IB-COM (FAB-0099): não dispara o reader .NET do parque; sem leitura IB-COM o
        # gerador cai no caminho Rapid sem valores e nada é gravado.
        channel_data, read_error = {}, ""
    else:
        channel_data, read_error = read_channels(all_channels)
    if read_error == READER_BUSY_ERROR:
        read_error = ""  # sem amostra ainda: tratado por gerador como "pendente", não erro
    collection_error = _collector_error()
    collector_pending = collection_error == COLLECTOR_PENDING_ERROR
    if collector_pending:
        collection_error = ""  # sem verificação concluída ainda: pendente em todo gerador
    mutation = _mutation_window()
    mutation_note = ""
    if mutation:
        mutation_note = f"{mutation.get('operation') or 'mutation'}:{mutation.get('generatorId') or '?'}"
        if read_error:
            with _cache_lock:
                channel_data = _cached_channels(sorted(set(all_channels)))
            read_error = ""
        collection_error = ""
    result = []

    for generator, binding in zip(generators, matched):
        configured = sorted((binding.get("channels") or {}).keys()) if binding else []
        health = _transport_health(generator, bridge_status, port_index)
        acquisition_at, device_error = _device_collection_at(generator)
        snapshot = latest_telemetry_snapshot(generator["id"])
        last_known_at: dict[str, int] = {}

        def last_known():
            """(valores, definidos, carimbo do mais antigo exibido); carimbo por métrica em
            last_known_at. Sem valor exibido, o carimbo é o do último snapshot. Algum valor
            de proveniência desconhecida: carimbo None (idade desconhecida, nunca recente)."""
            last_known_at.clear()
            if not snapshot:
                return {}, [], None
            # Regra operacional: somente combustível, manutenção e horímetro
            # permanecem no card quando a leitura atual deixa de existir.
            allowed = set(configured) & _LAST_KNOWN_CARD_METRICS
            values = {}
            for key, value in snapshot["values"].items():
                if key not in allowed:
                    continue
                try:
                    numeric = float(value)
                    if not math.isfinite(numeric):
                        continue
                    cfg = (binding.get("channels") or {}).get(key) or {}
                    scale = float(cfg.get("scale", 1.0))
                    raw_value = numeric / scale if scale else numeric
                except (TypeError, ValueError, ZeroDivisionError, OverflowError):
                    continue
                if _is_undefined_raw(generator, key, raw_value):
                    continue
                if not _metric_value_in_documented_range(generator, key, numeric):
                    continue
                # Combustível é percentual físico; qualquer last-known fora da
                # faixa é dado inválido, nunca deve reaparecer no card.
                if (
                    str(generator.get("controller_type") or "").strip().upper() == "DSE"
                    and key == "fuel_level"
                    and not 0.0 <= numeric <= 100.0
                ):
                    continue
                values[key] = value
                last_known_at[key] = int(snapshot["metric_at"].get(key, UNKNOWN_METRIC_AT))
            defined = [key for key in snapshot["defined"] if key in values]
            if last_known_at:
                stamps = [_known_at(at) for at in last_known_at.values()]
                return values, defined, None if None in stamps else min(stamps)
            return values, defined, _known_at(snapshot["updated_at"])

        if not generator.get("enabled"):
            health.update({"controller": "unknown", "telemetry": "not_configured"})
            result.append(
                _frontend_generator(
                    generator,
                    {},
                    "disabled",
                    defined=[],
                    configured_metrics=configured,
                    binding_present=bool(binding),
                    health=health,
                )
            )
            continue

        if not binding:
            health.update({"controller": "unknown", "telemetry": "not_configured"})
            pack = _pack(generator)
            production_profile = bool(
                pack
                and pack.get("lifecycle") == "production"
                and (pack.get("capabilities") or {}).get("telemetry")
            )
            if production_profile:
                state = "connected" if health.get("transport") == "connected" else "offline"
                detail = "Controladora com perfil de produção, sem vínculo no motor de telemetria"
            else:
                state = "not_configured"
                detail = "Sem perfil de telemetria de produção homologado"
            result.append(
                _frontend_generator(
                    generator,
                    {},
                    state,
                    detail,
                    defined=[],
                    configured_metrics=[],
                    binding_present=False,
                    health=health,
                )
            )
            continue

        ibcom_mode = os.environ.get("RC_IBCOM_WEB_MODE", "direct").strip().lower() or "direct"
        # FAB-0099: o produtor de snapshot é por FONTE. O IB-COM é coletado só no processo que
        # roda o coletor (API, ibcom_web.start_background); o worker com
        # RC_IBCOM_WEB_MODE=snapshot (drop-in 70-ibcom-snapshot.conf) apenas lê o que a API
        # gravou. Leitura IB-COM direta -> persiste aqui; eco do snapshot -> só memória (não
        # sobrescreve com dado mais velho a linha que a API acabou de gravar).
        ibcom_echo = ibcom_mode == "snapshot" and ibcom_web.supports(generator)
        if ibcom_echo:
            web_data = None
            web_error = ""
            web_metric_at = {}
            if snapshot:
                stale_after = _env_seconds("RC_IBCOM_WEB_STALE_SECONDS", 20.0, 5.0, 3600.0)
                # FAB-0097 R2: só métricas cuja PRÓPRIA amostra é recente; um last-known
                # herdado no snapshot não vira leitura IB-COM atual.
                now_epoch = time.time()
                fresh = {
                    key: value
                    for key, value in (snapshot.get("values") or {}).items()
                    if key in snapshot["defined"]
                    and _known_at(snapshot["metric_at"].get(key)) is not None
                    and 0 <= now_epoch - snapshot["metric_at"][key] <= stale_after
                }
                if fresh:
                    web_metric_at = {key: snapshot["metric_at"][key] for key in fresh}
                    web_data = {"values": fresh, "at": min(web_metric_at.values())}
                else:
                    web_error = "Snapshot IB-COM expirado"
        else:
            web_data, web_error = ibcom_web.telemetry(generator)
            web_metric_at = {}
        if web_data:
            values = dict(web_data.get("values") or {})
            invalid_values = []
            for key, value in list(values.items()):
                try:
                    numeric = float(value)
                except (TypeError, ValueError, OverflowError):
                    invalid_values.append(key)
                    values.pop(key, None)
                    continue
                if not math.isfinite(numeric) or not _metric_value_in_documented_range(
                    generator, key, numeric
                ):
                    invalid_values.append(key)
                    values.pop(key, None)
                    continue
                if key == "power_factor" and not -1.001 <= numeric <= 1.001:
                    invalid_values.append(key)
                    values.pop(key, None)

            derived = _derive_breaker_feedback(values)
            if derived:
                configured = sorted(set([*configured, *derived]))
            defined = sorted(values.keys())
            web_at = int(web_data.get("at") or time.time())
            controller_ok = _has_controller_health(values, configured)
            health.update(
                {
                    "transport": "connected",
                    "controller": "responding" if controller_ok else "partial",
                    "telemetry": "fresh"
                    if controller_ok and not invalid_values and not web_error
                    else "partial",
                }
            )
            previous_values, _previous_defined, _previous_at = last_known()
            display_values = {**previous_values, **values}
            stale_metrics = sorted(set(display_values) - set(defined))
            metric_at = {
                key: web_metric_at.get(key, web_at) if key in values else last_known_at.get(key, UNKNOWN_METRIC_AT)
                for key in display_values
            }
            if values:
                queue_telemetry_snapshot(
                    generator["id"],
                    display_values,
                    defined,
                    metric_at=metric_at,
                    updated_at=web_at,
                    persist=not ibcom_echo,
                    min_seconds=None if ibcom_echo else IBCOM_SNAPSHOT_MIN_SECONDS,
                )
            detail_parts = []
            if web_error:
                detail_parts.append(web_error)
            if invalid_values:
                detail_parts.append(
                    "Valores IB-COM inválidos: " + ", ".join(sorted(invalid_values))
                )
            if not controller_ok:
                detail_parts.append("IB-COM sem métrica de saúde válida")
            result.append(
                _frontend_generator(
                    generator,
                    display_values,
                    "online" if controller_ok and not web_error else "partial",
                    "; ".join(detail_parts),
                    defined=defined,
                    configured_metrics=configured,
                    binding_present=True,
                    health=health,
                    telemetry_at=web_at,
                    telemetry_source="ibcom_web",
                    stale_metrics=stale_metrics,
                    metric_at=metric_at,
                )
            )
            continue

        values = {}
        invalid_values = []
        for key, cfg in (binding.get("channels") or {}).items():
            item = channel_data.get(int(cfg["cnl"]))
            if not item or not item.get("defined"):
                continue
            raw_value = item.get("val")
            if _is_undefined_raw(generator, key, raw_value):
                continue
            try:
                scale = float(cfg.get("scale", 1.0))
                value = float(raw_value) * scale
            except (TypeError, ValueError, OverflowError):
                invalid_values.append(key)
                continue
            if not math.isfinite(value):
                invalid_values.append(key)
                continue
            if not _metric_value_in_documented_range(generator, key, value):
                invalid_values.append(key)
                continue
            # PF físico é adimensional e deve permanecer no intervalo [-1, 1].
            # Qualquer valor fora disso é erro de mapa/escala ou sentinela.
            if key == "power_factor" and not -1.001 <= value <= 1.001:
                invalid_values.append(key)
                continue
            values[key] = (
                int(round(value))
                if abs(value - round(value)) < 1e-9
                and key not in {"frequency", "mains_frequency", "bus_frequency"}
                else round(value, 3)
            )

        derived = [*_derive_breaker_feedback(values), *_derive_dse_status(generator, values)]
        if derived:
            configured = sorted(set([*configured, *derived]))
        defined = sorted(values.keys())

        covered = any(
            int(cfg["cnl"]) in channel_data
            for cfg in (binding.get("channels") or {}).values()
            if "cnl" in cfg
        )
        if (
            (not covered or collector_pending)
            and not (read_error or collection_error or device_error)
            and health.get("transport") != "disconnected"
        ):
            # Nenhuma amostra dos canais deste gerador ainda (cold start ou binding novo), ou
            # 1ª verificação do coletor em curso. Não é perda de comunicação nem leitura sem
            # dados: fica pendente, sem valores e sem renovar frescor (lastTelemetryAt = último
            # snapshot comprovado, se houver).
            health.update({"controller": "unknown", "telemetry": "pending"})
            stale_values, _stale_defined, stale_at = last_known()
            row = _frontend_generator(
                generator,
                stale_values,
                "connected" if health.get("transport") == "connected" else "unknown",
                "Aguardando verificação do coletor Rapid"
                if collector_pending
                else "Aguardando primeira amostra do motor de telemetria",
                defined=[],
                configured_metrics=configured,
                binding_present=True,
                health=health,
                telemetry_at=stale_at,
                stale_metrics=list(stale_values),
                metric_at=dict(last_known_at),
            )
            row["telemetryPending"] = True
            result.append(row)
            continue

        sample_at = _sample_at(binding, channel_data)
        sample_error = ""
        if sample_at is not None and time.time() - sample_at > RAPID_SAMPLE_MAX_AGE:
            sample_error = (
                f"Amostra do motor de telemetria expirada ({time.time() - sample_at:.0f}s); "
                "valores em cache não comprovam leitura atual"
            )
        unavailable = read_error or collection_error or device_error or sample_error
        if health.get("transport") == "disconnected":
            unavailable = unavailable or "Transporte desconectado; cache Rapid não comprova telemetria atual"
        if unavailable:
            health.update({"controller": "unknown", "telemetry": "error"})
            state = "offline" if health.get("transport") == "disconnected" else "fault"
            stale_values, _stale_defined, stale_at = last_known()
            result.append(
                _frontend_generator(
                    generator,
                    stale_values,
                    state,
                    unavailable,
                    defined=[],
                    configured_metrics=configured,
                    binding_present=True,
                    health=health,
                    telemetry_at=stale_at,
                    telemetry_stale=True,
                    metric_at=dict(last_known_at),
                )
            )
        elif values:
            previous_values, _previous_defined, _previous_at = last_known()
            display_values = {**previous_values, **values}
            stale_metrics = sorted(set(display_values) - set(defined))
            # Snapshot do card = leitura atual + somente last-known válidos.
            # Não persiste lixo histórico que deixou de ser definido. Gravado em fundo.
            snapshot_values = dict(display_values)
            # Carimbo = instante real da amostra (o mais antigo entre sessão do device e reader).
            stamps = [at for at in (acquisition_at, sample_at) if at is not None]
            telemetry_at = int(min(stamps)) if stamps else int(time.time())
            # FAB-0097 R2: last-known herdado guarda o PRÓPRIO carimbo e fica fora de
            # "defined"; só a leitura atual recebe o carimbo desta amostra.
            snapshot_metric_at = {
                key: (telemetry_at if key in values else last_known_at.get(key, UNKNOWN_METRIC_AT))
                for key in snapshot_values
            }
            queue_telemetry_snapshot(
                generator["id"],
                snapshot_values,
                sorted(values.keys()),
                metric_at=snapshot_metric_at,
                updated_at=telemetry_at,
            )
            controller_ok = _has_controller_health(values, configured)
            health.update(
                {
                    "controller": "responding" if controller_ok else "partial",
                    "telemetry": "fresh" if controller_ok and not invalid_values else "partial",
                }
            )
            detail_parts = []
            if not controller_ok:
                detail_parts.append("Telemetria parcial sem métrica de saúde da controladora")
            if invalid_values:
                detail_parts.append(
                    "Canais Rapid com valor inválido: " + ", ".join(sorted(invalid_values))
                )
            alarm_active = bool(values.get("alarm_active"))
            result.append(
                _frontend_generator(
                    generator,
                    display_values,
                    "fault" if alarm_active else "online" if controller_ok else "partial",
                    "; ".join(detail_parts),
                    defined=defined,
                    configured_metrics=configured,
                    binding_present=True,
                    health=health,
                    telemetry_at=telemetry_at,
                    stale_metrics=stale_metrics,
                    metric_at=snapshot_metric_at,
                )
            )
        elif invalid_values:
            health.update({"controller": "unknown", "telemetry": "invalid"})
            stale_values, _stale_defined, stale_at = last_known()
            result.append(
                _frontend_generator(
                    generator,
                    stale_values,
                    "fault",
                    "Motor de telemetria retornou apenas valores inválidos: "
                    + ", ".join(sorted(invalid_values)),
                    defined=[],
                    configured_metrics=configured,
                    binding_present=True,
                    health=health,
                    telemetry_at=stale_at,
                    telemetry_stale=True,
                    metric_at=dict(last_known_at),
                )
            )
        else:
            health.update({"controller": "unknown", "telemetry": "no_data"})
            state = (
                "connected" if health.get("transport") == "connected" else "offline"
            )
            stale_values, _stale_defined, stale_at = last_known()
            result.append(
                _frontend_generator(
                    generator,
                    stale_values,
                    state,
                    "Motor de telemetria sem dados definidos para esta controladora",
                    defined=[],
                    configured_metrics=configured,
                    binding_present=True,
                    health=health,
                    telemetry_at=stale_at,
                    telemetry_stale=True,
                    metric_at=dict(last_known_at),
                )
            )

    if mutation_note:  # FAB-0097 R1: identifica a janela de mutação em curso em cada linha
        for row in result:
            row["health"]["rapidMutation"] = mutation_note
    return result


# FAB-0099: bomba de snapshot IB-COM no processo do coletor (API), independente de GET.
# Alarme/evento/histórico do worker (RC_IBCOM_WEB_MODE=snapshot) precisam do snapshot IB-COM
# gravado mesmo sem nenhum painel aberto. A cada RC_IBCOM_SNAPSHOT_PUMP_SECONDS (padrão 10 s)
# a bomba compõe só os geradores IB-COM pelo MESMO caminho do overlay (mesma validação e
# carimbo), sem reader .NET, e persiste a leitura direta (persist=True). Não abre sessão
# nova: usa o cache do coletor (ibcom_web.telemetry). Num processo em modo snapshot não faz nada.
IBCOM_PUMP_SECONDS = _env_seconds("RC_IBCOM_SNAPSHOT_PUMP_SECONDS", 10.0, 2.0, 3600.0)
_ibcom_pump: dict = {"thread": None, "stop": threading.Event(), "ticks": 0, "errors": 0, "failing": False}
_ibcom_pump_lock = threading.Lock()


def ibcom_snapshot_pump_tick(generator_provider) -> int:
    """Uma passada da bomba: devolve quantos geradores IB-COM foram compostos."""
    mode = os.environ.get("RC_IBCOM_WEB_MODE", "direct").strip().lower() or "direct"
    if mode == "snapshot":
        return 0  # este processo não é o coletor: só lê o snapshot
    generators = [
        g for g in generator_provider()
        if g.get("enabled") and ibcom_web.supports(g)
    ]
    if generators:
        _overlay_generators(generators, ibcom_only=True)
    return len(generators)


IBCOM_PUMP_STOP_MAX_SECONDS = 60.0
IBCOM_PUMP_STOP_SECONDS = _env_seconds(
    "RC_IBCOM_SNAPSHOT_PUMP_STOP_SECONDS", 5.0, 0.1, IBCOM_PUMP_STOP_MAX_SECONDS
)


def _pump_thread_alive() -> bool:
    thread = _ibcom_pump["thread"]
    return bool(thread is not None and thread.is_alive())


def start_ibcom_snapshot_pump(generator_provider) -> bool:
    """Inicia a bomba (idempotente). Chamada pela API junto com ibcom_web.start_background.

    Devolve True se a bomba está rodando ao final. Se uma bomba anterior ainda está encerrando
    (presa numa passada), espera até IBCOM_PUMP_STOP_SECONDS; se não terminar, NÃO inicia uma
    segunda (duas bombas no mesmo processo) e registra o alerta.
    """
    with _ibcom_pump_lock:
        thread = _ibcom_pump["thread"]
        if thread is not None and thread.is_alive():
            if not _ibcom_pump["stop"].is_set():
                return True
            thread.join(IBCOM_PUMP_STOP_SECONDS)
            if thread.is_alive():
                print("[rapid] ALERTA: bomba IB-COM anterior ainda não terminou; nova bomba não iniciada",
                      flush=True)
                return False
        stop = threading.Event()
        _ibcom_pump["stop"] = stop

        def run() -> None:
            while not stop.is_set():
                try:
                    ibcom_snapshot_pump_tick(generator_provider)
                    _ibcom_pump["ticks"] += 1
                    if _ibcom_pump["failing"]:
                        print("[rapid] bomba IB-COM recuperada", flush=True)
                    _ibcom_pump["failing"] = False
                except Exception as exc:  # noqa: BLE001 - a bomba nunca morre
                    _ibcom_pump["errors"] += 1
                    if not _ibcom_pump["failing"]:  # loga só a transição
                        print(f"[rapid] bomba IB-COM falhou: {type(exc).__name__}: {exc}", flush=True)
                    _ibcom_pump["failing"] = True
                stop.wait(IBCOM_PUMP_SECONDS)

        thread = threading.Thread(target=run, name="rc-ibcom-snapshot-pump", daemon=True)
        _ibcom_pump["thread"] = thread
        thread.start()
        return True


def stop_ibcom_snapshot_pump(timeout: float | None = None) -> bool:
    """Pede o fim da bomba e ESPERA a thread terminar, com prazo.

    Devolve True se terminou (ou não havia bomba). Se a passada em curso não terminar no prazo
    (ex.: presa na coleta ou numa leitura do banco), devolve False, registra o alerta e mantém a
    referência à thread: stats segue o estado real (running=True, stopping=True) até ela sair.
    """
    limit = IBCOM_PUMP_STOP_SECONDS
    if timeout is not None:
        requested = float(timeout)
        # Prazo explícito infinito/NaN viraria OverflowError no join (rev 53): limita ao teto.
        limit = min(IBCOM_PUMP_STOP_MAX_SECONDS, max(0.0, requested)) if math.isfinite(requested) \
            else IBCOM_PUMP_STOP_MAX_SECONDS
    with _ibcom_pump_lock:
        thread = _ibcom_pump["thread"]
        _ibcom_pump["stop"].set()
    if thread is None:
        return True
    thread.join(limit)
    if thread.is_alive():
        print(f"[rapid] ALERTA: bomba IB-COM não terminou em {limit:.1f}s (passada em curso); "
              "segue encerrando", flush=True)
        return False
    with _ibcom_pump_lock:
        if _ibcom_pump["thread"] is thread:
            _ibcom_pump["thread"] = None
    return True


def ibcom_snapshot_pump_stats() -> dict:
    alive = _pump_thread_alive()
    return {
        "running": alive,  # estado real da thread, não o pedido de parada
        "stopping": alive and _ibcom_pump["stop"].is_set(),
        "ticks": _ibcom_pump["ticks"],
        "errors": _ibcom_pump["errors"],
        "intervalSeconds": IBCOM_PUMP_SECONDS,
    }


def overlay_generators(generators):
    """Combina inventário persistido com telemetria sem permitir que a telemetria apague o parque."""
    generators = list(generators)
    try:
        return _overlay_generators(generators)
    except Exception as exc:
        print(f"[rapid] falha ao compor overlay: {type(exc).__name__}: {exc}", flush=True)
        detail = f"Telemetria Rapid indisponível ({type(exc).__name__})"
        return [
            _frontend_generator(
                generator,
                {},
                "offline",
                detail,
                defined=[],
                configured_metrics=[],
                binding_present=False,
                health={
                    "transport": "unknown",
                    "controller": "unknown",
                    "telemetry": "error",
                },
            )
            for generator in generators
        ]


def _current_metric_keys(generator: dict) -> set[str]:
    if generator.get("telemetryStale"):
        return set()
    metrics = generator.get("definedMetrics")
    if metrics is None:
        metrics = generator.get("availableMetrics") or []
    return set(metrics)


def dashboard(generators):
    def effective_status(generator):
        status = generator.get("status")
        if status == "nao_configurado":
            return status
        if generator.get("telemetryStale"):
            return "offline"
        return status

    return {
        "total": len(generators),
        "online": sum(effective_status(g) == "online" for g in generators),
        # FAB-0123: comunicando = online + em alarme mas respondendo (não some como offline).
        "communicating": sum(
            bool(g.get("communicating")) and not g.get("telemetryStale") for g in generators
        ),
        "onlineWithAlarm": sum(
            bool(g.get("communicating")) and not g.get("telemetryStale") and effective_status(g) == "alerta"
            for g in generators
        ),
        "alerts": sum(effective_status(g) == "alerta" for g in generators),
        "offline": sum(effective_status(g) == "offline" for g in generators),
        "notConfigured": sum(effective_status(g) == "nao_configurado" for g in generators),
        "running": sum(
            "rpm" in _current_metric_keys(g)
            and g.get("rpm") is not None
            and float(g.get("rpm")) > 0
            for g in generators
        ),
        "loadKw": round(
            sum(
                float(g.get("load") or 0)
                for g in generators
                if "power_kw" in _current_metric_keys(g) and g.get("load") is not None
            ),
            3,
        ),
    }
