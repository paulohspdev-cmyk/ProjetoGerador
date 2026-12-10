import json
import threading
from collections import Counter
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
    global _PACKS_CACHE_SIGNATURE, _PACKS_CACHE_VALUE

    inventory = _controller_pack_inventory()
    signature = tuple(
        (lifecycle, path.as_posix(), mtime_ns, size)
        for lifecycle, path, mtime_ns, size in inventory
    )

    with _PACKS_CACHE_LOCK:
        if _PACKS_CACHE_VALUE is not None and signature == _PACKS_CACHE_SIGNATURE:
            return _PACKS_CACHE_VALUE

        result = [_read_manifest(path, lifecycle) for lifecycle, path, _mtime, _size in inventory]
        _PACKS_CACHE_SIGNATURE = signature
        _PACKS_CACHE_VALUE = result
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


# RCG-07 FAB-0089 (Q01 B5 / E01 N21) — PONTO ÚNICO da regra de homologação de comando.
# Usado pela API (control.command_contract) e pela bridge (socket de controle). Estados de
# validação em campo que liberam a escrita:
#   field_validated                            comando validado em campo;
#   authorized_first_field_validation_pending  autorização registrada da 1ª validação em campo
#                                              (BaseBox, InteliLite 4 AMF 25, InteliCompact NT).
# Qualquer outro ("pending", "lab_path_prepared_...", ausente) bloqueia. Decisão M01 2026-12-10,
# a confirmar com diretor e Q01.
COMMAND_FIELD_STATES_ALLOWED = frozenset({
    "field_validated",
    "authorized_first_field_validation_pending",
})


def command_homologation_block(pack: dict | None, action: object) -> str | None:
    """Motivo do bloqueio de ``action`` pelo próprio pack, ou None se a escrita é permitida.

    Exige as três declarações do pack: ``capabilities[ação] is True``, contrato em
    ``commands[ação]`` e ``homologationCandidates[ação].fieldState`` permitido. Gate de ambiente
    e allowlist apenas restringem; nunca substituem nenhuma das três.
    """
    action = str(action or "").strip().lower()
    label = action.upper() or "-"
    if not pack:
        return "Controller Pack não encontrado"
    if dict(pack.get("capabilities") or {}).get(action) is not True:
        return f"capability de comando {label} desligada no Controller Pack"
    commands = pack.get("commands") or {}
    if not isinstance(commands, dict) or not isinstance(commands.get(action), dict):
        return f"Controller Pack sem contrato de comando {label} (commands vazio)"
    candidate = dict((pack.get("homologationCandidates") or {}).get(action) or {})
    field_state = str(candidate.get("fieldState") or "").strip()
    if field_state not in COMMAND_FIELD_STATES_ALLOWED:
        return (
            f"validação em campo de {label} não registrada no Controller Pack "
            f"(fieldState={field_state or 'ausente'})"
        )
    return None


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
    for pack in list_controller_packs():
        names = [pack.get("model"), *(pack.get("aliases") or [])]
        if any(_norm(name) == wanted for name in names):
            return pack
    return None


def catalog_for_model(model: str) -> dict | None:
    wanted = _norm(model)
    if not wanted:
        return None
    for row in controller_catalog_with_state():
        names = [row.get("model"), *(row.get("aliases") or [])]
        if any(_norm(name) == wanted for name in names):
            return row
    return None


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
