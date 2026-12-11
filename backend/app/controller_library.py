import copy
import json
import os
import threading
import time
from collections import Counter
from datetime import datetime
from functools import lru_cache
from pathlib import Path

from jsonschema import Draft202012Validator

from .config import PROJECT_ROOT

CATALOG_FILE = PROJECT_ROOT / "controllers" / "catalog" / "catalog-v1.json"
PACK_SCHEMA_FILES = {
    3: PROJECT_ROOT / "controllers" / "schema" / "controller-pack-v3.schema.json",
    4: PROJECT_ROOT / "controllers" / "schema" / "controller-pack-v4.schema.json",
}
SUPPORTED_PACK_SCHEMAS = frozenset(PACK_SCHEMA_FILES)
COMMAND_CAPABILITIES = (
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
)


def _norm(value: object) -> str:
    return " ".join(str(value or "").strip().lower().split())


@lru_cache(maxsize=None)
def _pack_validator(schema_version: int) -> Draft202012Validator:
    schema_file = PACK_SCHEMA_FILES.get(int(schema_version))
    if not schema_file:
        raise ValueError(
            f"Schema de Controller Pack não suportado: {schema_version}; "
            f"suportados={sorted(SUPPORTED_PACK_SCHEMAS)}"
        )
    try:
        schema = json.loads(schema_file.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"Schema de Controller Pack inválido em {schema_file}: {exc}") from exc
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema)


def _validate_pack_schema(data: dict, path: Path) -> None:
    schema_version = int(data.get("schema") or 0)
    errors = sorted(
        _pack_validator(schema_version).iter_errors(data),
        key=lambda error: list(error.absolute_path),
    )
    if not errors:
        return
    parts = []
    for error in errors[:20]:
        location = ".".join(str(item) for item in error.absolute_path) or "<raiz>"
        parts.append(f"{location}: {error.message}")
    raise ValueError(f"Controller Pack fora do schema v3 em {path}: " + "; ".join(parts))


def _documented_read_only_production_contract(pack: dict | None) -> bool:
    """Aceita produção por especificação apenas quando não existe qualquer caminho de escrita.

    Este contrato é propositalmente mais restritivo que um pack field_validated. Ele serve para
    protocolos padronizados e documentados, como DSE GenComm, cuja telemetria pode ser
    materializada em produção sem transformar documentação em validação física de comandos.
    """
    if not pack:
        return False
    capabilities = dict(pack.get("capabilities") or {})
    mapping = dict(pack.get("mapping") or {})
    rapid = dict(pack.get("rapid") or {})
    validation = dict(pack.get("validation") or {})
    return (
        str(pack.get("status") or "") == "production"
        and int(pack.get("schema") or 0) in SUPPORTED_PACK_SCHEMAS
        and capabilities.get("telemetry") is True
        and mapping.get("readOnly") is True
        and bool(mapping.get("registers"))
        and bool(rapid.get("template"))
        and bool(rapid.get("channels"))
        and bool(validation.get("documentation"))
        and validation.get("field") is not True
        and not any(bool(capabilities.get(name)) for name in COMMAND_CAPABILITIES)
    )


def _documented_allowlisted_first_command_contract(pack: dict | None) -> bool:
    """Allow a first field command test only for narrowly scoped, documented executors.

    This does not promote the pack to field_validated. Runtime authorization remains
    fail-closed through generator allowlist, binding identity, live telemetry/prechecks
    and the dedicated privileged executor.
    """
    if not pack:
        return False
    if str(pack.get("status") or "") != "production":
        return False
    if int(pack.get("schema") or 0) not in SUPPORTED_PACK_SCHEMAS:
        return False

    model = str(pack.get("model") or "").strip().casefold()
    expected_executor = {
        "inteligen nt basebox": "ignt_basebox_privileged",
        "intelilite 4 amf 25": "il4_amf25_privileged",
    }.get(model)
    if not expected_executor:
        return False

    firmware = (pack.get("firmware") or {}).get("tested") or []
    validation = pack.get("validation") or {}
    capabilities = pack.get("capabilities") or {}
    commands = pack.get("commands") or {}
    candidates = pack.get("homologationCandidates") or {}
    mapping = pack.get("mapping") or {}

    if not validation.get("documentation") or validation.get("field") is True:
        return False
    if model == "inteligen nt basebox" and not firmware:
        return False
    if model == "intelilite 4 amf 25":
        rpm = (mapping.get("registers") or {}).get("rpm") or {}
        if validation.get("lab") is not True or int(rpm.get("address") or -1) != 1000:
            return False

    if not capabilities.get("telemetry") or not capabilities.get("start") or not capabilities.get("stop"):
        return False
    if any(
        bool(capabilities.get(name))
        for name in COMMAND_CAPABILITIES
        if name not in {"start", "stop"}
    ):
        return False

    for action in ("start", "stop"):
        contract = commands.get(action)
        candidate = candidates.get(action)
        if not isinstance(contract, dict) or not isinstance(candidate, dict):
            return False
        if contract.get("executor") != expected_executor:
            return False
        if contract.get("transport") != "modbus_tcp_direct":
            return False
        if candidate.get("documented") is not True:
            return False
        if str(candidate.get("fieldState") or "") != "authorized_first_field_validation_pending":
            return False
    return True


def pack_is_production_ready(pack: dict | None) -> bool:
    if not pack or pack.get("lifecycle") != "production":
        return False
    field_validated = (
        str(pack.get("status") or "") == "field_validated"
        and int(pack.get("schema") or 0) in SUPPORTED_PACK_SCHEMAS
    )
    return (
        field_validated
        or _documented_read_only_production_contract(pack)
        or _documented_allowlisted_first_command_contract(pack)
    )


def pack_is_lab_onboarding_ready(pack: dict | None) -> bool:
    """Permite cadastro LAB somente quando o pack é estritamente de leitura."""
    if not pack:
        return False
    capabilities = dict(pack.get("capabilities") or {})
    mapping = dict(pack.get("mapping") or {})
    return (
        pack.get("lifecycle") == "lab"
        and int(pack.get("schema") or 0) in SUPPORTED_PACK_SCHEMAS
        and capabilities.get("telemetry") is True
        and mapping.get("readOnly") is True
        and bool(mapping.get("registers"))
        and not any(bool(capabilities.get(name)) for name in COMMAND_CAPABILITIES)
    )


def _catalog_registerable(application: object) -> bool:
    """Todo modelo genset do catálogo pode receber identidade operacional."""
    return _norm(application) == "genset"


def _registration_state(application: object) -> tuple[str, str]:
    """Estado comercial do catálogo sem usar a antiga classificação inventory.

    Gensets sem pack homologado continuam cadastráveis para leitura, diagnóstico e
    homologação. Isso não concede Rapid automático nem comandos industriais.
    """
    if _catalog_registerable(application):
        return "registration_open", "registration_open"
    return "catalog_only", "catalog_only"


def _read_manifest(path: Path, lifecycle: str) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"Controller Pack inválido em {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ValueError(f"Controller Pack inválido em {path}: raiz JSON deve ser objeto")
    _validate_pack_schema(data, path)
    rel = path.relative_to(PROJECT_ROOT).as_posix()
    effective_lifecycle = lifecycle
    if lifecycle == "production":
        field_validated = (
            str(data.get("status") or "") == "field_validated"
            and int(data.get("schema") or 0) in SUPPORTED_PACK_SCHEMAS
        )
        if (
            not field_validated
            and not _documented_read_only_production_contract(data)
            and not _documented_allowlisted_first_command_contract(data)
        ):
            effective_lifecycle = "invalid_production"
    return {
        **data,
        "lifecycle": effective_lifecycle,
        "declaredLifecycle": lifecycle,
        "manifestPath": rel,
        "packId": "/".join(path.parent.relative_to(PROJECT_ROOT / "controllers" / lifecycle).parts),
    }


_PACKS_CACHE_LOCK = threading.Lock()
_PACKS_CACHE_SIGNATURE: tuple[tuple[str, str, int, int], ...] | None = None
_PACKS_CACHE_VALUE: list[dict] | None = None
# RCG-07 Setor 4 (5) / N02 (H12): o inventário (rglob + stat de cada manifesto, ~3 ms) era
# refeito a cada pack_for_model (>= 2 por gerador a cada passada: ~3 s de CPU a cada 5 s com 500
# geradores). Agora é varrido no máximo uma vez por PACK_INVENTORY_TTL s e o índice
# modelo/alias -> pack é montado uma vez por assinatura do inventário. Mudança de manifesto em
# disco continua detectada (pela assinatura) em até PACK_INVENTORY_TTL s.
try:
    PACK_INVENTORY_TTL = min(60.0, max(0.0, float(os.environ.get("RC_PACK_INVENTORY_TTL", "5") or 5)))
except ValueError:
    PACK_INVENTORY_TTL = 5.0
_PACKS_CHECKED_AT: float | None = None
# Single-flight (Q01 rev.35): só uma thread varre o inventário; as demais esperam neste lock e,
# na dupla checagem, usam o resultado dela (1 varredura por TTL mesmo com N threads no miss).
_PACKS_SCAN_LOCK = threading.Lock()
_PACKS_INDEX: dict[str, dict] | None = None
pack_cache_stats = {"inventoryScans": 0, "rebuilds": 0, "lookups": 0}


def invalidate_controller_packs_cache() -> None:
    """Força nova varredura na próxima consulta (ex.: depois de instalar um pack)."""
    global _PACKS_CHECKED_AT
    with _PACKS_CACHE_LOCK:
        _PACKS_CHECKED_AT = None


def _controller_pack_inventory() -> list[tuple[str, Path, int, int]]:
    inventory: list[tuple[str, Path, int, int]] = []
    for lifecycle in ("production", "lab"):
        root = PROJECT_ROOT / "controllers" / lifecycle
        if not root.exists():
            continue
        for path in sorted(root.rglob("manifest.json")):
            stat = path.stat()
            inventory.append((lifecycle, path, stat.st_mtime_ns, stat.st_size))
    return inventory


def list_controller_packs() -> list[dict]:
    def fresh() -> bool:
        return (
            _PACKS_CACHE_VALUE is not None
            and _PACKS_CHECKED_AT is not None
            and time.monotonic() - _PACKS_CHECKED_AT < PACK_INVENTORY_TTL
        )

    with _PACKS_CACHE_LOCK:
        if fresh():
            return _PACKS_CACHE_VALUE
    with _PACKS_SCAN_LOCK:
        return _scan_controller_packs_locked(fresh)


def _scan_controller_packs_locked(fresh) -> list[dict]:
    """Chamada só com _PACKS_SCAN_LOCK: dupla checagem e, se ainda vencido, uma varredura."""
    global _PACKS_CACHE_SIGNATURE, _PACKS_CACHE_VALUE, _PACKS_CHECKED_AT, _PACKS_INDEX

    with _PACKS_CACHE_LOCK:
        if fresh():  # outra thread varreu enquanto esperávamos
            return _PACKS_CACHE_VALUE
    now = time.monotonic()
    inventory = _controller_pack_inventory()
    pack_cache_stats["inventoryScans"] += 1
    signature = tuple(
        (lifecycle, path.as_posix(), mtime_ns, size)
        for lifecycle, path, mtime_ns, size in inventory
    )

    if _PACKS_CACHE_VALUE is not None and signature == _PACKS_CACHE_SIGNATURE:
        with _PACKS_CACHE_LOCK:
            _PACKS_CHECKED_AT = now
            return _PACKS_CACHE_VALUE

    # Leitura dos manifestos fora do lock do cache: consultas com cache válido não esperam.
    result = [_read_manifest(path, lifecycle) for lifecycle, path, _mtime, _size in inventory]
    index: dict[str, dict] = {}
    for pack in result:
        for name in (pack.get("model"), *(pack.get("aliases") or [])):
            key = _norm(name)
            if key and key not in index:  # 1º na ordem do inventário vence, como antes
                index[key] = pack
    with _PACKS_CACHE_LOCK:
        _PACKS_CACHE_SIGNATURE = signature
        _PACKS_CACHE_VALUE = result
        _PACKS_INDEX = index
        _PACKS_CHECKED_AT = now
        pack_cache_stats["rebuilds"] += 1
        return result


def list_controller_catalog() -> list[dict]:
    """Lista catálogo comercial/alvo sem transformar cadastro em homologação."""
    if not CATALOG_FILE.exists():
        return []
    try:
        raw = json.loads(CATALOG_FILE.read_text(encoding="utf-8"))
    except Exception as exc:
        raise ValueError(f"Catálogo de controladoras inválido: {exc}") from exc
    rows = raw.get("controllers") if isinstance(raw, dict) else None
    if not isinstance(rows, list):
        raise ValueError("Catálogo de controladoras inválido: controllers deve ser lista")

    result: list[dict] = []
    for index, row in enumerate(rows, start=1):
        if not isinstance(row, dict) or not str(row.get("model") or "").strip():
            raise ValueError(f"Entrada inválida no catálogo de controladoras: índice {index}")
        manufacturer = str(row.get("manufacturer") or "Desconhecido").strip()
        family = str(row.get("family") or "Outros").strip()
        model = str(row["model"]).strip()
        application = str(row.get("application") or "other")
        catalog_status, onboarding_mode = _registration_state(application)
        result.append(
            {
                **row,
                "catalogId": row.get("catalogId") or f"catalog-{index:03d}",
                "manufacturer": manufacturer,
                "family": family,
                "model": model,
                "application": application,
                "category": str(row.get("category") or "other"),
                "status": catalog_status,
                "catalogStatus": catalog_status,
                "provisionable": False,
                "registerable": _catalog_registerable(application),
                "onboardingMode": onboarding_mode,
            }
        )
    return result


def _pack_name_index(packs: list[dict]) -> dict[str, dict]:
    index: dict[str, dict] = {}
    for pack in packs:
        names = [pack.get("model"), *(pack.get("aliases") or [])]
        for name in names:
            key = _norm(name)
            if key and key not in index:
                index[key] = pack
    return index

def _pack_telemetry_state(pack: dict | None) -> dict:
    if not pack:
        return {
            "validatedTelemetry": [],
            "documentedTelemetry": [],
            "metricUnits": {},
            "metricLimits": {},
        }
    return {
        "validatedTelemetry": list(pack.get("validatedTelemetry") or []),
        "documentedTelemetry": list(pack.get("documentedTelemetry") or []),
        "metricUnits": dict(pack.get("metricUnits") or {}),
        "metricLimits": dict(pack.get("metricLimits") or {}),
    }


def _firmware_state(pack: dict | None) -> dict:
    firmware = (pack or {}).get("firmware") or {}
    tested = [str(item).strip() for item in (firmware.get("tested") or []) if str(item).strip()]
    return {
        "testedFirmware": tested,
        "firmwareMatrixComplete": bool(tested),
    }


# RCG-07 FAB-0089 (Q01 B5 / E01 N21, H05) — PONTO ÚNICO da regra de homologação de comando.
# Usado pela API (control.command_contract) e pela bridge (socket de controle).
#
# Operação normal: só "field_validated" libera a escrita.
# "authorized_first_field_validation_pending" (BaseBox, InteliLite 4 AMF 25, InteliCompact NT)
# só libera dentro de um MODO DE VALIDAÇÃO EM CAMPO explícito: por gerador, com expiração,
# ligado por configuração e desligado por padrão (revisão Q01 FAB-0092-REVISAO-LOCAL-01, ordem do
# diretor sec. 13: não liberar modelo não homologado). Cada uso é auditado pelo chamador.
#   RC_FIELD_VALIDATION_WINDOWS="<generator_id>@<expiração ISO-8601 UTC>[,...]"
#   ex.: gen-abc123@2026-12-11T18:00:00Z
# Entrada sem expiração, ilegível, vencida ou com expiração além de
# FIELD_VALIDATION_WINDOW_MAX_SECONDS no futuro é ignorada (fail-closed).
# Qualquer outro fieldState ("pending", "lab_path_prepared_...", ausente) bloqueia sempre.
COMMAND_FIELD_STATE_VALIDATED = "field_validated"
COMMAND_FIELD_STATE_FIRST_VALIDATION = "authorized_first_field_validation_pending"
FIELD_VALIDATION_WINDOWS_ENV = "RC_FIELD_VALIDATION_WINDOWS"
FIELD_VALIDATION_WINDOW_MAX_SECONDS = 72 * 3600


def field_validation_windows(raw: str | None = None, now: float | None = None) -> dict[str, float]:
    """Janelas válidas {generator_id: expiração epoch}. Sem configuração: vazio (desligado)."""
    raw = os.environ.get(FIELD_VALIDATION_WINDOWS_ENV, "") if raw is None else raw
    now = time.time() if now is None else now
    windows: dict[str, float] = {}
    for item in str(raw or "").split(","):
        generator_id, sep, expiry = item.strip().partition("@")
        generator_id = generator_id.strip()
        if not generator_id or not sep:
            continue
        try:
            parsed = datetime.fromisoformat(expiry.strip().replace("Z", "+00:00"))
        except ValueError:
            continue
        if parsed.tzinfo is None:
            continue
        expires_at = parsed.timestamp()
        if now < expires_at <= now + FIELD_VALIDATION_WINDOW_MAX_SECONDS:
            windows[generator_id] = expires_at
    return windows


def command_homologation_decision(
    pack: dict | None,
    action: object,
    generator_id: object = None,
    *,
    windows: dict[str, float] | None = None,
) -> dict:
    """Decisão da regra: {"allowed", "reason", "mode": "normal"|"field_validation", "expiresAt"}.

    Exige no próprio pack ``capabilities[ação] is True`` e contrato em ``commands[ação]``; o
    fieldState decide o modo. Gate de ambiente e allowlist nunca substituem a regra.
    """
    action = str(action or "").strip().lower()
    label = action.upper() or "-"

    def blocked(reason: str) -> dict:
        return {"allowed": False, "reason": reason, "mode": None, "expiresAt": None}

    if not pack:
        return blocked("Controller Pack não encontrado")
    if dict(pack.get("capabilities") or {}).get(action) is not True:
        return blocked(f"capability de comando {label} desligada no Controller Pack")
    commands = pack.get("commands") or {}
    if not isinstance(commands, dict) or not isinstance(commands.get(action), dict):
        return blocked(f"Controller Pack sem contrato de comando {label} (commands vazio)")
    candidate = dict((pack.get("homologationCandidates") or {}).get(action) or {})
    field_state = str(candidate.get("fieldState") or "").strip()
    if field_state == COMMAND_FIELD_STATE_VALIDATED:
        return {"allowed": True, "reason": None, "mode": "normal", "expiresAt": None}
    if field_state == COMMAND_FIELD_STATE_FIRST_VALIDATION:
        windows = field_validation_windows() if windows is None else windows
        expires_at = windows.get(str(generator_id or ""))
        if expires_at:
            return {"allowed": True, "reason": None, "mode": "field_validation", "expiresAt": expires_at}
        return blocked(
            f"{label} sem validação em campo concluída (fieldState={field_state}); só liberado em "
            f"modo de validação em campo configurado para este gerador ({FIELD_VALIDATION_WINDOWS_ENV})"
        )
    return blocked(
        f"validação em campo de {label} não registrada no Controller Pack "
        f"(fieldState={field_state or 'ausente'})"
    )


def command_homologation_block(
    pack: dict | None, action: object, generator_id: object = None
) -> str | None:
    """Motivo do bloqueio de ``action`` pela regra única, ou None se a escrita é permitida."""
    decision = command_homologation_decision(pack, action, generator_id)
    return None if decision["allowed"] else decision["reason"]


def command_firmware_approval(pack: dict | None, firmware: object) -> tuple[bool, str]:
    """Autoriza escrita somente para firmware explicitamente homologado no pack.

    Para comandos industriais, ausência de inventário, matriz vazia ou versão fora
    de firmware.tested são sempre fail-closed. Faixas min/max não substituem
    evidência de homologação de uma versão exata.
    """
    actual = str(firmware or "").strip()
    if not actual:
        return False, "firmware da controladora não foi inventariado"

    firmware_contract = (pack or {}).get("firmware") or {}
    tested = [
        str(item).strip()
        for item in (firmware_contract.get("tested") or [])
        if str(item).strip()
    ]
    if not tested:
        return False, "Controller Pack não possui firmware.tested homologado para comando"

    normalized = actual.casefold()
    approved = {item.casefold() for item in tested}
    if normalized not in approved:
        return (
            False,
            f"firmware {actual} não consta na matriz homologada do Controller Pack",
        )
    return True, f"firmware {actual} homologado para comando"


def _effective_onboarding_mode(
    *, production_ready: bool, lab_ready: bool, application: object
) -> str:
    if production_ready:
        return "production"
    if lab_ready:
        return "lab_read_only"
    return _registration_state(application)[1]


def controller_catalog_with_state(packs: list[dict] | None = None) -> list[dict]:
    packs = packs if packs is not None else list_controller_packs()
    by_name = _pack_name_index(packs)
    catalog = list_controller_catalog()
    result: list[dict] = []
    seen: set[str] = set()

    for row in catalog:
        key = _norm(row.get("model"))
        pack = by_name.get(key)
        seen.add(key)
        production_ready = pack_is_production_ready(pack)
        lab_ready = pack_is_lab_onboarding_ready(pack)
        catalog_registerable = _catalog_registerable(row.get("application"))
        result.append(
            {
                **row,
                "packId": pack.get("packId") if pack else None,
                "packLifecycle": pack.get("lifecycle") if pack else None,
                "packStatus": pack.get("status") if pack else None,
                "schema": pack.get("schema") if pack else None,
                "protocols": list(pack.get("protocols") or []) if pack else [],
                "transports": list(pack.get("transports") or []) if pack else [],
                "capabilities": dict(pack.get("capabilities") or {}) if pack else {},
                **_pack_telemetry_state(pack),
                **_firmware_state(pack),
                "provisionable": production_ready,
                "registerable": production_ready or lab_ready or catalog_registerable,
                "onboardingMode": _effective_onboarding_mode(
                    production_ready=production_ready,
                    lab_ready=lab_ready,
                    application=row.get("application"),
                ),
            }
        )

    for pack in packs:
        key = _norm(pack.get("model"))
        if not key or key in seen:
            continue
        application = pack.get("application") or "genset"
        production_ready = pack_is_production_ready(pack)
        lab_ready = pack_is_lab_onboarding_ready(pack)
        catalog_registerable = _catalog_registerable(application)
        result.append(
            {
                "catalogId": f"pack-{pack.get('packId')}",
                "manufacturer": pack.get("manufacturer") or "Desconhecido",
                "family": pack.get("family") or "Outros",
                "model": pack.get("model") or pack.get("packId"),
                "application": application,
                "category": pack.get("category") or "pack_only",
                "status": "pack_only",
                "catalogStatus": "pack_only",
                "packId": pack.get("packId"),
                "packLifecycle": pack.get("lifecycle"),
                "packStatus": pack.get("status"),
                "schema": pack.get("schema"),
                "protocols": list(pack.get("protocols") or []),
                "transports": list(pack.get("transports") or []),
                "capabilities": dict(pack.get("capabilities") or {}),
                **_pack_telemetry_state(pack),
                **_firmware_state(pack),
                "provisionable": production_ready,
                "registerable": production_ready or lab_ready or catalog_registerable,
                "onboardingMode": _effective_onboarding_mode(
                    production_ready=production_ready,
                    lab_ready=lab_ready,
                    application=application,
                ),
                "notes": pack.get("notes") or "",
            }
        )

    return sorted(
        result,
        key=lambda x: (
            _norm(x.get("manufacturer")),
            _norm(x.get("family")),
            _norm(x.get("model")),
        ),
    )


def library_summary() -> dict:
    packs = list_controller_packs()
    catalog = controller_catalog_with_state(packs)
    manufacturers: dict[str, dict] = {}
    protocols = Counter()
    transports = Counter()

    for row in catalog:
        manufacturer = str(row.get("manufacturer") or "Desconhecido")
        item = manufacturers.setdefault(
            manufacturer,
            {
                "id": manufacturer.lower().replace(" ", "-"),
                "name": manufacturer,
                "models": 0,
                "production": 0,
                "lab": 0,
                "registrationOpen": 0,
            },
        )
        item["models"] += 1
        lifecycle = row.get("packLifecycle")
        if lifecycle == "production":
            item["production"] += 1
        elif lifecycle == "lab":
            item["lab"] += 1
        elif row.get("registerable"):
            item["registrationOpen"] += 1

    for pack in packs:
        for proto in pack.get("protocols") or []:
            protocols[str(proto)] += 1
        for transport in pack.get("transports") or []:
            transports[str(transport)] += 1

    return {
        "packs": packs,
        "catalog": catalog,
        "manufacturers": sorted(manufacturers.values(), key=lambda x: x["name"].lower()),
        "protocols": [
            {"id": name, "name": name, "packs": count}
            for name, count in sorted(protocols.items())
        ],
        "transports": [
            {"id": name, "name": name, "packs": count}
            for name, count in sorted(transports.items())
        ],
        "counts": {
            "total": len(packs),
            "production": sum(pack_is_production_ready(p) for p in packs),
            "lab": sum(p.get("lifecycle") == "lab" for p in packs),
            "invalidProduction": sum(p.get("lifecycle") == "invalid_production" for p in packs),
            "catalogTotal": len(catalog),
            "catalogProvisionable": sum(bool(row.get("provisionable")) for row in catalog),
            "catalogRegisterable": sum(bool(row.get("registerable")) for row in catalog),
            "catalogRegistrationOpen": sum(
                row.get("onboardingMode") == "registration_open" for row in catalog
            ),
            "productionWithoutFirmwareMatrix": sum(
                bool(row.get("provisionable")) and not bool(row.get("firmwareMatrixComplete"))
                for row in catalog
            ),
        },
    }


def pack_for_model(model: str) -> dict | None:
    wanted = _norm(model)
    if not wanted:
        return None
    pack_cache_stats["lookups"] += 1
    list_controller_packs()  # revalida o inventário (no máximo 1x por PACK_INVENTORY_TTL)
    with _PACKS_CACHE_LOCK:
        index = _PACKS_INDEX or {}
    return index.get(wanted)


# FAB-0097 R2: catalog_for_model reconstruía o catálogo inteiro (arquivo + packs) a cada
# chamada; o overlay chamava 1x por gerador (~6 ms cada: 6 s com 1000 geradores). O índice
# nome/alias -> linha é montado uma vez por (lista de packs em cache, assinatura do arquivo
# do catálogo). Mudança de manifesto ou do catálogo em disco invalida o índice.
_CATALOG_INDEX_LOCK = threading.Lock()
_CATALOG_INDEX_KEY: tuple | None = None
_CATALOG_INDEX: dict[str, dict] = {}
catalog_index_stats = {"rebuilds": 0}


def _catalog_file_signature() -> tuple[int, int] | None:
    try:
        stat = CATALOG_FILE.stat()
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def _catalog_index() -> dict[str, dict]:
    global _CATALOG_INDEX_KEY, _CATALOG_INDEX
    packs = list_controller_packs()
    file_signature = _catalog_file_signature()
    with _CATALOG_INDEX_LOCK:
        key = _CATALOG_INDEX_KEY
        if key is not None and key[0] is packs and key[1] == file_signature:
            return _CATALOG_INDEX
        index: dict[str, dict] = {}
        # Mesma ordem e mesma regra de antes: a 1ª linha (ordem do catálogo) cujo modelo ou
        # alias coincide vence.
        for row in controller_catalog_with_state(packs):
            for name in (row.get("model"), *(row.get("aliases") or [])):
                normalized = _norm(name)
                if normalized and normalized not in index:
                    index[normalized] = row
        # A chave guarda a própria lista de packs: o objeto não é reciclado enquanto em cache.
        _CATALOG_INDEX_KEY = (packs, file_signature)
        _CATALOG_INDEX = index
        catalog_index_stats["rebuilds"] += 1
        return index


def invalidate_catalog_index() -> None:
    global _CATALOG_INDEX_KEY
    with _CATALOG_INDEX_LOCK:
        _CATALOG_INDEX_KEY = None


def catalog_for_model(model: str) -> dict | None:
    wanted = _norm(model)
    if not wanted:
        return None
    row = _catalog_index().get(wanted)
    # Cópia: o chamador pode alterar o dicionário sem contaminar o índice compartilhado.
    return copy.deepcopy(row) if row is not None else None


def catalog_power_topology_hint(model: str):
    """Valor bruto de powerTopology do catálogo para o modelo, sem copiar a linha."""
    wanted = _norm(model)
    if not wanted:
        return None
    row = _catalog_index().get(wanted)
    if row is None:
        return None
    return row.get("powerTopology", row.get("power_topology"))


def channel_catalog(bindings: list[dict]) -> list[dict]:
    rows = []
    for binding in bindings:
        model = binding.get("controller_model") or ""
        device = binding.get("rapid_device_num")
        for key, cfg in (binding.get("channels") or {}).items():
            rows.append(
                {
                    "id": f"{device or 'dev'}:{cfg.get('cnl')}",
                    "name": key,
                    "model": model,
                    "cnl": cfg.get("cnl"),
                    "scale": cfg.get("scale", 1.0),
                    "access": "R",
                    "source": "Motor de telemetria",
                }
            )
    return rows
