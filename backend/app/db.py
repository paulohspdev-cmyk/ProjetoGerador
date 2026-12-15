import json
import math
import os
import re
import sqlite3
import time
import uuid
from contextlib import contextmanager

from .config import DATA_DIR, DB_FILE
from .local_time import format_local


class LastAdminError(ValueError):
    """Operação recusada porque removeria o último administrador ativo."""


@contextmanager
def connect():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_FILE, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def init_db():
    with connect() as conn:
        conn.executescript(
            """
            PRAGMA journal_mode=WAL;

            CREATE TABLE IF NOT EXISTS generators (
                id TEXT PRIMARY KEY,
                tag TEXT NOT NULL UNIQUE,
                name TEXT NOT NULL,
                customer TEXT NOT NULL DEFAULT '',
                site TEXT NOT NULL,
                controller_type TEXT NOT NULL,
                controller_model TEXT NOT NULL,
                transport TEXT NOT NULL DEFAULT 'reverse_tcp',
                host TEXT NOT NULL DEFAULT '',
                listen_port INTEGER NOT NULL DEFAULT 0,
                modbus_unit INTEGER NOT NULL DEFAULT 1,
                rapid_device_num INTEGER,
                nominal_power_kw REAL,
                fuel_capacity_l REAL,
                power_topology TEXT NOT NULL DEFAULT 'auto',
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_generators_reverse_identity_unique
                ON generators(listen_port, modbus_unit)
                WHERE transport='reverse_tcp' AND listen_port > 0;
            CREATE UNIQUE INDEX IF NOT EXISTS idx_generators_rapid_device_unique
                ON generators(rapid_device_num)
                WHERE rapid_device_num IS NOT NULL;

            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                email TEXT NOT NULL UNIQUE COLLATE NOCASE,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL CHECK(role IN ('administrador','operador','cadastro','visualizacao','cliente')),
                active INTEGER NOT NULL DEFAULT 1,
                last_access INTEGER,
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            );

            CREATE TABLE IF NOT EXISTS customer_rentals (
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                generator_id TEXT NOT NULL REFERENCES generators(id) ON DELETE CASCADE,
                end_date TEXT NOT NULL,
                PRIMARY KEY(user_id, generator_id)
            );

            CREATE TABLE IF NOT EXISTS sessions (
                token_hash TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                expires_at INTEGER NOT NULL,
                created_at INTEGER NOT NULL,
                last_seen INTEGER NOT NULL,
                remote_ip TEXT NOT NULL DEFAULT '',
                user_agent TEXT NOT NULL DEFAULT '',
                FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
            );
            CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);
            CREATE INDEX IF NOT EXISTS idx_sessions_expiry ON sessions(expires_at);

            CREATE TABLE IF NOT EXISTS events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                generator_id TEXT,
                level TEXT NOT NULL,
                message TEXT NOT NULL,
                created_at INTEGER NOT NULL,
                FOREIGN KEY(generator_id) REFERENCES generators(id) ON DELETE SET NULL
            );
            CREATE INDEX IF NOT EXISTS idx_events_created_at ON events(created_at);

            CREATE TABLE IF NOT EXISTS audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at INTEGER NOT NULL,
                actor TEXT NOT NULL DEFAULT 'system',
                action TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                entity_id TEXT NOT NULL,
                detail TEXT NOT NULL DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_audit_log_created_at ON audit_log(created_at);

            CREATE TABLE IF NOT EXISTS generator_telemetry_snapshots (
                generator_id TEXT PRIMARY KEY,
                values_json TEXT NOT NULL DEFAULT '{}',
                defined_json TEXT NOT NULL DEFAULT '[]',
                updated_at INTEGER NOT NULL,
                metric_at_json TEXT NOT NULL DEFAULT '{}',
                FOREIGN KEY(generator_id) REFERENCES generators(id) ON DELETE CASCADE
            );
            """
        )
        conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (int(time.time()),))


def _row(row):
    if row is None:
        return None
    item = dict(row)
    if "enabled" in item:
        item["enabled"] = bool(item.get("enabled"))
    if "active" in item:
        item["active"] = bool(item.get("active"))
    return item


def _user_public(row):
    item = _row(row)
    if item:
        item.pop("password_hash", None)
    return item


def add_audit(actor, action, entity_type, entity_id, detail=""):
    now = int(time.time())
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO audit_log(created_at, actor, action, entity_type, entity_id, detail) VALUES (?, ?, ?, ?, ?, ?)",
            (now, str(actor or "system"), str(action), str(entity_type), str(entity_id), str(detail or "")),
        )
        return cur.lastrowid


def list_audit(limit=200):
    limit = max(1, min(int(limit), 2000))
    with connect() as conn:
        rows = conn.execute("SELECT * FROM audit_log ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [_row(row) for row in rows]


# ---------------------------------------------------------------------------
# Usuários e sessões
# ---------------------------------------------------------------------------


def count_users():
    with connect() as conn:
        return int(conn.execute("SELECT COUNT(*) FROM users").fetchone()[0])


def count_active_admins():
    with connect() as conn:
        return int(
            conn.execute(
                "SELECT COUNT(*) FROM users WHERE role='administrador' AND active=1"
            ).fetchone()[0]
        )


def bootstrap_admin(name, email, password_hash):
    email = str(email).strip().lower()
    now = int(time.time())
    with connect() as conn:
        existing = conn.execute("SELECT * FROM users WHERE lower(email)=lower(?)", (email,)).fetchone()
        if existing:
            return _user_public(existing), False
        any_admin = conn.execute(
            "SELECT 1 FROM users WHERE role='administrador' AND active=1 LIMIT 1"
        ).fetchone()
        if any_admin:
            return None, False
        user_id = f"usr-{uuid.uuid4().hex[:12]}"
        conn.execute(
            """
            INSERT INTO users(id,name,email,password_hash,role,active,last_access,created_at,updated_at)
            VALUES (?,?,?,?,?,1,NULL,?,?)
            """,
            (user_id, str(name).strip() or "Administrador", email, password_hash, "administrador", now, now),
        )
        conn.execute(
            "INSERT INTO audit_log(created_at,actor,action,entity_type,entity_id,detail) VALUES (?,?,?,?,?,?)",
            (now, "system", "bootstrap", "user", user_id, email),
        )
        row = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    return _user_public(row), True


def list_users():
    with connect() as conn:
        rows = conn.execute("SELECT * FROM users ORDER BY name COLLATE NOCASE, email").fetchall()
    return [_user_public(row) for row in rows]


def get_user(user_id):
    with connect() as conn:
        row = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
    return _user_public(row)


def get_user_auth(email):
    with connect() as conn:
        row = conn.execute("SELECT * FROM users WHERE lower(email)=lower(?)", (str(email).strip(),)).fetchone()
    return _row(row)


def rentals_for(user_id):
    with connect() as conn:
        return dict(conn.execute(
            "SELECT generator_id,end_date FROM customer_rentals WHERE user_id=?", (user_id,)
        ).fetchall())


def customer_login_email(tag):
    with connect() as conn:
        rows = conn.execute("""
            SELECT u.email FROM customer_rentals r
            JOIN users u ON u.id=r.user_id JOIN generators g ON g.id=r.generator_id
            WHERE u.active=1 AND u.role='cliente' AND g.tag=? COLLATE NOCASE
              AND r.end_date>=?
        """, (tag.strip(), format_local(time.time(), "%Y-%m-%d"))).fetchall()
    return rows[0][0] if len(rows) == 1 else None


def _check_rentals(conn, user_id):
    conflict = conn.execute("""
        SELECT g.tag FROM customer_rentals a
        JOIN customer_rentals b ON a.generator_id=b.generator_id AND a.user_id<>b.user_id
        JOIN generators g ON g.id=a.generator_id JOIN users u ON u.id=b.user_id
        WHERE a.user_id=? AND u.active=1 AND u.role='cliente'
          AND min(a.end_date,b.end_date)>=? LIMIT 1
    """, (user_id, format_local(time.time(), "%Y-%m-%d"))).fetchone()
    if conflict:
        raise ValueError(f"{conflict[0]} já tem um cliente ativo. Encerre a locação anterior.")


def _replace_rentals(conn, user_id, rentals):
    from datetime import date

    conn.execute("DELETE FROM customer_rentals WHERE user_id=?", (user_id,))
    for generator_id, end in rentals.items():
        if date.fromisoformat(end).isoformat() != end:
            raise ValueError("Data de término inválida")
        if not conn.execute("SELECT 1 FROM generators WHERE id=?", (generator_id,)).fetchone():
            raise ValueError("Gerador não encontrado")
        conn.execute("INSERT INTO customer_rentals VALUES (?,?,?)", (user_id, generator_id, end))


def create_user(data, actor="system"):
    now = int(time.time())
    user_id = data.get("id") or f"usr-{uuid.uuid4().hex[:12]}"
    role = str(data.get("role") or "visualizacao")
    if role not in {"administrador", "operador", "cadastro", "visualizacao", "cliente"}:
        raise ValueError("Perfil inválido")
    record = {
        "id": user_id,
        "name": str(data["name"]).strip(),
        "email": str(data["email"]).strip().lower(),
        "password_hash": data["password_hash"],
        "role": role,
        "active": 1 if data.get("active", True) else 0,
        "created_at": now,
        "updated_at": now,
    }
    with connect() as conn:
        conn.execute(
            """
            INSERT INTO users(id,name,email,password_hash,role,active,last_access,created_at,updated_at)
            VALUES (:id,:name,:email,:password_hash,:role,:active,NULL,:created_at,:updated_at
            )
            """,
            record,
        )
        if role == "cliente":
            _replace_rentals(conn, user_id, data.get("rentals") or {})
            if record["active"]:
                _check_rentals(conn, user_id)
        conn.execute(
            "INSERT INTO audit_log(created_at,actor,action,entity_type,entity_id,detail) VALUES (?,?,?,?,?,?)",
            (now, actor, "create", "user", user_id, f"{record['email']} role={role}"),
        )
    return get_user(user_id)


def update_user(user_id, patch, actor="system"):
    now = int(time.time())
    allowed_roles = {"administrador", "operador", "cadastro", "visualizacao", "cliente"}

    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        current = _row(row)
        if not current:
            return None

        fields = []
        values = []
        detail = []
        prospective_role = current["role"]
        prospective_active = bool(current["active"])

        for key in ("name", "role", "active", "password_hash"):
            if key not in patch or patch[key] is None:
                continue
            value = patch[key]
            if key == "role":
                value = str(value)
                if value not in allowed_roles:
                    raise ValueError("Perfil inválido")
                prospective_role = value
            if key == "active":
                value = 1 if bool(value) else 0
                prospective_active = bool(value)
            fields.append(f"{key}=?")
            values.append(value)
            detail.append(f"{key}=alterado" if key == "password_hash" else f"{key}={value}")

        if (
            current["role"] == "administrador"
            and bool(current["active"])
            and (prospective_role != "administrador" or not prospective_active)
        ):
            remaining = int(
                conn.execute(
                    "SELECT COUNT(*) FROM users "
                    "WHERE role='administrador' AND active=1 AND id<>?",
                    (user_id,),
                ).fetchone()[0]
            )
            if remaining < 1:
                raise LastAdminError(
                    "Não é possível desativar ou rebaixar o último administrador"
                )

        if prospective_role == "cliente" and "rentals" in patch:
            _replace_rentals(conn, user_id, patch["rentals"] or {})
            detail.append(f"locações={patch['rentals']}")
        elif current["role"] == "cliente" and prospective_role != "cliente":
            _replace_rentals(conn, user_id, {})
        if prospective_role == "cliente" and prospective_active:
            _check_rentals(conn, user_id)
        if not fields and not detail:
            return _user_public(row)

        fields.append("updated_at=?")
        values.append(now)
        values.append(user_id)
        conn.execute(f"UPDATE users SET {', '.join(fields)} WHERE id=?", values)
        if prospective_role != current["role"] or patch.get("active") is False or "password_hash" in patch:
            conn.execute("DELETE FROM sessions WHERE user_id=?", (user_id,))
        conn.execute(
            "INSERT INTO audit_log(created_at,actor,action,entity_type,entity_id,detail) "
            "VALUES (?,?,?,?,?,?)",
            (now, actor, "update", "user", user_id, "; ".join(detail)),
        )

    return get_user(user_id)

def delete_user(user_id, actor="system"):
    now = int(time.time())
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM users WHERE id=?", (user_id,)).fetchone()
        current = _row(row)
        if not current:
            return False
        if current["role"] == "administrador" and bool(current["active"]):
            remaining = int(
                conn.execute(
                    "SELECT COUNT(*) FROM users "
                    "WHERE role='administrador' AND active=1 AND id<>?",
                    (user_id,),
                ).fetchone()[0]
            )
            if remaining < 1:
                raise LastAdminError("Não é possível excluir o último administrador")
        conn.execute("DELETE FROM users WHERE id=?", (user_id,))
        conn.execute(
            "INSERT INTO audit_log(created_at,actor,action,entity_type,entity_id,detail) "
            "VALUES (?,?,?,?,?,?)",
            (now, actor, "delete", "user", user_id, current["email"]),
        )
    return True

def touch_user_login(user_id, at=None):
    at = int(at or time.time())
    with connect() as conn:
        conn.execute("UPDATE users SET last_access=?, updated_at=? WHERE id=?", (at, at, user_id))


def create_session(token_hash, user_id, expires_at, remote_ip="", user_agent=""):
    now = int(time.time())
    with connect() as conn:
        conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
        conn.execute(
            """
            INSERT INTO sessions(token_hash,user_id,expires_at,created_at,last_seen,remote_ip,user_agent)
            VALUES (?,?,?,?,?,?,?)
            """,
            (token_hash, user_id, int(expires_at), now, now, remote_ip, user_agent),
        )


def delete_session(token_hash):
    with connect() as conn:
        conn.execute("DELETE FROM sessions WHERE token_hash=?", (token_hash,))


def get_session_user(token_hash, now=None):
    now = int(now or time.time())
    with connect() as conn:
        row = conn.execute(
            """
            SELECT u.*
            FROM sessions s
            JOIN users u ON u.id=s.user_id
            WHERE s.token_hash=? AND s.expires_at>? AND u.active=1
            """,
            (token_hash, now),
        ).fetchone()
        if row:
            conn.execute("UPDATE sessions SET last_seen=? WHERE token_hash=?", (now, token_hash))
    return _row(row)


# ---------------------------------------------------------------------------
# Cadastro do produto
# ---------------------------------------------------------------------------


def list_generators():
    with connect() as conn:
        rows = conn.execute("SELECT * FROM generators ORDER BY tag COLLATE NOCASE").fetchall()
    return [_row(row) for row in rows]


def get_generator(generator_id):
    with connect() as conn:
        row = conn.execute(
            "SELECT * FROM generators WHERE id = ? OR lower(tag) = lower(?)",
            (generator_id, generator_id),
        ).fetchone()
    return _row(row)


def _validate_generator_network_identity(record: dict) -> None:
    transport = str(record.get("transport") or "reverse_tcp").strip()
    allowed = {"reverse_tcp", "modbus_tcp_direct", "rtu_over_tcp", "modbus_rtu_serial"}
    if transport not in allowed:
        raise ValueError("Transporte inválido")

    host = str(record.get("host") or "").strip()
    port = int(record.get("listen_port") or 0)
    unit = int(record.get("modbus_unit") or 1)
    rapid_device = record.get("rapid_device_num")

    if not 1 <= unit <= 247:
        raise ValueError("Modbus Unit ID deve ficar entre 1 e 247")
    if rapid_device is not None and int(rapid_device) <= 0:
        raise ValueError("Rapid Device deve ser positivo")

    if transport == "reverse_tcp":
        if not 1 <= port <= 65535:
            raise ValueError("TCP reverso exige porta de escuta válida")
        offset = int(os.environ.get("RC_RAPID_LOCAL_OFFSET", "10000"))
        local_port = port + offset
        if offset <= 0 or not 1 <= local_port <= 65535:
            raise ValueError(
                "Porta reverse TCP incompatível com RC_RAPID_LOCAL_OFFSET: "
                f"remote={port} offset={offset} local={local_port}"
            )
        return

    if transport in {"modbus_tcp_direct", "rtu_over_tcp"}:
        if not host:
            raise ValueError("Transporte TCP direto exige host/IP")
        if not 1 <= port <= 65535:
            raise ValueError("Transporte TCP direto exige porta válida")
        return

    if not host:
        raise ValueError("Transporte serial exige dispositivo, por exemplo /dev/ttyUSB0")


class GeneratorTagConflictError(ValueError):
    """Tag de gerador já usada por um asset que não é o espelho dele (RCG-06 B02)."""


def _validate_generator_tag_against_assets(conn, record: dict) -> None:
    """Invariante tag de gerador x asset, checada DENTRO da transação de escrita.

    Roda sob BEGIN IMMEDIATE junto com o INSERT/UPDATE do gerador; o lado asset
    (domain_store.create_asset/update_asset) faz a checagem simétrica na própria
    transação. Como o SQLite serializa escritores, não há janela entre checar e gravar.
    """
    tag = str(record.get("tag") or "").strip()
    if not tag:
        return
    conflict = conn.execute(
        "SELECT id FROM assets WHERE tag=? COLLATE NOCASE "
        "AND (legacy_generator_id IS NULL OR legacy_generator_id<>?)",
        (tag, str(record.get("id") or "")),
    ).fetchone()
    if conflict:
        raise GeneratorTagConflictError(
            f"Tag {tag.upper()} já é usada pelo asset {conflict[0]}; "
            "escolha outra tag para o gerador ou renomeie o asset"
        )


def _validate_domain_connection_conflicts(conn, record: dict) -> None:
    """Evita gravar no legado uma identidade que o domínio v3 recusaria.

    As duas representações compartilham o mesmo SQLite. Validar dentro da
    transação de escrita evita que a API persista um gerador e só descubra o
    conflito ao tentar espelhá-lo no domínio v3 depois do commit.
    """
    required_tables = {"assets", "controller_instances", "controller_connections"}
    present = {
        str(row[0])
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name IN ('assets','controller_instances','controller_connections')"
        ).fetchall()
    }
    if present != required_tables:
        return

    _validate_generator_tag_against_assets(conn, record)

    generator_id = str(record.get("id") or "")
    mirror_id = f"conn-{generator_id}" if generator_id else ""
    exclude_mirror = False
    if mirror_id:
        mirror = conn.execute(
            """
            SELECT cc.id
            FROM controller_connections cc
            JOIN controller_instances ci ON ci.id=cc.controller_id
            JOIN assets a ON a.id=ci.asset_id
            WHERE cc.id=? AND a.legacy_generator_id=?
            """,
            (mirror_id, generator_id),
        ).fetchone()
        exclude_mirror = mirror is not None

    suffix = " AND id<>?" if exclude_mirror else ""
    transport = str(record.get("transport") or "reverse_tcp").strip()
    if transport == "reverse_tcp":
        params = [
            int(record.get("listen_port") or 0),
            int(record.get("modbus_unit") or 1),
        ]
        if exclude_mirror:
            params.append(mirror_id)
        conflict = conn.execute(
            "SELECT id FROM controller_connections "
            "WHERE transport='reverse_tcp' AND listen_port=? AND modbus_unit=?" + suffix,
            params,
        ).fetchone()
        if conflict:
            raise sqlite3.IntegrityError(
                "domain controller_connections reverse identity conflict"
            )

    rapid_device = record.get("rapid_device_num")
    if rapid_device is not None:
        params = [int(rapid_device)]
        if exclude_mirror:
            params.append(mirror_id)
        conflict = conn.execute(
            "SELECT id FROM controller_connections WHERE rapid_device_num=?" + suffix,
            params,
        ).fetchone()
        if conflict:
            raise sqlite3.IntegrityError(
                "domain controller_connections rapid_device_num conflict"
            )


def _normalize_nominal_power_kw(value):
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Potência nominal deve ser um número em kW") from exc
    if not math.isfinite(number) or number <= 0 or number > 100000:
        raise ValueError("Potência nominal deve ficar entre 0 e 100000 kW")
    return number


def _normalize_fuel_capacity_l(value):
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Capacidade do tanque deve ser um número em litros") from exc
    if not math.isfinite(number) or number <= 0 or number > 100000:
        raise ValueError("Capacidade do tanque deve ficar entre 0 e 100000 L")
    return number


# RCG-09 CR-03 (Q01 rev 116/119): framing misto numa porta reverse TCP (a bridge bloquearia a
# porta inteira) é invariante do banco, checado sob BEGIN IMMEDIATE em toda gravação de gerador:
# criar, editar (inclusive a reconfiguração industrial e o rollback dela), compensação CAS e
# qualquer caminho que importe só app.db (ex.: ops/migrate_old_db.py). Não depende de registro nem
# de import lateral. Lê só os geradores ativos da mesma porta. Só julga a gravação que muda a
# identidade de conexão (criar, ou transporte/porta/modelo/habilitação): editar o nome de um legado
# não esbarra num estado que ele já tinha. Porta com override de framing (mesmo env da bridge) fica
# fora da regra, porque a bridge usa um só framing nela.
class GeneratorFramingConflictError(sqlite3.IntegrityError):
    """Framing misto na mesma porta reverse TCP (RCG-09 CR-03)."""


_CONNECTION_IDENTITY = ("transport", "listen_port", "controller_model", "enabled")


def framing_override_ports() -> set[int]:
    """Portas com framing declarado em RC_RAPID_PORT_FRAMING_OVERRIDES (mesmo env da bridge)."""
    ports: set[int] = set()
    for token in os.environ.get("RC_RAPID_PORT_FRAMING_OVERRIDES", "").split(","):
        port_raw = token.split("=", 1)[0].strip()
        if port_raw.isdigit():
            ports.add(int(port_raw))
    return ports


def reverse_tcp_framing(generator: dict) -> str:
    """Mesma regra da bridge (_remote_framing_for_generator): framing do pack, padrão modbus_tcp."""
    from .controller_library import pack_for_model  # sem ciclo: controller_library não usa db

    pack = pack_for_model(generator.get("controller_model") or "") or {}
    return str(pack.get("reverseTcpFraming") or "modbus_tcp").strip().lower()


def reverse_framing_conflict(record: dict, others) -> str:
    """Motivo do conflito de framing de ``record`` contra ``others`` ("" = sem conflito)."""
    if str(record.get("transport") or "") != "reverse_tcp" or not record.get("enabled", 1):
        return ""
    port = int(record.get("listen_port") or 0)
    if port in framing_override_ports():
        return ""
    framing = reverse_tcp_framing(record)
    for other in others:
        if str(other.get("id") or "") == str(record.get("id") or "") or not other.get("enabled"):
            continue
        if other.get("transport") != "reverse_tcp" or int(other.get("listen_port") or 0) != port:
            continue
        other_framing = reverse_tcp_framing(other)
        if other_framing != framing:
            return (
                f"Framing misto na porta reverse TCP {port}: {other['tag']} usa {other_framing} "
                f"e esta controladora usa {framing}; a bridge bloquearia a porta inteira. "
                "Use outra porta/modem"
            )
    return ""


def _same_connection_identity(previous: dict, record: dict) -> bool:
    for key in _CONNECTION_IDENTITY:
        if key == "enabled":
            if bool(previous.get(key)) != bool(record.get(key, 1)):
                return False
        elif str(previous.get(key) or "").strip() != str(record.get(key) or "").strip():
            return False
    return True


def _validate_reverse_framing(conn, record: dict, previous: dict | None) -> None:
    """Chamado DENTRO da transação de escrita, com ``previous`` lido nela (None ao criar)."""
    if previous is not None and _same_connection_identity(previous, record):
        return
    if str(record.get("transport") or "") != "reverse_tcp":
        return
    others = [
        _row(row)
        for row in conn.execute(
            "SELECT * FROM generators WHERE id<>? AND transport='reverse_tcp' AND listen_port=? "
            "AND enabled=1",
            (str(record.get("id") or ""), int(record.get("listen_port") or 0)),
        ).fetchall()
    ]
    reason = reverse_framing_conflict(record, others)
    if reason:
        raise GeneratorFramingConflictError(reason)


def _generator_row(conn, generator_id: str):
    return _row(conn.execute("SELECT * FROM generators WHERE id=?", (generator_id,)).fetchone())


def create_generator(data, actor="system"):
    now = int(time.time())
    generator_id = data.get("id") or f"gen-{uuid.uuid4().hex[:12]}"
    record = {
        "id": generator_id,
        "tag": data["tag"].strip().upper(),
        "name": (data.get("name") or data["tag"]).strip(),
        "customer": (data.get("customer") or "").strip(),
        "site": data["site"].strip(),
        "controller_type": data["controller_type"].strip().upper(),
        "controller_model": data["controller_model"].strip(),
        "transport": (data.get("transport") or "reverse_tcp").strip(),
        "host": (data.get("host") or "").strip(),
        "listen_port": int(data.get("listen_port") or 0),
        "modbus_unit": int(data.get("modbus_unit") or 1),
        "rapid_device_num": data.get("rapid_device_num"),
        "nominal_power_kw": _normalize_nominal_power_kw(data.get("nominal_power_kw")),
        "fuel_capacity_l": _normalize_fuel_capacity_l(data.get("fuel_capacity_l")),
        "power_topology": str(data.get("power_topology") or "auto").strip().lower(),
        "enabled": 1 if data.get("enabled", True) else 0,
        "created_at": now,
        "updated_at": now,
    }
    if record["power_topology"] not in {"auto", "mains_genset", "genset_only"}:
        raise ValueError("Topologia elétrica inválida")
    _validate_generator_network_identity(record)
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        _validate_domain_connection_conflicts(conn, record)
        _validate_reverse_framing(conn, record, None)
        conn.execute(
            """
            INSERT INTO generators (
                id, tag, name, customer, site, controller_type, controller_model,
                transport, host, listen_port, modbus_unit, rapid_device_num, nominal_power_kw,
                fuel_capacity_l, power_topology, enabled, created_at, updated_at
            ) VALUES (
                :id, :tag, :name, :customer, :site, :controller_type, :controller_model,
                :transport, :host, :listen_port, :modbus_unit, :rapid_device_num, :nominal_power_kw,
                :fuel_capacity_l, :power_topology, :enabled, :created_at, :updated_at
            )
            """,
            record,
        )
        conn.execute(
            "INSERT INTO audit_log(created_at,actor,action,entity_type,entity_id,detail) VALUES (?,?,?,?,?,?)",
            (now, actor, "create", "generator", generator_id, record["tag"]),
        )
        conn.execute(
            "INSERT INTO events(generator_id,level,message,created_at) VALUES (?,?,?,?)",
            (generator_id, "INFO", f"Gerador {record['tag']} cadastrado", now),
        )
    return get_generator(generator_id)


def _normalized_generator_value(key, value):
    if key == "enabled":
        return 1 if bool(value) else 0
    if key in {"listen_port", "modbus_unit", "rapid_device_num"}:
        return int(value)
    if key == "nominal_power_kw":
        return _normalize_nominal_power_kw(value)
    if key == "fuel_capacity_l":
        return _normalize_fuel_capacity_l(value)
    if key == "power_topology":
        text = str(value or "auto").strip().lower()
        if text not in {"auto", "mains_genset", "genset_only"}:
            raise ValueError("Topologia elétrica inválida")
        return text
    if key == "tag":
        return str(value).strip().upper()
    if key == "controller_type":
        return str(value).strip().upper()
    if key in {"name", "customer", "site", "controller_model", "transport", "host"}:
        return str(value).strip()
    return value


def _comparable_generator_value(key, current_value):
    if key in {"listen_port", "modbus_unit", "rapid_device_num"} and current_value is not None:
        return int(current_value)
    if key in {"tag", "controller_type"} and current_value is not None:
        return str(current_value).strip().upper()
    if key == "enabled":
        return 1 if bool(current_value) else 0
    if isinstance(current_value, str):
        return current_value.strip()
    return current_value


def _assert_generator_patch_allowed(current, normalized_patch, industrial_identity, allow) -> None:
    """Travas de identidade industrial e de habilitação contra o registro dado."""
    if allow:
        return
    provisioned = int(current.get("rapid_device_num") or 0) > 0
    for key, value in normalized_patch.items():
        current_value = _comparable_generator_value(key, current.get(key))
        if provisioned and key in industrial_identity and value != current_value:
            raise sqlite3.IntegrityError(
                "Identidade industrial de gerador provisionado não pode ser alterada diretamente. "
                "Deprovisione com preservação de histórico antes de mudar tag/controladora/transporte/porta/Unit/Device."
            )
        if key == "enabled" and value != current_value:
            raise sqlite3.IntegrityError(
                "Estado de habilitação deve ser alterado pelo fluxo industrial de reconfiguração"
            )


def update_generator(
    generator_id,
    patch,
    actor="system",
    *,
    allow_industrial_identity=False,
):
    current = get_generator(generator_id)
    if not current:
        return None
    allowed = {
        "tag", "name", "customer", "site", "controller_type", "controller_model",
        "transport", "host", "listen_port", "modbus_unit", "rapid_device_num",
        "nominal_power_kw", "fuel_capacity_l", "power_topology", "enabled",
    }
    industrial_identity = {
        "tag",
        "controller_type",
        "controller_model",
        "transport",
        "host",
        "listen_port",
        "modbus_unit",
        "rapid_device_num",
    }
    provisioned = int(current.get("rapid_device_num") or 0) > 0
    fields, values, detail = [], [], []
    normalized_patch = {}
    for key, value in patch.items():
        if key not in allowed:
            continue
        if value is None and key not in {"nominal_power_kw", "fuel_capacity_l"}:
            continue
        value = _normalized_generator_value(key, value)
        current_value = current.get(key)
        if key in {"listen_port", "modbus_unit", "rapid_device_num"} and current_value is not None:
            current_value = int(current_value)
        elif key in {"tag", "controller_type"} and current_value is not None:
            current_value = str(current_value).strip().upper()
        elif isinstance(current_value, str):
            current_value = current_value.strip()

        if (
            provisioned
            and not allow_industrial_identity
            and key in industrial_identity
            and value != current_value
        ):
            raise sqlite3.IntegrityError(
                "Identidade industrial de gerador provisionado não pode ser alterada diretamente. "
                "Deprovisione com preservação de histórico antes de mudar tag/controladora/transporte/porta/Unit/Device."
            )
        if key == "enabled" and value != current_value and not allow_industrial_identity:
            raise sqlite3.IntegrityError(
                "Estado de habilitação deve ser alterado pelo fluxo industrial de reconfiguração"
            )
        if value == current_value:
            continue
        fields.append(f"{key}=?")
        values.append(value)
        normalized_patch[key] = value
        detail.append(f"{key}={value}")
    if not fields:
        return current

    prospective = {**current, **normalized_patch}
    _validate_generator_network_identity(prospective)

    fields.append("updated_at=?")
    values.append(int(time.time()))
    values.append(current["id"])
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        # RCG-09 CR-03 (Q01 rev 119): ``current`` foi lido antes da transação; outra gravação pode
        # ter mudado o registro nesse meio tempo (ex.: o modelo). Relê aqui, revalida as travas e
        # recalcula o estado prospectivo sobre o registro atual antes de validar e gravar.
        fresh = _generator_row(conn, current["id"])
        if not fresh:
            return None
        _assert_generator_patch_allowed(
            fresh, normalized_patch, industrial_identity, allow_industrial_identity
        )
        prospective = {**fresh, **normalized_patch}
        _validate_generator_network_identity(prospective)
        _validate_domain_connection_conflicts(conn, prospective)
        _validate_reverse_framing(conn, prospective, fresh)
        conn.execute(f"UPDATE generators SET {', '.join(fields)} WHERE id=?", values)
        conn.execute(
            "INSERT INTO audit_log(created_at,actor,action,entity_type,entity_id,detail) VALUES (?,?,?,?,?,?)",
            (int(time.time()), actor, "update", "generator", current["id"], "; ".join(detail)),
        )
    return get_generator(current["id"])


GENERATOR_CAS_COLUMNS = frozenset({
    "tag", "name", "customer", "site", "controller_type", "controller_model",
    "transport", "host", "listen_port", "modbus_unit", "rapid_device_num",
    "nominal_power_kw", "fuel_capacity_l", "power_topology", "enabled",
})


def revert_generator_fields(generator_id, expected: dict, restore: dict, actor="system") -> list:
    """FAB-0109 M9 (Q01 rev 74): compensação com compare-and-swap por campo, numa só transação.

    Cada campo de ``restore`` volta ao valor dado SOMENTE se ainda tiver o valor ``expected``
    (o que a operação a desfazer gravou): ``UPDATE ... WHERE id=? AND campo IS ?`` dentro de
    BEGIN IMMEDIATE. Campo alterado por outra pessoa depois fica como ela deixou (não é perda:
    o valor já não é nosso). A identidade de rede do estado resultante é revalidada na mesma
    transação. Devolve os campos efetivamente restaurados.
    """
    keys = [key for key in restore if key in expected]
    unknown = [key for key in keys if key not in GENERATOR_CAS_COLUMNS]
    if unknown:
        raise ValueError(f"campos fora do contrato de gerador: {unknown}")
    if not keys:
        return []
    now = int(time.time())
    restored = []
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        before = _generator_row(conn, generator_id)
        for key in keys:
            cursor = conn.execute(
                f"UPDATE generators SET {key}=?, updated_at=? WHERE id=? AND {key} IS ?",
                (restore[key], now, generator_id, expected[key]),
            )
            if cursor.rowcount:
                restored.append(key)
        if restored:
            row = conn.execute("SELECT * FROM generators WHERE id=?", (generator_id,)).fetchone()
            prospective = _row(row) or {}
            _validate_generator_network_identity(prospective)
            _validate_domain_connection_conflicts(conn, prospective)
            _validate_reverse_framing(conn, prospective, before)
            conn.execute(
                "INSERT INTO audit_log(created_at,actor,action,entity_type,entity_id,detail) VALUES (?,?,?,?,?,?)",
                (now, actor, "revert", "generator", generator_id,
                 "; ".join(f"{key}={restore[key]}" for key in restored)),
            )
    return restored


class GeneratorRenameError(ValueError):
    """Pedido de troca de tag inválido para o estado atual do cadastro (FAB-0133)."""


def _assert_tag_unreferenced(conn, tags: tuple[str, str]) -> None:
    """Token de API e regra de automação aceitam a tag no lugar do id: a permissão seguiria a tag."""
    present = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    wanted = {tag.lower() for tag in tags}
    if "api_tokens" in present:
        for row in conn.execute("SELECT id, allowed_generators FROM api_tokens WHERE active=1"):
            if wanted & {item.strip().lower() for item in str(row[1] or "").splitlines()}:
                raise GeneratorTagConflictError(
                    f"O token de API {row[0]} cita a tag {' ou '.join(tags)}; "
                    "revogue-o ou recrie-o pelo id do gerador antes de renomear"
                )
    if "automation_rules" in present:
        # Tag inteira em qualquer sintaxe aceita pelo motor (JSON ou "gatilho:TAG").
        pattern = re.compile(
            r"(?<![\w-])(?:" + "|".join(re.escape(tag) for tag in tags) + r")(?![\w-])", re.IGNORECASE
        )
        for row in conn.execute("SELECT id, trigger_text, action_text FROM automation_rules"):
            if pattern.search(f"{row[1]} {row[2]}"):
                raise GeneratorTagConflictError(
                    f"A regra de automação {row[0]} cita a tag {' ou '.join(tags)}; "
                    "ajuste a regra para o id do gerador antes de renomear"
                )


def rename_generator_tag(generator_id, expected_tag, new_tag, actor="system", *, reason, dry_run=False) -> dict:
    """FAB-0133: troca SÓ a tag do gerador e do asset espelho; os dois mudam juntos ou nenhum muda.

    Existe porque a tag de gerador provisionado é identidade industrial e ``update_generator`` a
    recusa. Conexão, Unit, Line, Device, canais e bindings casam por ``generator_id`` e não são
    tocados: nada reinicia, e o histórico continua no mesmo id. Os nomes dentro do Rapid só
    mudam na próxima reconciliação do gerador. Desfazer é a mesma chamada no sentido inverso.

    ``dry_run`` executa a transação inteira e a desfaz: o ensaio passa pelas mesmas recusas.
    """
    old = str(expected_tag or "").strip().upper()
    new = str(new_tag or "").strip().upper()
    reason = str(reason or "").strip()
    if not new:
        raise GeneratorRenameError("A tag nova não pode ser vazia")
    if len(new) > 32:
        raise GeneratorRenameError("A tag nova passa de 32 caracteres")
    if not reason:
        raise GeneratorRenameError("Informe o motivo da troca de tag")
    now = int(time.time())
    with connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT id, tag FROM generators WHERE id=?", (str(generator_id),)).fetchone()
        if not row:
            raise LookupError(f"Gerador não encontrado pelo id: {generator_id}")
        current = str(row["tag"])
        if current.upper() != old:
            raise GeneratorRenameError(f"A tag atual é {current}, não {old or '(vazia)'}; nada foi feito")
        if current == new:
            raise GeneratorRenameError(f"A tag já é {new}")
        taken = conn.execute(
            "SELECT id FROM generators WHERE id<>? AND (tag=? COLLATE NOCASE OR id=? COLLATE NOCASE)",
            (row["id"], new, new),
        ).fetchone()
        if taken:
            raise GeneratorTagConflictError(f"Tag {new} já é usada pelo gerador {taken[0]}")
        _validate_generator_tag_against_assets(conn, {"id": row["id"], "tag": new})
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='lifecycle_operations'"
        ).fetchone():
            active = conn.execute(
                "SELECT id FROM lifecycle_operations WHERE generator_id=? AND status IN ('queued','running')",
                (row["id"],),
            ).fetchone()
            if active:
                raise GeneratorTagConflictError(f"A operação {active[0]} deste gerador ainda está em andamento")
        _assert_tag_unreferenced(conn, (current, new))
        mirror = conn.execute("SELECT id FROM assets WHERE legacy_generator_id=?", (row["id"],)).fetchone()
        if not mirror:
            raise GeneratorRenameError("O gerador não tem asset espelho; sincronize o cadastro antes de renomear")
        conn.execute("UPDATE generators SET tag=?, updated_at=? WHERE id=?", (new, now, row["id"]))
        conn.execute("UPDATE assets SET tag=?, updated_at=? WHERE id=?", (new, now, mirror["id"]))
        conn.execute(
            "INSERT INTO audit_log(created_at,actor,action,entity_type,entity_id,detail) VALUES (?,?,?,?,?,?)",
            (now, actor, "rename_tag", "generator", row["id"], json.dumps(
                {"antes": current, "depois": new, "motivo": reason, "asset": mirror["id"]},
                ensure_ascii=False, sort_keys=True)),
        )
        result = _row(conn.execute("SELECT * FROM generators WHERE id=?", (row["id"],)).fetchone())
        if dry_run:
            conn.rollback()
    return result


def delete_generator(generator_id, actor="system"):
    current = get_generator(generator_id)
    if not current:
        return False
    now = int(time.time())
    with connect() as conn:
        conn.execute(
            "INSERT INTO audit_log(created_at,actor,action,entity_type,entity_id,detail) VALUES (?,?,?,?,?,?)",
            (now, actor, "delete", "generator", current["id"], current["tag"]),
        )
        conn.execute("DELETE FROM generators WHERE id = ?", (current["id"],))
    return True


# FAB-0097 R2: cada métrica do snapshot carrega o próprio carimbo (metric_at_json). Um
# last-known carregado de uma amostra antiga NÃO ganha o carimbo da amostra atual: antes o
# snapshot inteiro era regravado com updated_at novo e o valor velho parecia recente.
# Carimbo 0 = proveniência DESCONHECIDA (linha anterior à v6, ou banco ainda sem a coluna): o
# updated_at legado não prova a idade de nenhuma métrica (o código antigo o renovava ao
# regravar valor velho), então a métrica fica stale até chegar amostra real.
UNKNOWN_METRIC_AT = 0
_SNAPSHOT_COLUMNS = "generator_id, values_json, defined_json, updated_at, metric_at_json"
_SNAPSHOT_COLUMNS_LEGACY = "generator_id, values_json, defined_json, updated_at, '{}' AS metric_at_json"


def _snapshot_from_row(row) -> dict | None:
    try:
        values = json.loads(row["values_json"])
        defined = json.loads(row["defined_json"])
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(values, dict) or not isinstance(defined, list):
        return None
    updated_at = int(row["updated_at"])
    try:
        raw_at = json.loads(row["metric_at_json"] or "{}")
    except (TypeError, ValueError, json.JSONDecodeError):
        raw_at = {}
    metric_at: dict[str, int] = {}
    for key in values:
        try:
            stamp = int((raw_at or {}).get(key)) if isinstance(raw_at, dict) else None
        except (TypeError, ValueError, OverflowError):
            stamp = None
        # Sem carimbo próprio (linha anterior à v6): proveniência desconhecida, nunca updated_at.
        metric_at[str(key)] = (
            min(stamp, updated_at) if stamp is not None and stamp > 0 else UNKNOWN_METRIC_AT
        )
    return {"values": values, "defined": defined, "updated_at": updated_at, "metric_at": metric_at}


def _select_snapshots(conn, where: str = "", params: tuple = ()) -> list:
    try:
        return conn.execute(
            f"SELECT {_SNAPSHOT_COLUMNS} FROM generator_telemetry_snapshots {where}", params
        ).fetchall()
    except sqlite3.OperationalError as exc:
        if "metric_at_json" not in str(exc):
            raise
        # Banco ainda sem a migração v6 (ex.: worker lendo antes do ExecStartPre da API).
        return conn.execute(
            f"SELECT {_SNAPSHOT_COLUMNS_LEGACY} FROM generator_telemetry_snapshots {where}", params
        ).fetchall()


def get_telemetry_snapshot(generator_id):
    try:
        with connect() as conn:
            rows = _select_snapshots(conn, "WHERE generator_id=?", (generator_id,))
    except sqlite3.OperationalError:
        return None
    return _snapshot_from_row(rows[0]) if rows else None


def list_telemetry_snapshots() -> dict[str, dict]:
    """Todos os snapshots numa única consulta (pré-carga do overlay; evita 1 SELECT por gerador).

    Falha de leitura PROPAGA: o chamador distingue "nenhum snapshot" de "não consegui ler" e
    não transforma erro em ausência de last-known.
    """
    with connect() as conn:
        rows = _select_snapshots(conn)
    result: dict[str, dict] = {}
    for row in rows:
        snapshot = _snapshot_from_row(row)
        if snapshot is not None:
            result[str(row["generator_id"])] = snapshot
    return result


def _has_metric_at_column(conn) -> bool:
    return any(
        str(row[1]) == "metric_at_json"
        for row in conn.execute("PRAGMA table_info(generator_telemetry_snapshots)").fetchall()
    )


def _save_snapshot(conn, generator_id, values, defined, updated_at, metric_at, merge_existing, has_metric_at):
    if not values:
        return False
    timestamp = int(updated_at or time.time())
    safe_values = {
        str(key): value
        for key, value in dict(values).items()
        if isinstance(value, (int, float)) and not isinstance(value, bool)
    }
    if not safe_values:
        return False
    metric_names = sorted(set(defined or safe_values.keys()))
    stamps: dict[str, int] = {}
    for key in safe_values:
        raw = (metric_at or {}).get(key)
        try:
            # Sem carimbo informado: amostra do próprio chamador (timestamp). Carimbo <= 0:
            # desconhecido, preservado como tal (não rejuvenesce na regravação).
            stamps[key] = (
                timestamp if raw is None else max(UNKNOWN_METRIC_AT, min(int(raw), timestamp))
            )
        except (TypeError, ValueError, OverflowError):
            stamps[key] = UNKNOWN_METRIC_AT
    if merge_existing:
        current = conn.execute(
            f"SELECT {_SNAPSHOT_COLUMNS if has_metric_at else _SNAPSHOT_COLUMNS_LEGACY} "
            "FROM generator_telemetry_snapshots WHERE generator_id=?",
            (generator_id,),
        ).fetchone()
        previous = _snapshot_from_row(current) if current else None
        if previous:
            for key, value in previous["values"].items():
                if key not in safe_values:
                    safe_values[key] = value
                    stamps[key] = previous["metric_at"].get(key, UNKNOWN_METRIC_AT)
            metric_names = sorted(set(previous["defined"]) | set(metric_names))
    values_json = json.dumps(safe_values, separators=(",", ":"), sort_keys=True)
    defined_json = json.dumps(metric_names, separators=(",", ":"))
    if has_metric_at:
        conn.execute(
            """
            INSERT INTO generator_telemetry_snapshots(generator_id,values_json,defined_json,updated_at,metric_at_json)
            VALUES (?,?,?,?,?)
            ON CONFLICT(generator_id) DO UPDATE SET
                values_json=excluded.values_json,
                defined_json=excluded.defined_json,
                updated_at=excluded.updated_at,
                metric_at_json=excluded.metric_at_json
            """,
            (generator_id, values_json, defined_json, timestamp,
             json.dumps(stamps, separators=(",", ":"), sort_keys=True)),
        )
    else:
        conn.execute(
            """
            INSERT INTO generator_telemetry_snapshots(generator_id,values_json,defined_json,updated_at)
            VALUES (?,?,?,?)
            ON CONFLICT(generator_id) DO UPDATE SET
                values_json=excluded.values_json,
                defined_json=excluded.defined_json,
                updated_at=excluded.updated_at
            """,
            (generator_id, values_json, defined_json, timestamp),
        )
    return True


def save_telemetry_snapshot(
    generator_id, values, defined=None, updated_at=None, *, merge_existing=False, metric_at=None
):
    """Grava um snapshot. ``metric_at`` = carimbo real por métrica (ausente = ``updated_at``;
    0 = proveniência desconhecida); nenhum carimbo pode ser posterior a ``updated_at``."""
    if not values:
        return
    with connect() as conn:
        _save_snapshot(
            conn, generator_id, values, defined, updated_at, metric_at, merge_existing,
            _has_metric_at_column(conn),
        )


def save_telemetry_snapshots(items) -> int:
    """Grava vários snapshots numa única transação (gravador de fundo).

    ``items``: iterável de (generator_id, values, defined, kwargs) com kwargs aceitos por
    save_telemetry_snapshot. Devolve quantos foram gravados. Falha = rollback de todos.
    """
    written = 0
    with connect() as conn:
        has_metric_at = _has_metric_at_column(conn)
        for generator_id, values, defined, kwargs in items:
            kwargs = dict(kwargs or {})
            if _save_snapshot(
                conn,
                generator_id,
                values,
                defined,
                kwargs.get("updated_at"),
                kwargs.get("metric_at"),
                bool(kwargs.get("merge_existing")),
                has_metric_at,
            ):
                written += 1
    return written


def add_event(generator_id, level, message):
    now = int(time.time())
    with connect() as conn:
        cur = conn.execute(
            "INSERT INTO events(generator_id,level,message,created_at) VALUES (?,?,?,?)",
            (generator_id, str(level).upper(), str(message), now),
        )
        return cur.lastrowid


def list_events(limit=200, generator_id: str | None = None):
    limit = max(1, min(int(limit), 2000))
    with connect() as conn:
        if generator_id:
            rows = conn.execute(
                """
                SELECT e.id, e.generator_id, e.level, e.message, e.created_at,
                       g.tag, g.name, g.site
                FROM events e
                LEFT JOIN generators g ON g.id = e.generator_id
                WHERE e.generator_id=?
                ORDER BY e.id DESC
                LIMIT ?
                """,
                (generator_id, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT e.id, e.generator_id, e.level, e.message, e.created_at,
                       g.tag, g.name, g.site
                FROM events e
                LEFT JOIN generators g ON g.id = e.generator_id
                ORDER BY e.id DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
    return [_row(row) for row in rows]
