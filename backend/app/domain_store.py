"""Domínio v3 da plataforma RC Geradores.

O produto legado modela `generator -> controller -> connection` em uma única
linha. Este módulo introduz entidades separadas sem quebrar os endpoints atuais:

Site -> Asset -> Controller Instance -> Connection

Assets permitem representar gerador, rede, ATS, barramento, BESS, motor,
switchgear, torre e outros equipamentos. A migração dos geradores existentes é
idempotente e mantém o cadastro legado como fonte compatível durante a transição.
"""

from __future__ import annotations

import json
import os
import sqlite3
import time
import uuid
from typing import Any

from . import db
from .controller_library import catalog_for_model, pack_for_model

ASSET_KINDS = {
    "genset",
    "mains",
    "ats",
    "bus",
    "bess",
    "engine",
    "switchgear",
    "light_tower",
    "pump",
    "microgrid",
    "field_gateway",
    "other",
}

TRANSPORTS = {"reverse_tcp", "modbus_tcp_direct", "rtu_over_tcp", "modbus_rtu_serial"}


def _now() -> int:
    return int(time.time())


def _json(value: Any) -> str:
    return json.dumps(value if value is not None else {}, ensure_ascii=False, separators=(",", ":"))


def _from_json(value: str | None) -> dict:
    try:
        parsed = json.loads(value or "{}")
        return parsed if isinstance(parsed, dict) else {}
    except Exception:
        return {}


def _row(row):
    if row is None:
        return None
    item = dict(row)
    for key in ("enabled",):
        if key in item:
            item[key] = bool(item[key])
    if "metadata_json" in item:
        item["metadata"] = _from_json(item.pop("metadata_json", None))
    if "config_json" in item:
        item["config"] = _from_json(item.pop("config_json", None))
    return item


def init_domain_db() -> None:
    with db.connect() as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS assets(
                id TEXT PRIMARY KEY,
                tag TEXT NOT NULL UNIQUE COLLATE NOCASE,
                name TEXT NOT NULL,
                kind TEXT NOT NULL,
                site TEXT NOT NULL DEFAULT '',
                site_id TEXT,
                customer TEXT NOT NULL DEFAULT '',
                legacy_generator_id TEXT UNIQUE,
                enabled INTEGER NOT NULL DEFAULT 1,
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_assets_site ON assets(site);
            CREATE INDEX IF NOT EXISTS idx_assets_kind ON assets(kind);

            CREATE TABLE IF NOT EXISTS controller_instances(
                id TEXT PRIMARY KEY,
                asset_id TEXT,
                manufacturer TEXT NOT NULL,
                family TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL,
                firmware TEXT NOT NULL DEFAULT '',
                pack_id TEXT,
                pack_lifecycle TEXT,
                state TEXT NOT NULL DEFAULT 'inventory_only',
                enabled INTEGER NOT NULL DEFAULT 1,
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                FOREIGN KEY(asset_id) REFERENCES assets(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_controller_asset ON controller_instances(asset_id);
            CREATE INDEX IF NOT EXISTS idx_controller_model ON controller_instances(model);

            CREATE TABLE IF NOT EXISTS controller_connections(
                id TEXT PRIMARY KEY,
                controller_id TEXT NOT NULL,
                name TEXT NOT NULL DEFAULT 'Principal',
                transport TEXT NOT NULL,
                host TEXT NOT NULL DEFAULT '',
                listen_port INTEGER NOT NULL DEFAULT 0,
                modbus_unit INTEGER NOT NULL DEFAULT 1,
                rapid_device_num INTEGER,
                enabled INTEGER NOT NULL DEFAULT 1,
                config_json TEXT NOT NULL DEFAULT '{}',
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL,
                FOREIGN KEY(controller_id) REFERENCES controller_instances(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_connection_controller ON controller_connections(controller_id);
            CREATE INDEX IF NOT EXISTS idx_connection_reverse ON controller_connections(transport,listen_port,modbus_unit);

            CREATE TABLE IF NOT EXISTS asset_links(
                id TEXT PRIMARY KEY,
                from_asset_id TEXT NOT NULL,
                to_asset_id TEXT NOT NULL,
                relation TEXT NOT NULL,
                metadata_json TEXT NOT NULL DEFAULT '{}',
                created_at INTEGER NOT NULL,
                UNIQUE(from_asset_id,to_asset_id,relation),
                FOREIGN KEY(from_asset_id) REFERENCES assets(id) ON DELETE CASCADE,
                FOREIGN KEY(to_asset_id) REFERENCES assets(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_asset_links_from ON asset_links(from_asset_id);
            CREATE INDEX IF NOT EXISTS idx_asset_links_to ON asset_links(to_asset_id);
            """
        )


def _manufacturer(generator: dict, catalog: dict | None) -> str:
    if catalog and catalog.get("manufacturer"):
        return str(catalog["manufacturer"])
    kind = str(generator.get("controller_type") or "").upper()
    if kind == "COMAP":
        return "ComAp"
    if kind == "DSE":
        return "DSE"
    return kind or "Generic"


# Linhas que o último sync não conseguiu espelhar (diagnóstico; RCG-06 B02/A08).
LAST_SYNC_SKIPPED: list[dict] = []


def _conflicting_asset_for_tag(conn, tag: str, generator_id: str | None) -> dict | None:
    """Asset que já usa a tag e não é o espelho deste gerador (comparação sem caixa)."""
    row = conn.execute(
        "SELECT id, tag, legacy_generator_id FROM assets "
        "WHERE tag=? COLLATE NOCASE AND (legacy_generator_id IS NULL OR legacy_generator_id<>?)",
        (str(tag or "").strip(), str(generator_id or "")),
    ).fetchone()
    return dict(row) if row else None


def ensure_generator_tag_available(tag: str, generator_id: str | None = None) -> None:
    """Recusa criar/renomear gerador com a tag de um asset alheio (RCG-06 B02).

    ``assets.tag`` é UNIQUE: sem esta checagem o espelho do gerador estoura no sync.
    """
    init_domain_db()
    with db.connect() as conn:
        conflict = _conflicting_asset_for_tag(conn, tag, generator_id)
    if conflict:
        raise ValueError(
            f"Tag {str(tag).strip().upper()} já é usada pelo asset {conflict['id']}; "
            "escolha outra tag para o gerador ou renomeie o asset"
        )


def sync_legacy_generators(require_generator_id: str | None = None) -> int:
    """Espelha geradores existentes no domínio v3 de forma idempotente.

    Cada gerador é espelhado num SAVEPOINT próprio: uma linha que não pode ser
    espelhada (tag em uso por asset avulso, conexão inválida, catálogo ilegível)
    é registrada em ``LAST_SYNC_SKIPPED``, logada e pulada, sem abortar as demais
    nem o boot da API (RCG-06 B02/A08).

    ``require_generator_id``: fluxos transacionais (reconfiguração) que dependem do
    espelho de UM gerador recebem ``ValueError`` se justamente ele foi pulado, para
    manter o rollback; as demais linhas continuam tolerantes.
    """
    init_domain_db()
    try:
        count, skipped = _sync_round()
    except sqlite3.OperationalError as exc:
        # RCG-06 FAB-0078: BEGIN IMMEDIATE esperou o busy_timeout e o banco seguiu ocupado
        # (ex.: bridge escrevendo no startup). Uma nova rodada inteira, depois de uma pausa.
        if "locked" not in str(exc).lower() and "busy" not in str(exc).lower():
            raise
        print(f"[domain-sync] banco ocupado ({exc}); repetindo a sincronização", flush=True)
        time.sleep(0.5)
        count, skipped = _sync_round()  # inventário relido dentro da nova transação
    LAST_SYNC_SKIPPED[:] = skipped
    if require_generator_id is not None:
        for item in skipped:
            if item["generatorId"] == require_generator_id:
                raise ValueError(f"Espelho do gerador no domínio v3 falhou: {item['reason']}")
    return count


def _sync_round() -> tuple[int, list[dict]]:
    """Uma rodada de espelhamento numa única transação BEGIN IMMEDIATE.

    RCG-06 FAB-0078: com a transação DEFERRED (o 1º SAVEPOINT), a sincronização lia e só
    depois escrevia; em WAL, se outro processo confirmava uma escrita nesse meio tempo, a
    promoção para escrita falhava na hora com "database is locked" (SQLITE_BUSY_SNAPSHOT, sem
    busy_timeout). BEGIN IMMEDIATE pega o lock de escrita antes da 1ª leitura: o outro
    escritor espera (ou esta rodada espera o busy_timeout no BEGIN).

    Q01 R5: o inventário de geradores e o ``now`` são lidos DENTRO da transação, depois do
    BEGIN IMMEDIATE, a cada tentativa: um inventário velho nunca sobrescreve espelho mais novo.
    """
    count = 0
    skipped: list[dict] = []
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        generators = db.list_generators(conn)
        now = _now()
        for generator in generators:
            conn.execute("SAVEPOINT sync_generator")
            try:
                mirrored = _sync_one_generator(conn, generator, now)
            except Exception as exc:
                conn.execute("ROLLBACK TO SAVEPOINT sync_generator")
                conn.execute("RELEASE SAVEPOINT sync_generator")
                reason = f"{type(exc).__name__}: {exc}"
                skipped.append({"generatorId": generator.get("id"), "tag": generator.get("tag"), "reason": reason})
                print(
                    f"[domain-sync] gerador {generator.get('id')} ({generator.get('tag')}) "
                    f"não espelhado no domínio v3: {reason}",
                    flush=True,
                )
                continue
            conn.execute("RELEASE SAVEPOINT sync_generator")
            if mirrored:
                count += 1
    return count, skipped


def _sync_one_generator(conn, generator: dict, now: int) -> bool:
    conflict = _conflicting_asset_for_tag(conn, generator["tag"], generator["id"])
    if conflict:
        raise ValueError(
            f"tag {str(generator['tag']).upper()} já usada pelo asset {conflict['id']}"
        )
    catalog = catalog_for_model(generator.get("controller_model") or "")
    pack = pack_for_model(generator.get("controller_model") or "")
    asset_id = f"asset-{generator['id']}"
    controller_id = f"ctrl-{generator['id']}"
    connection_id = f"conn-{generator['id']}"
    manufacturer = _manufacturer(generator, catalog)
    family = str((catalog or {}).get("family") or (pack or {}).get("family") or "")
    model = str(generator.get("controller_model") or "").strip()
    pack_id = (pack or {}).get("packId")
    pack_lifecycle = (pack or {}).get("lifecycle")
    state = str((pack or {}).get("status") or (catalog or {}).get("catalogStatus") or "inventory_only")

    conn.execute(
        """
        INSERT INTO assets(id,tag,name,kind,site,site_id,customer,legacy_generator_id,enabled,metadata_json,created_at,updated_at)
        VALUES (?,?,?,?,?,NULL,?,?,?,'{}',?,?)
        ON CONFLICT(legacy_generator_id) DO UPDATE SET
            tag=excluded.tag,
            name=excluded.name,
            kind='genset',
            site=excluded.site,
            customer=excluded.customer,
            enabled=excluded.enabled,
            updated_at=excluded.updated_at
        """,
        (
            asset_id,
            generator["tag"],
            generator.get("name") or generator["tag"],
            "genset",
            generator.get("site") or "",
            generator.get("customer") or "",
            generator["id"],
            1 if generator.get("enabled", True) else 0,
            now,
            now,
        ),
    )
    asset = conn.execute("SELECT id FROM assets WHERE legacy_generator_id=?", (generator["id"],)).fetchone()
    if not asset:
        return False
    asset_id = asset["id"]

    conn.execute(
        """
        INSERT INTO controller_instances(id,asset_id,manufacturer,family,model,firmware,pack_id,pack_lifecycle,state,enabled,metadata_json,created_at,updated_at)
        VALUES (?,?,?,?,?,'',?,?,?,?, '{}',?,?)
        ON CONFLICT(id) DO UPDATE SET
            asset_id=excluded.asset_id,
            manufacturer=excluded.manufacturer,
            family=excluded.family,
            model=excluded.model,
            pack_id=excluded.pack_id,
            pack_lifecycle=excluded.pack_lifecycle,
            state=excluded.state,
            enabled=excluded.enabled,
            updated_at=excluded.updated_at
        """,
        (
            controller_id,
            asset_id,
            manufacturer,
            family,
            model,
            pack_id,
            pack_lifecycle,
            state,
            1 if generator.get("enabled", True) else 0,
            now,
            now,
        ),
    )
    connection_record = _validate_connection_identity(
        conn,
        {
            "transport": generator.get("transport") or "reverse_tcp",
            "host": generator.get("host") or "",
            "listen_port": int(generator.get("listen_port") or 0),
            "modbus_unit": int(generator.get("modbus_unit") or 1),
            "rapid_device_num": generator.get("rapid_device_num"),
        },
        exclude_id=connection_id,
    )
    conn.execute(
        """
        INSERT INTO controller_connections(id,controller_id,name,transport,host,listen_port,modbus_unit,rapid_device_num,enabled,config_json,created_at,updated_at)
        VALUES (?,?,'Principal',?,?,?,?,?,?,'{}',?,?)
        ON CONFLICT(id) DO UPDATE SET
            controller_id=excluded.controller_id,
            transport=excluded.transport,
            host=excluded.host,
            listen_port=excluded.listen_port,
            modbus_unit=excluded.modbus_unit,
            rapid_device_num=excluded.rapid_device_num,
            enabled=excluded.enabled,
            updated_at=excluded.updated_at
        """,
        (
            connection_id,
            controller_id,
            connection_record["transport"],
            connection_record["host"],
            connection_record["listen_port"],
            connection_record["modbus_unit"],
            connection_record["rapid_device_num"],
            1 if generator.get("enabled", True) else 0,
            now,
            now,
        ),
    )
    return True


def remove_legacy_generator(generator_id: str) -> None:
    init_domain_db()
    with db.connect() as conn:
        row = conn.execute("SELECT id FROM assets WHERE legacy_generator_id=?", (generator_id,)).fetchone()
        if row:
            conn.execute("DELETE FROM assets WHERE id=?", (row["id"],))


def _validate_kind(kind: str) -> str:
    kind = str(kind or "").strip().lower()
    if kind not in ASSET_KINDS:
        raise ValueError(f"Tipo de asset inválido. Permitidos: {', '.join(sorted(ASSET_KINDS))}")
    return kind


def _validate_transport(transport: str) -> str:
    transport = str(transport or "").strip()
    if transport not in TRANSPORTS:
        raise ValueError(f"Transporte inválido. Permitidos: {', '.join(sorted(TRANSPORTS))}")
    return transport


def _validate_connection_identity(
    conn,
    record: dict,
    *,
    exclude_id: str | None = None,
) -> dict:
    transport = _validate_transport(record.get("transport") or "reverse_tcp")
    host = str(record.get("host") or "").strip()
    port = int(record.get("listen_port") or 0)
    unit = int(record.get("modbus_unit") or 1)
    rapid_device = record.get("rapid_device_num")
    rapid_device = int(rapid_device) if rapid_device is not None else None

    if not 1 <= unit <= 247:
        raise ValueError("Modbus Unit ID deve ficar entre 1 e 247")
    if transport in {"reverse_tcp", "modbus_tcp_direct", "rtu_over_tcp"} and not 1 <= port <= 65535:
        raise ValueError("Transporte TCP exige porta válida")
    if transport in {"modbus_tcp_direct", "rtu_over_tcp", "modbus_rtu_serial"} and not host:
        raise ValueError("Transporte direto/serial exige host ou dispositivo")
    if transport == "reverse_tcp":
        offset = int(os.environ.get("RC_RAPID_LOCAL_OFFSET", "10000"))
        local_port = port + offset
        if offset <= 0 or not 1 <= local_port <= 65535:
            raise ValueError(
                "Porta reverse TCP incompatível com RC_RAPID_LOCAL_OFFSET: "
                f"remote={port} offset={offset} local={local_port}"
            )

    suffix = " AND id<>?" if exclude_id else ""
    if transport == "reverse_tcp":
        params = [port, unit]
        if exclude_id:
            params.append(exclude_id)
        conflict = conn.execute(
            "SELECT id FROM controller_connections "
            "WHERE transport='reverse_tcp' AND listen_port=? AND modbus_unit=?" + suffix,
            params,
        ).fetchone()
        if conflict:
            raise ValueError(
                f"Identidade reverse TCP já usada por outra conexão: porta {port} / Unit {unit}"
            )

    if rapid_device is not None:
        if rapid_device <= 0:
            raise ValueError("Rapid Device deve ser positivo")
        params = [rapid_device]
        if exclude_id:
            params.append(exclude_id)
        conflict = conn.execute(
            "SELECT id FROM controller_connections WHERE rapid_device_num=?" + suffix,
            params,
        ).fetchone()
        if conflict:
            raise ValueError(f"Rapid Device {rapid_device} já usado por outra conexão")

    return {
        **record,
        "transport": transport,
        "host": host,
        "listen_port": port,
        "modbus_unit": unit,
        "rapid_device_num": rapid_device,
    }


def list_assets() -> list[dict]:
    init_domain_db()
    with db.connect() as conn:
        rows = conn.execute("SELECT * FROM assets ORDER BY site COLLATE NOCASE, tag COLLATE NOCASE").fetchall()
    return [_row(row) for row in rows]


def get_asset(asset_id: str) -> dict | None:
    init_domain_db()
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM assets WHERE id=? OR lower(tag)=lower(?)", (asset_id, asset_id)).fetchone()
    return _row(row)


def _ensure_asset_tag_free_of_generators(conn, tag: str, legacy_generator_id: str | None) -> None:
    """Lado asset da invariante: tag não pode ser de outro gerador (RCG-06 B02)."""
    row = conn.execute(
        "SELECT id FROM generators WHERE tag=? COLLATE NOCASE AND id<>?",
        (tag, str(legacy_generator_id or "")),
    ).fetchone()
    if row:
        raise ValueError(f"Tag {tag} já é usada pelo gerador {row['id']}; escolha outra tag para o asset")


def create_asset(data: dict, actor: str = "system") -> dict:
    init_domain_db()
    now = _now()
    asset_id = str(data.get("id") or f"asset-{uuid.uuid4().hex[:12]}")
    tag = str(data.get("tag") or "").strip().upper()
    if not tag:
        raise ValueError("Tag do asset é obrigatória")
    kind = _validate_kind(data.get("kind") or "other")
    record = (
        asset_id,
        tag,
        str(data.get("name") or tag).strip(),
        kind,
        str(data.get("site") or "").strip(),
        data.get("site_id"),
        str(data.get("customer") or "").strip(),
        1 if data.get("enabled", True) else 0,
        _json(data.get("metadata")),
        now,
        now,
    )
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")  # RCG-06 B02: checagem e gravação na mesma transação
        _ensure_asset_tag_free_of_generators(conn, tag, legacy_generator_id=None)
        conn.execute(
            """INSERT INTO assets(id,tag,name,kind,site,site_id,customer,enabled,metadata_json,created_at,updated_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            record,
        )
    db.add_audit(actor, "create", "asset", asset_id, f"tag={tag};kind={kind}")
    return get_asset(asset_id)


def update_asset(asset_id: str, patch: dict, actor: str = "system") -> dict | None:
    current = get_asset(asset_id)
    if not current:
        return None
    allowed = {"tag", "name", "kind", "site", "site_id", "customer", "enabled", "metadata"}
    fields: list[str] = []
    values: list[Any] = []
    detail: list[str] = []
    for key, value in patch.items():
        if key not in allowed or value is None:
            continue
        column = key
        if key == "kind":
            value = _validate_kind(value)
        elif key == "tag":
            value = str(value).strip().upper()
        elif key == "enabled":
            value = 1 if bool(value) else 0
        elif key == "metadata":
            column = "metadata_json"
            value = _json(value)
        fields.append(f"{column}=?")
        values.append(value)
        detail.append(key)
    if not fields:
        return current
    fields.append("updated_at=?")
    values.append(_now())
    values.append(current["id"])
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")  # RCG-06 B02: checagem e gravação na mesma transação
        if "tag" in patch and patch.get("tag") is not None:
            _ensure_asset_tag_free_of_generators(
                conn,
                str(patch["tag"]).strip().upper(),
                legacy_generator_id=current.get("legacy_generator_id"),
            )
        conn.execute(f"UPDATE assets SET {', '.join(fields)} WHERE id=?", values)
    db.add_audit(actor, "update", "asset", current["id"], ",".join(detail))
    return get_asset(current["id"])


def delete_asset(asset_id: str, actor: str = "system") -> bool:
    current = get_asset(asset_id)
    if not current:
        return False
    if current.get("legacy_generator_id"):
        raise ValueError("Asset legado de gerador deve ser removido pelo fluxo de geradores para manter compatibilidade")
    with db.connect() as conn:
        conn.execute("DELETE FROM assets WHERE id=?", (current["id"],))
    db.add_audit(actor, "delete", "asset", current["id"], current["tag"])
    return True


def list_controllers(asset_id: str | None = None) -> list[dict]:
    init_domain_db()
    with db.connect() as conn:
        if asset_id:
            rows = conn.execute(
                "SELECT c.*,a.tag asset_tag,a.site asset_site FROM controller_instances c LEFT JOIN assets a ON a.id=c.asset_id WHERE c.asset_id=? ORDER BY c.model",
                (asset_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT c.*,a.tag asset_tag,a.site asset_site FROM controller_instances c LEFT JOIN assets a ON a.id=c.asset_id ORDER BY a.site,a.tag,c.model"
            ).fetchall()
    return [_row(row) for row in rows]


def get_controller(controller_id: str) -> dict | None:
    init_domain_db()
    with db.connect() as conn:
        row = conn.execute(
            "SELECT c.*,a.tag asset_tag,a.site asset_site FROM controller_instances c LEFT JOIN assets a ON a.id=c.asset_id WHERE c.id=?",
            (controller_id,),
        ).fetchone()
    return _row(row)


def create_controller(data: dict, actor: str = "system") -> dict:
    init_domain_db()
    asset_id = data.get("asset_id")
    if asset_id and not get_asset(str(asset_id)):
        raise ValueError("Asset não encontrado")
    model = str(data.get("model") or "").strip()
    if not model:
        raise ValueError("Modelo da controladora é obrigatório")
    catalog = catalog_for_model(model)
    pack = pack_for_model(model)
    manufacturer = str(data.get("manufacturer") or (catalog or {}).get("manufacturer") or (pack or {}).get("manufacturer") or "Generic")
    family = str(data.get("family") or (catalog or {}).get("family") or (pack or {}).get("family") or "")
    controller_id = str(data.get("id") or f"ctrl-{uuid.uuid4().hex[:12]}")
    now = _now()
    with db.connect() as conn:
        conn.execute(
            """
            INSERT INTO controller_instances(id,asset_id,manufacturer,family,model,firmware,pack_id,pack_lifecycle,state,enabled,metadata_json,created_at,updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                controller_id,
                asset_id,
                manufacturer,
                family,
                model,
                str(data.get("firmware") or ""),
                (pack or {}).get("packId"),
                (pack or {}).get("lifecycle"),
                str((pack or {}).get("status") or (catalog or {}).get("catalogStatus") or "inventory_only"),
                1 if data.get("enabled", True) else 0,
                _json(data.get("metadata")),
                now,
                now,
            ),
        )
    db.add_audit(actor, "create", "controller", controller_id, f"{manufacturer} {model}")
    return get_controller(controller_id)


def update_controller(controller_id: str, patch: dict, actor: str = "system") -> dict | None:
    current = get_controller(controller_id)
    if not current:
        return None
    allowed = {"asset_id", "firmware", "enabled", "metadata"}
    fields: list[str] = []
    values: list[Any] = []
    detail: list[str] = []
    for key, value in patch.items():
        if key not in allowed or value is None:
            continue
        column = key
        if key == "asset_id" and value and not get_asset(str(value)):
            raise ValueError("Asset não encontrado")
        if key == "enabled":
            value = 1 if bool(value) else 0
        if key == "metadata":
            column = "metadata_json"
            value = _json(value)
        fields.append(f"{column}=?")
        values.append(value)
        detail.append(key)
    if not fields:
        return current
    fields.append("updated_at=?")
    values.append(_now())
    values.append(controller_id)
    with db.connect() as conn:
        conn.execute(f"UPDATE controller_instances SET {', '.join(fields)} WHERE id=?", values)
    db.add_audit(actor, "update", "controller", controller_id, ",".join(detail))
    return get_controller(controller_id)


def list_connections(controller_id: str | None = None) -> list[dict]:
    init_domain_db()
    with db.connect() as conn:
        if controller_id:
            rows = conn.execute("SELECT * FROM controller_connections WHERE controller_id=? ORDER BY name", (controller_id,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM controller_connections ORDER BY controller_id,name").fetchall()
    return [_row(row) for row in rows]


def get_connection(connection_id: str) -> dict | None:
    init_domain_db()
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM controller_connections WHERE id=?", (connection_id,)).fetchone()
    return _row(row)


def create_connection(data: dict, actor: str = "system") -> dict:
    init_domain_db()
    controller_id = str(data.get("controller_id") or "")
    if not get_controller(controller_id):
        raise ValueError("Controladora não encontrada")
    connection_id = str(data.get("id") or f"conn-{uuid.uuid4().hex[:12]}")
    now = _now()
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        record = _validate_connection_identity(conn, data)
        conn.execute(
            """
            INSERT INTO controller_connections(id,controller_id,name,transport,host,listen_port,modbus_unit,rapid_device_num,enabled,config_json,created_at,updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?)
            """,
            (
                connection_id,
                controller_id,
                str(data.get("name") or "Principal"),
                record["transport"],
                record["host"],
                record["listen_port"],
                record["modbus_unit"],
                record["rapid_device_num"],
                1 if data.get("enabled", True) else 0,
                _json(data.get("config")),
                now,
                now,
            ),
        )
    db.add_audit(actor, "create", "controller_connection", connection_id, f"{record['transport']};unit={record['modbus_unit']};port={record['listen_port']}")
    return get_connection(connection_id)

def update_connection(connection_id: str, patch: dict, actor: str = "system") -> dict | None:
    current = get_connection(connection_id)
    if not current:
        return None
    allowed = {"name", "transport", "host", "listen_port", "modbus_unit", "rapid_device_num", "enabled", "config"}
    requested = {k: v for k, v in patch.items() if k in allowed and v is not None}
    if not requested:
        return current

    merged = {**current, **requested}
    with db.connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        normalized = _validate_connection_identity(conn, merged, exclude_id=connection_id)

        fields: list[str] = []
        values: list[Any] = []
        detail: list[str] = []
        for key, value in requested.items():
            column = key
            if key in {"transport", "host", "listen_port", "modbus_unit", "rapid_device_num"}:
                value = normalized[key]
            elif key == "enabled":
                value = 1 if bool(value) else 0
            elif key == "config":
                column = "config_json"
                value = _json(value)
            fields.append(f"{column}=?")
            values.append(value)
            detail.append(key)

        fields.append("updated_at=?")
        values.append(_now())
        values.append(connection_id)
        conn.execute(f"UPDATE controller_connections SET {', '.join(fields)} WHERE id=?", values)

    db.add_audit(actor, "update", "controller_connection", connection_id, ",".join(detail))
    return get_connection(connection_id)

def create_asset_link(from_asset_id: str, to_asset_id: str, relation: str, metadata: dict | None, actor: str = "system") -> dict:
    if not get_asset(from_asset_id) or not get_asset(to_asset_id):
        raise ValueError("Assets da relação não encontrados")
    relation = str(relation or "").strip().lower()
    if not relation:
        raise ValueError("Relação é obrigatória")
    link_id = f"link-{uuid.uuid4().hex[:12]}"
    with db.connect() as conn:
        conn.execute(
            "INSERT INTO asset_links(id,from_asset_id,to_asset_id,relation,metadata_json,created_at) VALUES (?,?,?,?,?,?)",
            (link_id, from_asset_id, to_asset_id, relation, _json(metadata), _now()),
        )
        row = conn.execute("SELECT * FROM asset_links WHERE id=?", (link_id,)).fetchone()
    db.add_audit(actor, "create", "asset_link", link_id, f"{from_asset_id}->{to_asset_id}:{relation}")
    return _row(row)


def list_asset_links(asset_id: str | None = None) -> list[dict]:
    init_domain_db()
    with db.connect() as conn:
        if asset_id:
            rows = conn.execute(
                "SELECT * FROM asset_links WHERE from_asset_id=? OR to_asset_id=? ORDER BY created_at",
                (asset_id, asset_id),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM asset_links ORDER BY created_at").fetchall()
    return [_row(row) for row in rows]


def topology_snapshot() -> dict:
    sync_legacy_generators()
    assets = list_assets()
    controllers = list_controllers()
    connections = list_connections()
    links = list_asset_links()
    by_asset: dict[str, list[dict]] = {}
    by_controller: dict[str, list[dict]] = {}
    for controller in controllers:
        by_asset.setdefault(str(controller.get("asset_id") or ""), []).append(controller)
    for connection in connections:
        by_controller.setdefault(str(connection.get("controller_id") or ""), []).append(connection)
    for controller in controllers:
        controller["connections"] = by_controller.get(controller["id"], [])
    for asset in assets:
        asset["controllers"] = by_asset.get(asset["id"], [])
    return {"assets": assets, "links": links, "counts": {"assets": len(assets), "controllers": len(controllers), "connections": len(connections), "links": len(links)}}
