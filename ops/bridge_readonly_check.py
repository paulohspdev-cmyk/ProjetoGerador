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
                               completo do banco vivo (IGUAL / ADITIVO / INCOMPATIVEL;
                               diferenca nao reconhecida = INCOMPATIVEL); usado no rollback

Saida 0 = ok/IGUAL, 1 = falha/ADITIVO ou INCOMPATIVEL (ver texto), 2 = erro de uso.
"""

from __future__ import annotations

import argparse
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


_QUOTES = {"'": "'", '"': '"', "`": "`", "[": "]"}
_WORD = re.compile(r"[A-Za-z0-9_$.\x80-\U0010ffff]+")
_MULTI_OPS = ("<<", ">>", "<=", ">=", "==", "!=", "<>", "||", "->>", "->")


def sql_tokens(sql: str | None) -> tuple[str, ...] | None:
    """Lexico conservador no estilo SQLite. Retorna os tokens SEM espacos ou None
    se o texto nao puder ser lido com seguranca.

    - literais e identificadores citados ('..', "..", `..`, [..], com aspas
      duplicadas como escape) viram um token exato;
    - comentarios `-- ...` (ate o fim da linha) e `/* ... */` viram um token exato:
      o fim de linha que encerra o `--` nunca e perdido;
    - palavras/numeros e operadores sao tokens; espaco so separa tokens.
    Literal ou comentario de bloco nao fechado = None (na duvida, INCOMPATIVEL).
    """
    text = sql or ""
    tokens: list[str] = []
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if ch.isspace():
            i += 1
            continue
        if text.startswith("--", i):
            end = text.find("\n", i)
            end = n if end < 0 else end
            tokens.append(text[i:end])
            i = end
            continue
        if text.startswith("/*", i):
            end = text.find("*/", i + 2)
            if end < 0:
                return None
            tokens.append(text[i:end + 2])
            i = end + 2
            continue
        close = _QUOTES.get(ch)
        if close is not None:
            j = i + 1
            while True:
                if j >= n:
                    return None
                if text[j] == close:
                    if close != "]" and j + 1 < n and text[j + 1] == close:
                        j += 2
                        continue
                    break
                j += 1
            tokens.append(text[i:j + 1])
            i = j + 1
            continue
        word = _WORD.match(text, i)
        if word:
            tokens.append(word.group(0))
            i = word.end()
            continue
        op = next((o for o in _MULTI_OPS if text.startswith(o, i)), ch)
        tokens.append(op)
        i += len(op)
    return tuple(tokens)


def same_sql(old: dict, new: dict) -> bool:
    """Igual so com SQL bruto identico ou, se ambos forem lidos com seguranca,
    com a mesma sequencia de tokens (diferenca apenas de espaco fora de literais
    e comentarios). Qualquer outra coisa conta como diferente."""
    if old["sql_raw"] == new["sql_raw"]:
        return True
    return old["tokens"] is not None and new["tokens"] is not None and old["tokens"] == new["tokens"]


def schema_fingerprint(db: Path) -> dict:
    """Esquema completo: SQL normalizado de cada objeto (tabela, indice, view,
    trigger), colunas por PRAGMA table_xinfo (tipo, NOT NULL, DEFAULT, PK, oculta),
    user_version e integridade (quick_check)."""
    con = connect_ro(db)
    try:
        objects: dict[str, dict] = {}
        for kind, name, tbl, sql in con.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%' ORDER BY type, name"
        ):
            entry = {"type": kind, "table": tbl, "sql_raw": sql or "", "tokens": sql_tokens(sql)}
            if kind == "table":
                entry["columns"] = {
                    row[1]: (row[2], row[3], row[4], row[5], row[6])
                    for row in con.execute(f"PRAGMA table_xinfo({name!r})").fetchall()
                }
            if kind == "index":
                toks = entry["tokens"]
                # Sem leitura segura do SQL, trate como unico (conservador).
                entry["unique"] = toks is None or [t.upper() for t in toks[:2]] == ["CREATE", "UNIQUE"]
            objects[f"{kind}:{name}"] = entry
        version = con.execute("PRAGMA user_version").fetchone()[0]
        integrity = [r[0] for r in con.execute("PRAGMA quick_check")]
    finally:
        con.close()
    return {"objects": objects, "user_version": version, "integrity": integrity}


# Definicao de coluna acrescentada que ainda e compativel com o codigo anterior:
# sem PK, sem UNIQUE/CHECK/REFERENCES/COLLATE/GENERATED; NOT NULL so com DEFAULT.
_RISKY_COLUMN = re.compile(r"\b(PRIMARY|UNIQUE|CHECK|REFERENCES|COLLATE|GENERATED|AS)\b", re.I)


def compare_schema(live: dict, snapshot: dict) -> tuple[str, list[str]]:
    """IGUAL, ADITIVO (so tabelas/colunas/indices comuns novos, sem mudar nada
    existente) ou INCOMPATIVEL. Diferenca nao reconhecida = INCOMPATIVEL."""
    notes: list[str] = []
    incompatible = False

    def bad(msg: str) -> None:
        nonlocal incompatible
        incompatible = True
        notes.append(f"INCOMPATIVEL: {msg}")

    if live["user_version"] != snapshot["user_version"]:
        bad(f"user_version {snapshot['user_version']} -> {live['user_version']}")
    lo, so = live["objects"], snapshot["objects"]
    for key, old in so.items():
        new = lo.get(key)
        if new is None:
            bad(f"{key} removido")
            continue
        if old["type"] != "table":
            if not same_sql(old, new):
                bad(f"{key} com definicao alterada")
            continue
        for col, desc in old["columns"].items():
            if new["columns"].get(col) != desc:
                bad(f"{key}.{col}: {desc} -> {new['columns'].get(col)}")
        added = [c for c in new["columns"] if c not in old["columns"]]
        if same_sql(old, new):
            continue
        # O ADD COLUMN do SQLite acrescenta ", <definicao>" antes do ")" final.
        ot, nt = old["tokens"], new["tokens"]
        tail = None
        if ot and nt and ot[-1] == ")" and nt[-1] == ")" and nt[: len(ot) - 1] == ot[:-1]:
            tail = nt[len(ot) - 1 : -1]
        if not added or not tail or tail[0] != "," or any(t.startswith(("--", "/*")) for t in tail):
            bad(f"{key}: SQL da tabela alterado alem de colunas acrescentadas (DEFAULT/CHECK/constraint)")
            continue
        for col in added:
            col_type, notnull, default, pk, hidden = new["columns"][col]
            if pk or hidden or (notnull and default is None):
                bad(f"{key}: coluna nova {col} exige valor ou e chave/gerada")
        if _RISKY_COLUMN.search(" ".join(tail[1:])):
            bad(f"{key}: coluna nova com constraint ({' '.join(tail[1:])})")
        elif not incompatible:
            notes.append(f"ADITIVO: {key} colunas novas {added}")
    for key in sorted(set(lo) - set(so)):
        new = lo[key]
        if new["type"] == "table":
            notes.append(f"ADITIVO: {key} nova")
        elif new["type"] == "index" and not new.get("unique"):
            notes.append(f"ADITIVO: {key} novo (nao unico)")
        else:
            bad(f"{key} novo ({'indice unico' if new['type'] == 'index' else new['type']}) altera o comportamento de escrita")
    if incompatible:
        return "INCOMPATIVEL", notes
    return ("ADITIVO" if notes else "IGUAL"), notes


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
        for line in run(["systemctl", "show", UNIT, "-p", "ActiveState,SubState,MainPID,NRestarts,Restart,LimitNOFILE,Before"]).splitlines()
        if "=" in line
    )
    (ok if show.get("ActiveState") == "active" and show.get("SubState") == "running" else fail)(
        f"{UNIT} {show.get('ActiveState')}/{show.get('SubState')} NRestarts={show.get('NRestarts')}"
    )
    unit_path = BASE / "infrastructure" / "systemd" / UNIT
    expected = unit_file_values(unit_path) if unit_path.is_file() else {}
    for key in ("Restart", "LimitNOFILE"):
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
    s = sub.add_parser("schema")
    s.add_argument("--snapshot", required=True)
    s.add_argument("--db", default=str(DB_FILE))
    args = parser.parse_args(argv)
    if args.mode == "check":
        return check(args)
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
