"""Resolução fail-safe da topologia elétrica exibida nos cards de gerador.

A presença instantânea de tensão de rede nunca decide o tipo visual do card.
A resolução usa somente configuração estável: override cadastral, metadados/topologia
de assets, catálogo técnico explicitamente marcado e canais realmente provisionados.
"""

import json
import os
import threading
import time

from . import db
from .controller_library import catalog_power_topology_hint
from .env_values import env_float

POWER_TOPOLOGY_AUTO = "auto"
POWER_TOPOLOGY_MAINS = "mains_genset"
POWER_TOPOLOGY_GENSET_ONLY = "genset_only"
POWER_TOPOLOGY_UNKNOWN = "unknown"

_FIXED_TOPOLOGIES = {POWER_TOPOLOGY_MAINS, POWER_TOPOLOGY_GENSET_ONLY}


def normalize_power_topology(value: object, *, allow_auto: bool = True) -> str:
    text = str(value or "").strip().lower()
    allowed = set(_FIXED_TOPOLOGIES)
    if allow_auto:
        allowed.add(POWER_TOPOLOGY_AUTO)
    if text not in allowed:
        raise ValueError(
            "Topologia elétrica inválida; use auto, mains_genset ou genset_only"
        )
    return text


def topology_from_configured_metrics(
    configured_metrics: list[str] | tuple[str, ...] | set[str] | None,
    binding_present: bool,
    *,
    mains_bus_ambiguous: bool = False,
) -> tuple[str, str] | None:
    """Infere pela configuração estável do binding, nunca pelo valor instantâneo.

    Em controladoras cujo mapa documenta canais como Mains/Bus, a mera
    existência de mains_* não comprova concessionária. Nesses casos exigimos
    evidência explícita de cadastro/topologia.
    """
    if not binding_present:
        return None
    metrics = {str(key).strip() for key in (configured_metrics or []) if str(key).strip()}
    if not metrics:
        return None
    has_mains_channel = any(
        key == "mcb_closed" or key.startswith("mains_")
        for key in metrics
    )
    if has_mains_channel:
        if mains_bus_ambiguous:
            return None
        return POWER_TOPOLOGY_MAINS, "binding"
    return POWER_TOPOLOGY_GENSET_ONLY, "binding"


def _catalog_topology(generator: dict) -> tuple[str, str] | None:
    raw = catalog_power_topology_hint(str(generator.get("controller_model") or ""))
    if raw is None:
        return None
    try:
        topology = normalize_power_topology(raw, allow_auto=False)
    except ValueError:
        return None
    return topology, "catalog"


# FAB-0097 R2: a topologia por grafo de assets abria uma conexão SQLite e lia TODOS os assets e
# links a cada gerador (O(N²) por passada do overlay). Agora o resultado de todos os geradores é
# calculado de uma vez num índice legacy_generator_id -> resultado. A cada
# RC_ASSET_TOPOLOGY_CHECK_SECONDS uma consulta agregada compara a assinatura das tabelas e
# reconstrói o índice se o cadastro mudou; acima de RC_ASSET_TOPOLOGY_MAX_AGE_SECONDS reconstrói
# de qualquer forma (cobre edição no mesmo segundo que preserva contagem e tamanhos).
def _env_seconds(name: str, default: float, minimum: float) -> float:
    # FAB-0109 M16: inf/nan eram aceitos (cache que nunca reconstrói).
    return env_float(name, default, minimum, 86400.0)


ASSET_TOPOLOGY_CHECK_SECONDS = _env_seconds("RC_ASSET_TOPOLOGY_CHECK_SECONDS", 1.0, 0.0)
ASSET_TOPOLOGY_MAX_AGE_SECONDS = _env_seconds("RC_ASSET_TOPOLOGY_MAX_AGE_SECONDS", 30.0, 1.0)
_ASSET_SIGNATURE_SQL = """
SELECT
  (SELECT COUNT(*) FROM assets),
  (SELECT COALESCE(MAX(updated_at), 0) FROM assets),
  (SELECT TOTAL(updated_at) FROM assets),
  (SELECT TOTAL(LENGTH(metadata_json) + LENGTH(kind) + LENGTH(COALESCE(legacy_generator_id, ''))) FROM assets),
  (SELECT COUNT(*) FROM asset_links),
  (SELECT COALESCE(MAX(created_at), 0) FROM asset_links),
  (SELECT TOTAL(LENGTH(from_asset_id) + LENGTH(to_asset_id)) FROM asset_links)
"""
_asset_index_lock = threading.Lock()
_asset_index: dict = {"index": None, "signature": None, "checked_at": None, "built_at": None}
asset_topology_stats = {"builds": 0, "signatureChecks": 0, "errors": 0}


def invalidate_power_topology_cache() -> None:
    """Força revalidação na próxima consulta (ex.: depois de alterar assets neste processo)."""
    with _asset_index_lock:
        _asset_index.update(index=None, signature=None, checked_at=None, built_at=None)


def _topology_for_asset(asset_id: str, metadata_raw, kinds: dict, adjacency: dict):
    try:
        metadata = json.loads(str(metadata_raw or "{}"))
    except (TypeError, ValueError, json.JSONDecodeError):
        metadata = {}
    if not isinstance(metadata, dict):
        # Mesmo resultado do código anterior (AttributeError capturado -> sem evidência).
        return None

    explicit = metadata.get("powerTopology", metadata.get("power_topology"))
    if explicit is not None:
        try:
            return normalize_power_topology(explicit, allow_auto=False), "asset_metadata"
        except ValueError:
            pass

    if isinstance(metadata.get("hasMainsSource"), bool):
        return (
            POWER_TOPOLOGY_MAINS if metadata["hasMainsSource"] else POWER_TOPOLOGY_GENSET_ONLY,
            "asset_metadata",
        )

    seen = {asset_id}
    frontier = {asset_id}
    # Até quatro saltos cobre GEN -> BUS -> ATS -> REDE sem transformar qualquer
    # asset remoto do site em evidência indevida.
    for _ in range(4):
        next_frontier: set[str] = set()
        for node in frontier:
            for neighbor in adjacency.get(node, ()):
                if neighbor in seen:
                    continue
                seen.add(neighbor)
                if kinds.get(neighbor) in {"mains", "ats"}:
                    return POWER_TOPOLOGY_MAINS, "asset_graph"
                next_frontier.add(neighbor)
        if not next_frontier:
            break
        frontier = next_frontier
    return None


def _build_asset_index(conn) -> dict[str, tuple[str, str] | None]:
    assets = conn.execute(
        "SELECT id, kind, legacy_generator_id, metadata_json FROM assets"
    ).fetchall()
    links = conn.execute("SELECT from_asset_id, to_asset_id FROM asset_links").fetchall()
    kinds = {str(row["id"]): str(row["kind"] or "").strip().lower() for row in assets}
    adjacency: dict[str, set[str]] = {}
    for link in links:
        left = str(link["from_asset_id"])
        right = str(link["to_asset_id"])
        adjacency.setdefault(left, set()).add(right)
        adjacency.setdefault(right, set()).add(left)
    index: dict[str, tuple[str, str] | None] = {}
    for row in assets:
        generator_id = str(row["legacy_generator_id"] or "").strip()
        if generator_id:
            index[generator_id] = _topology_for_asset(
                str(row["id"]), row["metadata_json"], kinds, adjacency
            )
    return index


def _asset_topology_index() -> dict[str, tuple[str, str] | None] | None:
    """Índice válido do cadastro de assets, ou None se as tabelas não existem/falharam."""
    now = time.monotonic()
    with _asset_index_lock:
        checked_at = _asset_index["checked_at"]
        if (
            checked_at is not None
            and now - checked_at < ASSET_TOPOLOGY_CHECK_SECONDS
        ):
            return _asset_index["index"]
        try:
            with db.connect() as conn:
                tables = {
                    str(row[0])
                    for row in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    ).fetchall()
                }
                if not {"assets", "asset_links"}.issubset(tables):
                    _asset_index.update(index=None, signature=None, checked_at=now, built_at=None)
                    return None
                signature = tuple(conn.execute(_ASSET_SIGNATURE_SQL).fetchone())
                asset_topology_stats["signatureChecks"] += 1
                built_at = _asset_index["built_at"]
                if (
                    _asset_index["index"] is not None
                    and signature == _asset_index["signature"]
                    and built_at is not None
                    and now - built_at < ASSET_TOPOLOGY_MAX_AGE_SECONDS
                ):
                    _asset_index["checked_at"] = now
                    return _asset_index["index"]
                index = _build_asset_index(conn)
        except Exception:
            # A topologia de domínio é uma evidência auxiliar. Falha de leitura não pode
            # derrubar o dashboard nem forçar uma classificação; tenta de novo na próxima.
            asset_topology_stats["errors"] += 1
            _asset_index.update(index=None, signature=None, checked_at=None, built_at=None)
            return None
        asset_topology_stats["builds"] += 1
        _asset_index.update(index=index, signature=signature, checked_at=now, built_at=now)
        return index


def _asset_graph_topology(generator: dict) -> tuple[str, str] | None:
    generator_id = str(generator.get("id") or "").strip()
    if not generator_id:
        return None
    index = _asset_topology_index()
    if not index:
        return None
    return index.get(generator_id)


def resolve_power_topology(
    generator: dict,
    configured_metrics: list[str] | tuple[str, ...] | set[str] | None,
    binding_present: bool,
) -> tuple[str, str]:
    """Retorna (topologia_resolvida, origem_da_decisão)."""
    configured = str(generator.get("power_topology") or POWER_TOPOLOGY_AUTO).strip().lower()
    if configured in _FIXED_TOPOLOGIES:
        return configured, "configured"

    graph = _asset_graph_topology(generator)
    if graph:
        return graph

    catalog = _catalog_topology(generator)
    if catalog:
        return catalog

    controller_type = str(generator.get("controller_type") or "").strip().upper()
    binding = topology_from_configured_metrics(
        configured_metrics,
        binding_present,
        mains_bus_ambiguous=controller_type == "COMAP",
    )
    if binding:
        return binding

    return POWER_TOPOLOGY_UNKNOWN, "unknown"
