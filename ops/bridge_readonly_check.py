#!/usr/bin/env python3
"""Verificacao SOMENTE LEITURA da bridge para o runbook (RCG-07 FAB-0091).

Diferente do ops/vm-smoke.sh, que inicializa/migra o banco e cria uma
sessao temporaria, este script nao escreve nada:
- SQLite sempre aberto com URI `mode=ro`;
- sem importar app.* (nenhuma migracao);
- apenas systemctl show, ss, /proc e leitura de arquivos.

Modos:
  check  --expected-sha SHA    estado da bridge contra o release esperado
         [--require-rapid]     exige sessoes Rapid (omitir antes de subir o Rapid)
  schema --snapshot ARQ        confere a integridade do snapshot e compara o esquema
                               do banco vivo: IGUAL so com SQL bruto byte a byte
                               identico (+ xinfo e user_version); qualquer diferenca =
                               INCOMPATIVEL; usado no rollback

  journal [--journal ARQ]      estado do diario de pendencias de comando (E01):
                               OK / PRIMEIRA_INSTALACAO / PERDA_SUSPEITA / ILEGIVEL

Saida 0 = ok/IGUAL, 1 = falha/INCOMPATIVEL (ver texto), 2 = erro de uso.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import time
from pathlib import Path

BASE = Path(os.environ.get("RC_PROJECT_ROOT", "/opt/rc-geradores"))
DB_FILE = Path(os.environ.get("RC_DB_FILE", "/var/lib/rc-geradores/rc-geradores.db"))
MARKER = Path("/var/lib/rc-geradores/deployed-commit")
STATUS_FILE = Path(os.environ.get("RC_BRIDGE_STATUS_FILE", "/run/rc-geradores/bridge-status.json"))
UNIT = "rc-geradores-bridge.service"
STATUS_MAX_AGE_S = 60  # teto operacional do arquivo de status; H08 (10 s) e medido no simulador


def connect_ro(path: Path) -> sqlite3.Connection:
    if not path.is_file():
        raise SystemExit(f"banco ausente: {path}")
    return sqlite3.connect(f"file:{path}?mode=ro", uri=True)


def reverse_ports(db: Path) -> list[int]:
    con = connect_ro(db)
    try:
        rows = con.execute(
            "SELECT DISTINCT listen_port FROM generators "
            "WHERE enabled = 1 AND transport = 'reverse_tcp' AND listen_port > 0 ORDER BY listen_port"
        ).fetchall()
    finally:
        con.close()
    return [int(r[0]) for r in rows]


def quote_ident(name: str) -> str:
    """Identificador SQL citado ("..." com aspas duplicadas); nunca repr() do Python."""
    return '"' + name.replace('"', '""') + '"'


def schema_fingerprint(db: Path) -> dict:
    """Esquema exato: SQL BRUTO de cada objeto do sqlite_master (tabela, indice,
    view, trigger), colunas por PRAGMA table_xinfo (tipo, NOT NULL, DEFAULT, PK,
    oculta), user_version e integridade (quick_check)."""
    con = connect_ro(db)
    try:
        objects: dict[str, dict] = {}
        for kind, name, tbl, sql in con.execute(
            # TODOS os objetos, sem filtro (Q01 rev. 09: LIKE 'sqlite_%' tem `_` coringa e
            # escondia uma view valida 'sqliteX'). Internos (sqlite_sequence,
            # sqlite_stat*, sqlite_autoindex_*) tambem sao comparados: na duvida, diferente.
            "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type, name"
        ):
            entry = {"type": kind, "table": tbl, "sql_raw": sql}
            if kind == "table":
                entry["columns"] = [tuple(row) for row in con.execute(f"PRAGMA table_xinfo({quote_ident(name)})").fetchall()]
            objects[f"{kind}:{name}"] = entry
        version = con.execute("PRAGMA user_version").fetchone()[0]
        integrity = [r[0] for r in con.execute("PRAGMA quick_check")]
    finally:
        con.close()
    return {"objects": objects, "user_version": version, "integrity": integrity}


def compare_schema(live: dict, snapshot: dict) -> tuple[str, list[str]]:
    """IGUAL somente se cada objeto tiver o SQL bruto byte a byte identico, as
    mesmas colunas (xinfo) e o mesmo user_version, sem objeto a mais ou a menos.
    Qualquer diferenca (inclusive so espaco, comentario ou objeto novo) e
    INCOMPATIVEL: o pior caso e uma restauracao desnecessaria, nunca um falso IGUAL.
    Decisao M01 apos Q01 rev. 08."""
    notes: list[str] = []
    if live["user_version"] != snapshot["user_version"]:
        notes.append(f"user_version {snapshot['user_version']} -> {live['user_version']}")
    lo, so = live["objects"], snapshot["objects"]
    for key in sorted(set(so) | set(lo)):
        old, new = so.get(key), lo.get(key)
        if new is None:
            notes.append(f"{key} removido")
        elif old is None:
            notes.append(f"{key} novo")
        elif old["sql_raw"] != new["sql_raw"]:
            notes.append(f"{key}: SQL bruto diferente")
        elif old.get("columns") != new.get("columns"):
            notes.append(f"{key}: colunas (xinfo) diferentes")
    if notes:
        return "INCOMPATIVEL", [f"INCOMPATIVEL: {n}" for n in notes]
    return "IGUAL", notes


PATH_KEYS = ("RC_DATA_DIR", "RC_DB_FILE", "RC_COMMAND_STATE_FILE")


def env_paths(env_file: Path) -> dict[str, str]:
    """Le SO as chaves de caminho do EnvironmentFile de producao (nenhum segredo e
    lido para fora deste dicionario nem impresso). Ambiente do processo tem prioridade."""
    values: dict[str, str] = {}
    try:
        lines = env_file.read_text(encoding="utf-8").splitlines()
    except OSError:
        lines = []
    for raw in lines:
        line = raw.strip()
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, sep, value = line.partition("=")
        key = key.strip()
        if sep and key in PATH_KEYS:
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            values[key] = value
    values.update({k: os.environ[k] for k in PATH_KEYS if os.environ.get(k)})
    return values


def default_journal_and_db(env_file: Path) -> tuple[Path, Path]:
    env = env_paths(env_file)
    data_dir = Path(env.get("RC_DATA_DIR", "/var/lib/rc-geradores"))
    journal = Path(env.get("RC_COMMAND_STATE_FILE", str(data_dir / "command-state.json")))
    db = Path(env.get("RC_DB_FILE", str(data_dir / "rc-geradores.db")))
    return journal, db


JOURNAL_FILE = Path(os.environ.get(
    "RC_COMMAND_STATE_FILE",
    str(Path(os.environ.get("RC_DATA_DIR", "/var/lib/rc-geradores")) / "command-state.json"),
))
JOURNAL_INIT_ACTION = "command_state_journal_initialized"
JOURNAL_RECENT_HOURS = 72  # mesma janela do init do E01 (COMMAND_STATE_INIT_RECENT_HOURS)

# Replica EXATA da validacao do diario na bridge (E01, backend/app/bridge.py
# _valid_command_entry, fix/rcg07-comandos-estados-bridge f23602e). Nao importa o app
# (efeitos colaterais/migracao); a paridade e provada no teste extraindo a funcao do
# codigo do E01 por AST e rodando as duas sobre os mesmos casos.
JOURNAL_STATES = frozenset({"sent", "indeterminate", "expired"})
JOURNAL_ACTIONS = frozenset({"start", "stop"})
JOURNAL_IDENTITY_REQUIRED = {"executor": str, "model": str, "port": int, "unit": int}
JOURNAL_EXECUTORS = (
    "ig200_privileged", "comap_privileged", "icnt_privileged",
    "ignt_basebox_privileged", "il4_amf25_privileged",
)
JOURNAL_FUTURE_TOLERANCE_SECONDS = 300


def valid_journal_entry(key, value, now: float | None = None) -> bool:
    now = time.time() if now is None else now
    if not isinstance(key, str) or not key or not isinstance(value, dict):
        return False
    if set(value) != {"state", "action", "at", "identity"}:
        return False
    # Tipo antes do enum (Q01 rev. 18): list/dict nao sao hashable e dariam TypeError.
    if not isinstance(value["state"], str) or not isinstance(value["action"], str):
        return False
    if value["state"] not in JOURNAL_STATES or value["action"] not in JOURNAL_ACTIONS:
        return False
    at = value["at"]
    if isinstance(at, bool) or not isinstance(at, (int, float)) or not math.isfinite(at):
        return False
    if not 0 < at <= now + JOURNAL_FUTURE_TOLERANCE_SECONDS:
        return False
    identity = value["identity"]
    if not isinstance(identity, dict):
        return False
    allowed = set(JOURNAL_IDENTITY_REQUIRED) | {"host"}
    if not set(JOURNAL_IDENTITY_REQUIRED) <= set(identity) <= allowed:
        return False
    for field, kind in JOURNAL_IDENTITY_REQUIRED.items():
        if isinstance(identity[field], bool) or not isinstance(identity[field], kind):
            return False
    if "host" in identity and not isinstance(identity["host"], str):
        return False
    return identity["executor"] in JOURNAL_EXECUTORS


def _reject_json_constant(name: str):
    raise ValueError(f"{name} nao e JSON valido")


def journal_state(journal: Path, db: Path, now: float | None = None) -> tuple[str, list[str]]:
    """Classifica o diario de pendencias sem escrever nada.

    OK                  diario presente, JSON objeto e TODAS as entradas no schema/enum
                        estrito da bridge (mesma regra; pendencias validas sao listadas);
    PRIMEIRA_INSTALACAO sem diario, sem sentinela, sem registro de init e sem NENHUM
                        evento de comando no banco: unico caso para `init --confirm`;
    PERDA_SUSPEITA      sem diario, mas com sentinela, registro de init ou historico
                        de comando: NAO inicializar; seguir o procedimento de perda;
    ILEGIVEL            diario presente mas nao e JSON objeto, ou alguma entrada fora do
                        schema/enum (a bridge bloqueia TODOS os comandos): procedimento de perda.
    """
    now = time.time() if now is None else now
    facts: list[str] = []
    sentinel = journal.with_name(journal.name + ".initialized")
    con = connect_ro(db)
    try:
        init_marker = con.execute("SELECT COUNT(*) FROM audit_log WHERE action = ?", (JOURNAL_INIT_ACTION,)).fetchone()[0]
        since = int(now - JOURNAL_RECENT_HOURS * 3600)
        audit_cmd = con.execute(
            "SELECT COUNT(*), SUM(created_at >= ?) FROM audit_log WHERE substr(action, 1, 8) = 'command_'", (since,)
        ).fetchone()
        events_cmd = con.execute(
            "SELECT COUNT(*), SUM(created_at >= ?) FROM events WHERE substr(message, 1, 15) = 'Controle remoto'", (since,)
        ).fetchone()
    finally:
        con.close()
    total = int(audit_cmd[0] or 0) + int(events_cmd[0] or 0)
    recent = int(audit_cmd[1] or 0) + int(events_cmd[1] or 0)
    facts.append(f"diario {journal}: {'presente' if journal.exists() else 'AUSENTE'}")
    facts.append(f"sentinela {sentinel.name}: {'presente' if sentinel.exists() else 'ausente'}")
    facts.append(f"registro de init no audit_log: {init_marker}")
    facts.append(f"eventos de comando no banco: {total} (ultimas {JOURNAL_RECENT_HOURS} h: {recent})")
    if journal.exists():
        try:
            data = json.loads(journal.read_text(encoding="utf-8"), parse_constant=_reject_json_constant)
        except (OSError, ValueError) as exc:
            facts.append(f"leitura: {type(exc).__name__}")
            return "ILEGIVEL", facts
        if not isinstance(data, dict):
            facts.append("conteudo nao e objeto JSON")
            return "ILEGIVEL", facts
        try:
            invalid = sum(1 for key, value in data.items() if not valid_journal_entry(key, value, now))
        except Exception as exc:  # qualquer surpresa na validacao = falha fechada
            facts.append(f"validacao: {type(exc).__name__}")
            return "ILEGIVEL", facts
        if invalid:
            facts.append(f"entradas fora do schema/enum da bridge: {invalid} de {len(data)}")
            return "ILEGIVEL", facts
        facts.append(f"pendencias registradas (validas): {len(data)}")
        return "OK", facts
    if sentinel.exists() or init_marker or total:
        return "PERDA_SUSPEITA", facts
    return "PRIMEIRA_INSTALACAO", facts


def run(cmd: list[str]) -> str:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=20).stdout


def unit_file_values(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith(("#", ";", "[")) and "=" in line:
            key, _, value = line.partition("=")
            values[key.strip()] = value.strip()
    return values


def local_port(line: str) -> int | None:
    """Porta local de uma linha do ss: o primeiro campo endereco:porta. Funciona com
    ou sem a coluna State (o ss a omite quando se filtra um unico estado)."""
    for field in line.split():
        match = re.fullmatch(r"(?:\[[^\]]*\]|[^\s:]*(?::[^\s:]*)*?):(\d+)", field)
        if match and ":" in field:
            return int(match.group(1))
    return None


def listening_ports(ss_output: str) -> set[int]:
    return {p for p in map(local_port, ss_output.splitlines()) if p is not None}


def established_local_ports(ss_output: str) -> list[int]:
    return [p for p in map(local_port, ss_output.splitlines()) if p is not None]


def check(args) -> int:
    failures: list[str] = []

    def ok(msg: str) -> None:
        print(f"OK   {msg}")

    def fail(msg: str) -> None:
        print(f"ERRO {msg}")
        failures.append(msg)

    deployed = MARKER.read_text(encoding="utf-8").strip() if MARKER.is_file() else ""
    (ok if deployed.startswith(args.expected_sha) else fail)(f"release instalado {deployed[:12] or 'ausente'} (esperado {args.expected_sha[:12]})")

    show = dict(
        line.split("=", 1)
        for line in run(["systemctl", "show", UNIT, "-p", "ActiveState,SubState,MainPID,NRestarts,Restart,LimitNOFILE,Before,Type,NotifyAccess"]).splitlines()
        if "=" in line
    )
    (ok if show.get("ActiveState") == "active" and show.get("SubState") == "running" else fail)(
        f"{UNIT} {show.get('ActiveState')}/{show.get('SubState')} NRestarts={show.get('NRestarts')}"
    )
    unit_path = BASE / "infrastructure" / "systemd" / UNIT
    expected = unit_file_values(unit_path) if unit_path.is_file() else {}
    for key in ("Restart", "LimitNOFILE", "Type", "NotifyAccess"):
        if key in expected:
            (ok if show.get(key) == expected[key] else fail)(f"{key} carregado={show.get(key)} release={expected[key]}")
    if "scadacomm6.service" in expected.get("Before", ""):
        (ok if "scadacomm6.service" in show.get("Before", "") else fail)("ordem Before=scadacomm6 carregada")

    pid = show.get("MainPID", "0")
    if pid.isdigit() and int(pid) > 0:
        limits = Path(f"/proc/{pid}/limits").read_text(encoding="utf-8")
        soft = int(re.search(r"Max open files\s+(\d+)", limits).group(1))
        fds = len(os.listdir(f"/proc/{pid}/fd"))
        (ok if fds <= soft * 0.75 else fail)(f"FDs {fds} de {soft} (limite de alerta 75%)")
        if "LimitNOFILE" in expected:
            (ok if str(soft) == expected["LimitNOFILE"].split(":")[0] else fail)(f"soft NOFILE efetivo {soft}")

    ports = reverse_ports(Path(args.db))
    offset = int(os.environ.get("RC_RAPID_LOCAL_OFFSET", "10000"))
    listening = listening_ports(run(["ss", "-Hlnt"]))
    missing = [p for p in ports if p not in listening or p + offset not in listening]
    (ok if not missing else fail)(f"{len(ports)} porta(s) reverse do inventario escutando (150xx e 250xx); faltando: {missing}")

    established = run(["ss", "-Htn", "state", "established"])
    modem = {p for p in established_local_ports(established) if p in set(ports)}
    print(f"INFO modems conectados: {len(modem)} de {len(ports)} portas")
    rapid = {p - offset for p in established_local_ports(established) if p - offset in set(ports)}
    if args.require_rapid:
        lacking = sorted(modem - rapid)
        (ok if not lacking else fail)(f"sessao Rapid em cada porta com modem; faltando: {lacking}")

    if STATUS_FILE.is_file():
        age = time.time() - STATUS_FILE.stat().st_mtime
        (ok if age <= STATUS_MAX_AGE_S else fail)(f"status atualizado ha {age:.0f} s (teto {STATUS_MAX_AGE_S} s)")
    else:
        fail(f"status ausente: {STATUS_FILE}")

    journal = run(["journalctl", "-u", UNIT, "--since", f"-{args.since_min} min", "--no-pager", "-o", "cat"])
    bad = [p for p in ("Traceback", "EMFILE", "Too many open files", "Address already in use") if p in journal]
    (ok if not bad else fail)(f"journal {args.since_min} min sem {', '.join(bad) or 'erros criticos'}")

    print(f"RESULTADO {'FALHOU' if failures else 'OK'} ({len(failures)} falha(s))")
    return 1 if failures else 0


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="mode", required=True)
    c = sub.add_parser("check")
    c.add_argument("--expected-sha", required=True)
    c.add_argument("--require-rapid", action="store_true")
    c.add_argument("--db", default=str(DB_FILE))
    c.add_argument("--since-min", type=int, default=15)
    j = sub.add_parser("journal")
    j.add_argument("--journal")
    j.add_argument("--db")
    j.add_argument("--env-file", default=os.environ.get("RC_ENV_FILE", "/etc/rc-geradores.env"))
    s = sub.add_parser("schema")
    s.add_argument("--snapshot", required=True)
    s.add_argument("--db", default=str(DB_FILE))
    args = parser.parse_args(argv)
    if args.mode == "check":
        return check(args)
    if args.mode == "journal":
        default_journal, default_db = default_journal_and_db(Path(args.env_file))
        verdict, facts = journal_state(Path(args.journal or default_journal), Path(args.db or default_db))
        for fact in facts:
            print(f"  {fact}")
        print(f"DIARIO {verdict}")
        return 0 if verdict == "OK" else 1
    snap = schema_fingerprint(Path(args.snapshot))
    live = schema_fingerprint(Path(args.db))
    if snap["integrity"] != ["ok"]:
        print(f"SNAPSHOT CORROMPIDO: {'; '.join(snap['integrity'][:5])}")
        return 1
    print("SNAPSHOT INTEGRO (quick_check ok)")
    verdict, notes = compare_schema(live, snap)
    for note in notes:
        print(f"  {note}")
    print(f"ESQUEMA {verdict}")
    return 0 if verdict == "IGUAL" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
