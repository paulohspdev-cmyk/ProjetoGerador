"""Verificacao somente leitura do runbook da bridge (RCG-07 FAB-0091, Q01 rev. 02).

O vm-smoke inicializa o banco e cria sessao; o runbook precisa de uma checagem que
nao escreva. Aqui: SQLite so com mode=ro (o arquivo nao muda), sem importar app.*,
inventario de portas vindo do banco e comparacao de esquema para o rollback.
"""

from __future__ import annotations

import ast
import os
import hashlib
import importlib.util
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "ops" / "bridge_readonly_check.py"
RUNBOOK = ROOT / "docs" / "technical" / "BRIDGE_RUNBOOK.md"

spec = importlib.util.spec_from_file_location("bridge_readonly_check", SCRIPT)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)

# 1. Nunca escreve: toda conexao SQLite usa mode=ro; nada de app.* (init_db/migracao).
tree = ast.parse(SCRIPT.read_text(encoding="utf-8"))
for node in ast.walk(tree):
    if isinstance(node, (ast.Import, ast.ImportFrom)):
        names = [a.name for a in node.names] + [getattr(node, "module", None) or ""]
        assert not any(n == "app" or n.startswith("app.") for n in names), "verificacao somente leitura importa app.*"
    if isinstance(node, ast.Call) and getattr(node.func, "attr", "") == "connect":
        text = ast.unparse(node)
        assert "mode=ro" in text and "uri=True" in text, f"conexao SQLite sem mode=ro: {text}"
for word in ("INSERT", "UPDATE ", "DELETE ", "CREATE ", "ALTER ", "DROP ", "init_db", "create_session"):
    assert word not in SCRIPT.read_text(encoding="utf-8"), f"verificacao somente leitura contem {word.strip()}"


def make_db(path: Path, extra: str = "") -> None:
    con = sqlite3.connect(path)
    con.executescript(
        "PRAGMA journal_mode=WAL;"
        "CREATE TABLE generators (id TEXT PRIMARY KEY, transport TEXT NOT NULL DEFAULT 'reverse_tcp',"
        " listen_port INTEGER NOT NULL DEFAULT 0, enabled INTEGER NOT NULL DEFAULT 1);"
        "CREATE INDEX ix_port ON generators(listen_port);"
        "INSERT INTO generators VALUES ('a','reverse_tcp',15001,1),('b','reverse_tcp',15001,1),"
        "('c','reverse_tcp',15030,1),('d','reverse_tcp',15002,0),('e','modbus_tcp',15003,1),('f','reverse_tcp',0,1);"
        + extra
    )
    con.commit()
    con.close()


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


with tempfile.TemporaryDirectory(prefix="rc-ro-") as tmp:
    base = Path(tmp)
    live = base / "live.db"
    make_db(live)
    before = digest(live)
    # 2. Inventario: so reverse_tcp habilitado com porta > 0, sem repetir.
    assert mod.reverse_ports(live) == [15001, 15030]
    assert digest(live) == before, "leitura alterou o banco"
    # Banco ausente nunca e criado.
    try:
        mod.reverse_ports(base / "nao-existe.db")
        raise AssertionError("banco ausente deveria falhar")
    except SystemExit:
        pass
    assert not (base / "nao-existe.db").exists()

    # 3. Esquema para o rollback (decisao M01 apos Q01 rev. 08): IGUAL so com SQL
    # bruto byte a byte identico + xinfo + user_version; o resto e INCOMPATIVEL.
    snap = base / "snap.db"
    make_db(snap)
    assert mod.compare_schema(mod.schema_fingerprint(live), mod.schema_fingerprint(snap))[0] == "IGUAL"
    added = base / "added.db"
    make_db(added, "ALTER TABLE generators ADD COLUMN note TEXT; ALTER TABLE generators ADD COLUMN n INTEGER NOT NULL DEFAULT 0;"
                   "CREATE TABLE audit (id INTEGER); CREATE INDEX ix_note ON generators(note);")
    verdict, notes = mod.compare_schema(mod.schema_fingerprint(added), mod.schema_fingerprint(snap))
    # Ate colunas/tabelas/indices so acrescentados restauram o snapshot (sem ADITIVO).
    assert verdict == "INCOMPATIVEL" and any("table:generators" in n for n in notes) and any("table:audit novo" in n for n in notes), notes

    def variant(name: str, ddl: str, version: int = 0) -> Path:
        path = base / f"{name}.db"
        con = sqlite3.connect(path)
        con.executescript(ddl + "CREATE INDEX ix_port ON generators(listen_port);" + f"PRAGMA user_version={version};")
        con.close()
        return path

    STD = ("CREATE TABLE generators (id TEXT PRIMARY KEY, transport TEXT NOT NULL DEFAULT 'reverse_tcp',"
           " listen_port INTEGER NOT NULL DEFAULT 0, enabled INTEGER NOT NULL DEFAULT 1);")
    assert mod.compare_schema(mod.schema_fingerprint(variant("std", STD)), mod.schema_fingerprint(snap))[0] == "IGUAL"
    incompatible_cases = {
        # Q01 rev. 04: mesma coluna, DEFAULT diferente / CHECK novo.
        "default": STD.replace("DEFAULT 'reverse_tcp'", "DEFAULT 'modbus_tcp'"),
        "check": STD.replace("enabled INTEGER NOT NULL DEFAULT 1", "enabled INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0,1))"),
        "check de tabela": STD.replace("DEFAULT 1)", "DEFAULT 1, CHECK (listen_port >= 0))"),
        "tipo": STD.replace("listen_port INTEGER", "listen_port TEXT"),
        "coluna removida": STD.replace(", enabled INTEGER NOT NULL DEFAULT 1", ""),
        "unique novo": STD.replace("listen_port INTEGER NOT NULL DEFAULT 0", "listen_port INTEGER NOT NULL DEFAULT 0 UNIQUE"),
        "trigger novo": STD + "CREATE TRIGGER t AFTER INSERT ON generators BEGIN SELECT 1; END;",
        "indice unico novo": STD + "CREATE UNIQUE INDEX ux ON generators(listen_port);",
        "coluna nova com CHECK": STD.replace("DEFAULT 1)", "DEFAULT 1, x INTEGER CHECK (x > 0))"),
        "coluna nova NOT NULL sem DEFAULT": STD.replace("DEFAULT 1)", "DEFAULT 1, x INTEGER NOT NULL)"),
    }
    for label, ddl in incompatible_cases.items():
        verdict, notes = mod.compare_schema(mod.schema_fingerprint(variant(label.replace(" ", "_"), ddl)), mod.schema_fingerprint(snap))
        assert verdict == "INCOMPATIVEL", (label, verdict, notes)
    # Q01 rev. 06: espacos DENTRO de literais/identificadores citados sao significativos.
    one = variant("lit1", STD.replace("DEFAULT 1)", "DEFAULT 1, CHECK (transport <> 'a b'))"))
    two = variant("lit2", STD.replace("DEFAULT 1)", "DEFAULT 1, CHECK (transport <> 'a  b'))"))
    assert mod.compare_schema(mod.schema_fingerprint(two), mod.schema_fingerprint(one))[0] == "INCOMPATIVEL"
    q1 = variant("q1", STD.replace("DEFAULT 'reverse_tcp'", "DEFAULT 'it''s  x'"))
    q2 = variant("q2", STD.replace("DEFAULT 'reverse_tcp'", "DEFAULT 'it''s x'"))
    assert mod.compare_schema(mod.schema_fingerprint(q2), mod.schema_fingerprint(q1))[0] == "INCOMPATIVEL"
    # Espacos FORA de literais continuam irrelevantes.
    # Espaco diferente, mesmo fora de literais, ja e diferenca de bytes.
    spaced = variant("spaced", STD.replace(", ", ",\n      ").replace("(id", "(  id"))
    assert mod.compare_schema(mod.schema_fingerprint(spaced), mod.schema_fingerprint(snap))[0] == "INCOMPATIVEL"
    # Q01 rev. 07 (caso reproduzido): o fim de linha encerra o comentario `--`.
    # Mesmo texto com a quebra trocada por espaco muda o resultado da view (4 x 6).
    def view_db(name: str, body: str) -> Path:
        path = base / f"{name}.db"
        con = sqlite3.connect(path)
        con.executescript(STD + f"CREATE INDEX ix_port ON generators(listen_port); CREATE VIEW v AS {body};")
        value = con.execute("SELECT * FROM v").fetchone()[0]
        con.close()
        return path, value

    four, v4 = view_db("view4", "SELECT 6 -- nota\n - 2 AS x")
    six, v6 = view_db("view6", "SELECT 6 -- nota - 2 AS x")
    assert (v4, v6) == (4, 6), (v4, v6)
    verdict, notes = mod.compare_schema(mod.schema_fingerprint(six), mod.schema_fingerprint(four))
    assert verdict == "INCOMPATIVEL" and any("view:v" in n for n in notes), (verdict, notes)
    # Mesma view com espacos diferentes: bytes diferentes = INCOMPATIVEL (conservador).
    four_b, v4b = view_db("view4b", "SELECT   6   -- nota\n\n   -   2   AS   x")
    assert v4b == 4
    assert mod.compare_schema(mod.schema_fingerprint(four_b), mod.schema_fingerprint(four))[0] == "INCOMPATIVEL"
    # Mesma view byte a byte = IGUAL.
    four_d, _ = view_db("view4d", "SELECT 6 -- nota\n - 2 AS x")
    assert mod.compare_schema(mod.schema_fingerprint(four_d), mod.schema_fingerprint(four))[0] == "IGUAL"
    # Espaco DENTRO do comentario conta (conservador).
    four_c, _ = view_db("view4c", "SELECT 6 -- nota  \n - 2 AS x")
    assert mod.compare_schema(mod.schema_fingerprint(four_c), mod.schema_fingerprint(four))[0] == "INCOMPATIVEL"
    blk1, _ = view_db("blk1", "SELECT 6 /* a */ - 2 AS x")
    blk2, _ = view_db("blk2", "SELECT 6 /* a  */ - 2 AS x")
    assert mod.compare_schema(mod.schema_fingerprint(blk2), mod.schema_fingerprint(blk1))[0] == "INCOMPATIVEL"

    # Q01 rev. 08: U+00A0 (NBSP) nao e espaco descartavel: x e NBSP+x sao colunas diferentes.
    nb1 = variant("nb1", STD.replace("DEFAULT 1)", "DEFAULT 1, CHECK (transport <> 'x'))"))
    nb2 = variant("nb2", STD.replace("DEFAULT 1)", "DEFAULT 1, CHECK (transport <> '\u00a0x'))"))
    assert mod.compare_schema(mod.schema_fingerprint(nb2), mod.schema_fingerprint(nb1))[0] == "INCOMPATIVEL"
    nb3 = variant("nb3", STD.replace("enabled INTEGER", "\u00a0enabled INTEGER"))
    assert mod.compare_schema(mod.schema_fingerprint(nb3), mod.schema_fingerprint(snap))[0] == "INCOMPATIVEL"
    # Caso Q01: coluna x x coluna NBSP+x (o SQLite le NBSP como parte do nome).
    cx = variant("cx", STD.replace("DEFAULT 1)", "DEFAULT 1, x INTEGER)"))
    cnx = variant("cnx", STD.replace("DEFAULT 1)", "DEFAULT 1,\u00a0x INTEGER)"))
    assert mod.compare_schema(mod.schema_fingerprint(cnx), mod.schema_fingerprint(cx))[0] == "INCOMPATIVEL"
    # Caso que o lexico de d888389 dava IGUAL: o CHECK aponta para a coluna "NBSP+x"
    # (o SQLite le NBSP como parte do identificador), nao para x.
    def raw_db(name: str, ddl: str) -> Path:
        path = base / f"{abs(hash(name))}.db"
        con = sqlite3.connect(path)
        try:
            con.executescript(ddl)
        finally:
            con.close()
        return path

    ck1 = raw_db("ck1", 'CREATE TABLE t (x INTEGER, "\u00a0x" INTEGER, CHECK (x >= 0));')
    ck2 = raw_db("ck2", 'CREATE TABLE t (x INTEGER, "\u00a0x" INTEGER, CHECK (\u00a0x >= 0));')
    con = sqlite3.connect(ck2)
    con.execute('INSERT INTO t VALUES (-1, 0)')  # passa: o CHECK de ck2 olha "NBSP+x"
    con.commit()
    con.close()
    con = sqlite3.connect(ck1)
    try:
        con.execute('INSERT INTO t VALUES (-1, 0)')
        raise AssertionError("CHECK de ck1 deveria barrar x = -1")
    except sqlite3.IntegrityError:
        pass
    finally:
        con.close()
    assert mod.compare_schema(mod.schema_fingerprint(ck2), mod.schema_fingerprint(ck1))[0] == "INCOMPATIVEL"
    # Q01 rev. 09 (caso reproduzido): view valida chamada sqliteX (o `_` do LIKE e
    # coringa) devolvendo 6 e 4 tem de dar INCOMPATIVEL.
    sx6 = raw_db("sx6", "CREATE VIEW sqliteX AS SELECT 6 AS v;")
    sx4 = raw_db("sx4", "CREATE VIEW sqliteX AS SELECT 4 AS v;")
    for path, expected in ((sx6, 6), (sx4, 4)):
        con = sqlite3.connect(path)
        assert con.execute("SELECT v FROM sqliteX").fetchone()[0] == expected
        con.close()
    assert mod.compare_schema(mod.schema_fingerprint(sx4), mod.schema_fingerprint(sx6))[0] == "INCOMPATIVEL"
    r = subprocess.run([sys.executable, str(SCRIPT), "schema", "--snapshot", str(sx6), "--db", str(sx4)], capture_output=True, text=True)
    assert r.returncode == 1 and "ESQUEMA INCOMPATIVEL" in r.stdout and "view:sqliteX" in r.stdout, r
    # Outros nomes que um filtro por prefixo pegaria: todos comparados.
    # (o SQLite reserva sqlite_* para si; estes nomes sao validos e casam com LIKE 'sqlite_%')
    for name in ("sqlitex", "sqlite-x", "SQLITEz", "sqlite%y"):
        a1 = raw_db(f"n1{name}", f'CREATE TABLE "{name}" (a INTEGER);')
        a2 = raw_db(f"n2{name}", f'CREATE TABLE "{name}" (a TEXT);')
        assert mod.compare_schema(mod.schema_fingerprint(a2), mod.schema_fingerprint(a1))[0] == "INCOMPATIVEL", name
    # Objetos internos tambem entram (sqlite_sequence via AUTOINCREMENT; autoindex).
    ai1 = raw_db("ai1", "CREATE TABLE t (id INTEGER PRIMARY KEY AUTOINCREMENT, u TEXT UNIQUE);")
    ai2 = raw_db("ai2", "CREATE TABLE t (id INTEGER PRIMARY KEY AUTOINCREMENT, u TEXT UNIQUE);")
    fp = mod.schema_fingerprint(ai1)
    assert "table:sqlite_sequence" in fp["objects"] and any(k.startswith("index:sqlite_autoindex_") for k in fp["objects"]), fp["objects"].keys()
    assert mod.compare_schema(mod.schema_fingerprint(ai2), fp)[0] == "IGUAL"
    ai3 = raw_db("ai3", "CREATE TABLE t (id INTEGER PRIMARY KEY AUTOINCREMENT, u TEXT);")
    assert mod.compare_schema(mod.schema_fingerprint(ai3), fp)[0] == "INCOMPATIVEL"
    # Nome com aspas e barra invertida: xinfo lido pelo nome SQL correto.
    odd = 'a"b\\c\'d'
    q1 = raw_db("q1", f'CREATE TABLE {mod.quote_ident(odd)} (a INTEGER, b TEXT);')
    q2 = raw_db("q2", f'CREATE TABLE {mod.quote_ident(odd)} (a INTEGER, b TEXT);')
    fq = mod.schema_fingerprint(q1)
    assert len(fq["objects"][f"table:{odd}"]["columns"]) == 2, fq
    assert mod.compare_schema(mod.schema_fingerprint(q2), fq)[0] == "IGUAL"
    src = SCRIPT.read_text(encoding="utf-8")
    import re as _re
    assert not _re.search(r"FROM\s+sqlite_master\s+WHERE", src, _re.I), "consulta ao sqlite_master com filtro"
    assert "!r})" not in src, "repr() do Python usado como citacao SQL"
    # Nada de normalizacao/lexico no comparador.
    for gone in ("sql_tokens", "same_sql", "norm_sql"):
        assert not hasattr(mod, gone), f"{gone} ainda existe: o esquema deve ser comparado pelo SQL bruto"
    changed_index = variant("ix", STD)
    con = sqlite3.connect(changed_index)
    con.executescript("DROP INDEX ix_port; CREATE INDEX ix_port ON generators(listen_port, enabled);")
    con.close()
    assert mod.compare_schema(mod.schema_fingerprint(changed_index), mod.schema_fingerprint(snap))[0] == "INCOMPATIVEL"
    versioned = variant("ver", STD, version=7)
    assert mod.compare_schema(mod.schema_fingerprint(versioned), mod.schema_fingerprint(snap))[0] == "INCOMPATIVEL"
    changed = base / "changed.db"
    con = sqlite3.connect(changed)
    con.executescript("CREATE TABLE generators (id TEXT PRIMARY KEY, transport TEXT, listen_port TEXT, enabled INTEGER);")
    con.close()
    verdict, notes = mod.compare_schema(mod.schema_fingerprint(changed), mod.schema_fingerprint(snap))
    assert verdict == "INCOMPATIVEL" and any("table:generators" in n for n in notes), notes
    # CLI do modo schema e codigos de saida.
    cli = lambda db: subprocess.run([sys.executable, str(SCRIPT), "schema", "--snapshot", str(snap), "--db", str(db)],
                                    capture_output=True, text=True)
    r = cli(live)
    assert r.returncode == 0 and "ESQUEMA IGUAL" in r.stdout and "SNAPSHOT INTEGRO" in r.stdout, r
    r = cli(added)
    assert r.returncode == 1 and "ESQUEMA INCOMPATIVEL" in r.stdout, r
    r = cli(changed)
    assert r.returncode == 1 and "ESQUEMA INCOMPATIVEL" in r.stdout, r
    assert digest(live) == before and digest(snap) == digest(snap)

# 3d. Diario de pendencias de comando (E01): 1a instalacao x perda, somente leitura.
with tempfile.TemporaryDirectory(prefix="rc-journal-") as tmp:
    base = Path(tmp)
    dbj = base / "j.db"
    con = sqlite3.connect(dbj)
    con.executescript(
        "CREATE TABLE audit_log (id INTEGER PRIMARY KEY, created_at INTEGER NOT NULL, actor TEXT, action TEXT NOT NULL);"
        "CREATE TABLE events (id INTEGER PRIMARY KEY, message TEXT NOT NULL, created_at INTEGER NOT NULL);"
    )
    con.close()
    journal = base / "command-state.json"
    sentinel = base / "command-state.json.initialized"
    NOW_J = 1_800_000_000

    def state() -> str:
        before = digest(dbj)
        verdict, facts = mod.journal_state(journal, dbj, now=NOW_J)
        assert digest(dbj) == before, "journal alterou o banco"
        return verdict

    def sql(stmt: str) -> None:
        c = sqlite3.connect(dbj)
        c.execute(stmt)
        c.commit()
        c.close()

    assert state() == "PRIMEIRA_INSTALACAO"
    journal.write_text("{}", encoding="utf-8")
    assert state() == "OK"
    for broken in ("[]", "{", "NaN", '{"a": NaN}'):
        journal.write_text(broken, encoding="utf-8")
        assert state() == "ILEGIVEL", broken
    journal.unlink()
    sentinel.write_text("", encoding="utf-8")
    assert state() == "PERDA_SUSPEITA", "sentinela sem diario"
    sentinel.unlink()
    sql(f"INSERT INTO audit_log (created_at, actor, action) VALUES ({NOW_J - 10 * 86400}, 'cli', 'command_state_journal_initialized')")
    assert state() == "PERDA_SUSPEITA", "registro de init sem diario"
    sql("DELETE FROM audit_log")
    # Historico de comando ANTIGO (fora das 72 h) ainda impede tratar como 1a instalacao.
    sql(f"INSERT INTO events (message, created_at) VALUES ('Controle remoto: start G-1', {NOW_J - 30 * 86400})")
    assert state() == "PERDA_SUSPEITA", "historico de comando sem diario"
    sql("DELETE FROM events")
    sql(f"INSERT INTO audit_log (created_at, actor, action) VALUES ({NOW_J - 3600}, 'api', 'command_start')")
    assert state() == "PERDA_SUSPEITA"
    sql("DELETE FROM audit_log")
    assert state() == "PRIMEIRA_INSTALACAO"
    r = subprocess.run([sys.executable, str(SCRIPT), "journal", "--journal", str(journal), "--db", str(dbj)],
                       capture_output=True, text=True)
    assert r.returncode == 1 and "DIARIO PRIMEIRA_INSTALACAO" in r.stdout, r
    journal.write_text("{}", encoding="utf-8")
    r = subprocess.run([sys.executable, str(SCRIPT), "journal", "--journal", str(journal), "--db", str(dbj)],
                       capture_output=True, text=True)
    assert r.returncode == 0 and "DIARIO OK" in r.stdout, r

# 3e. Schema/enum estritos do diario = os MESMOS 10 desvios do teste do E01
# (backend/tests/bridge_command_states.py, caso 17): todos ILEGIVEL, arquivo intacto.
import json as _json
import math as _math
import time as _time

NOW_S = _time.time()
IDENT = {"executor": "ig200_privileged", "model": "ig200", "port": 15001, "unit": 1}
GOOD = {"state": "indeterminate", "action": "start", "at": int(NOW_S), "identity": IDENT}
DEVIATIONS = {
    "estado desconhecido": {**GOOD, "state": "resolved"},
    "estado confirmed": {**GOOD, "state": "confirmed"},
    "acao invalida": {**GOOD, "action": "test"},
    "carimbo NaN": {**GOOD, "at": float("nan")},
    "carimbo futuro": {**GOOD, "at": NOW_S + 86400},
    "carimbo bool": {**GOOD, "at": True},
    "campo extra": {**GOOD, "extra": 1},
    "sem identidade": {k: v for k, v in GOOD.items() if k != "identity"},
    "identidade com unit texto": {**GOOD, "identity": {**IDENT, "unit": "1"}},
    "executor desconhecido": {**GOOD, "identity": {**IDENT, "executor": "x"}},
}
assert len(DEVIATIONS) == 10
EXTRA_CASES = {
    "valido com host": {**GOOD, "identity": {**IDENT, "host": "10.0.0.1"}},
    "host nao texto": {**GOOD, "identity": {**IDENT, "host": 1}},
    "port bool": {**GOOD, "identity": {**IDENT, "port": True}},
    "identidade extra": {**GOOD, "identity": {**IDENT, "x": 1}},
    "at zero": {**GOOD, "at": 0},
    "at Infinity": {**GOOD, "at": float("inf")},
    "at texto": {**GOOD, "at": "1"},
    "entrada nao objeto": [],
    "estado sent stop": {**GOOD, "state": "sent", "action": "stop"},
    "estado expired": {**GOOD, "state": "expired"},
    # Q01 rev. 18: tipos nao hashable no enum = invalido, nunca TypeError.
    "estado lista": {**GOOD, "state": ["sent"]},
    "estado objeto": {**GOOD, "state": {"sent": 1}},
    "acao lista": {**GOOD, "action": ["start"]},
    "acao objeto": {**GOOD, "action": {}},
    "estado nulo": {**GOOD, "state": None},
}
with tempfile.TemporaryDirectory(prefix="rc-journal-schema-") as tmp:
    base = Path(tmp)
    dbs = base / "s.db"
    con = sqlite3.connect(dbs)
    con.executescript(
        "CREATE TABLE audit_log (id INTEGER PRIMARY KEY, created_at INTEGER NOT NULL, actor TEXT, action TEXT NOT NULL);"
        "CREATE TABLE events (id INTEGER PRIMARY KEY, message TEXT NOT NULL, created_at INTEGER NOT NULL);"
    )
    con.close()
    jf = base / "command-state.json"
    for label, entry in DEVIATIONS.items():
        content = _json.dumps({"G-1": entry}, allow_nan=True)
        jf.write_text(content, encoding="utf-8")
        verdict, _ = mod.journal_state(jf, dbs, now=NOW_S)
        assert verdict == "ILEGIVEL", (label, verdict)
        assert jf.read_text(encoding="utf-8") == content, label
    # uma entrada ruim entre validas tambem = ILEGIVEL (a bridge bloqueia todos)
    jf.write_text(_json.dumps({"G-1": GOOD, "G-2": {**GOOD, "state": "resolved"}}), encoding="utf-8")
    assert mod.journal_state(jf, dbs, now=NOW_S)[0] == "ILEGIVEL"
    for label in ("estado lista", "estado objeto", "acao lista", "acao objeto", "estado nulo"):
        jf.write_text(_json.dumps({"G-1": EXTRA_CASES[label]}), encoding="utf-8")
        assert mod.journal_state(jf, dbs, now=NOW_S)[0] == "ILEGIVEL", label
    jf.write_text(_json.dumps({"": GOOD}), encoding="utf-8")
    assert mod.journal_state(jf, dbs, now=NOW_S)[0] == "ILEGIVEL", "chave vazia"
    jf.write_text(_json.dumps({"G-1": GOOD, "G-2": EXTRA_CASES["valido com host"]}), encoding="utf-8")
    assert mod.journal_state(jf, dbs, now=NOW_S)[0] == "OK"

# Paridade com o validador do E01, extraido por AST do codigo (sem importar o app).
# Fonte (Q01 rev. 18): RC_E01_BRIDGE_SOURCE, ou o modulo de backend/app que define
# _valid_command_entry na propria arvore integrada. Sem fonte = FALHA (exit != 0):
# esta branch entra junto ou depois de fix/rcg07-comandos-estados-bridge.
def locate_e01_source() -> Path | None:
    if os.environ.get("RC_E01_BRIDGE_SOURCE"):
        return Path(os.environ["RC_E01_BRIDGE_SOURCE"])
    for candidate in sorted((ROOT / "backend" / "app").rglob("*.py")):
        tree = ast.parse(candidate.read_text(encoding="utf-8"))
        if any(isinstance(n, ast.FunctionDef) and n.name == "_valid_command_entry" for n in tree.body):
            return candidate
    return None


E01_SOURCE = locate_e01_source()
assert E01_SOURCE is not None, (
    "paridade com o validador do E01 NAO verificavel: _valid_command_entry ausente em backend/app "
    "(integrar fix/rcg07-comandos-estados-bridge ou definir RC_E01_BRIDGE_SOURCE)"
)
e01_tree = ast.parse(E01_SOURCE.read_text(encoding="utf-8"))


def extract_closure(tree: ast.Module, root: str) -> tuple[list[ast.stmt], set[str]]:
    """Extrai `root` e TUDO de nivel de modulo que ele referencia, transitivamente
    (funcoes, classes e atribuicoes), na ordem do arquivo (Q01 rev. 19: sem lista fixa).
    Devolve tambem os nomes livres que nao sao definidos no modulo (imports/builtins)."""
    defs: dict[str, ast.stmt] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defs[node.name] = node
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    defs[target.id] = node
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            defs[node.target.id] = node
    assert root in defs, f"{root} ausente em {E01_SOURCE}"
    wanted: set[str] = set()
    external: set[str] = set()
    pending = [root]
    while pending:
        name = pending.pop()
        if name in wanted:
            continue
        wanted.add(name)
        for sub in ast.walk(defs[name]):
            if isinstance(sub, ast.Name) and isinstance(sub.ctx, ast.Load):
                if sub.id in defs:
                    pending.append(sub.id)
                else:
                    external.add(sub.id)
    nodes = []
    for node in tree.body:
        if any(defs.get(n) is node for n in wanted) and node not in nodes:
            nodes.append(node)
    return nodes, external


import builtins as _builtins
import symtable as _symtable

PROVIDED = {"math": _math, "time": _time}


def unresolved_names(nodes: list[ast.stmt], provided: dict) -> list[str]:
    """Nomes que o codigo extraido usa e que NAO resolvem (Q01 rev. 20).

    Escopo lexico real do Python (stdlib symtable), por escopo: em cada funcao/classe,
    os simbolos is_global() so resolvem se definidos no nivel de modulo do conjunto
    extraido, em `provided` (math/time) ou em builtins; is_free() so resolvem se um
    escopo de funcao ENVOLVENTE os define localmente. Uma variavel local de uma funcao
    nunca resolve a referencia global de outra.
    """
    source = ast.unparse(ast.Module(body=nodes, type_ignores=[]))
    top = _symtable.symtable(source, "<extraido>", "exec")
    module_defined = {
        sym.get_name() for sym in top.get_symbols()
        if sym.is_assigned() or sym.is_imported() or sym.is_namespace()
    }

    def ok_global(name: str) -> bool:
        return name in module_defined or name in provided or hasattr(_builtins, name)

    missing: set[str] = set()
    for sym in top.get_symbols():  # referencias no proprio nivel de modulo
        if sym.is_referenced() and not ok_global(sym.get_name()):
            missing.add(sym.get_name())

    def walk(table, enclosing_function_locals: list[set[str]]) -> None:
        for sym in table.get_symbols():
            name = sym.get_name()
            if sym.is_global() and sym.is_referenced() and not ok_global(name):
                missing.add(name)
            if sym.is_free() and not any(name in scope for scope in enclosing_function_locals):
                missing.add(name)
        own_locals = {s.get_name() for s in table.get_symbols() if s.is_local()}
        next_scopes = enclosing_function_locals + ([own_locals] if table.get_type() == "function" else [])
        for child in table.get_children():
            walk(child, next_scopes)

    for child in top.get_children():
        walk(child, [])
    return sorted(missing)


# Contraprova EXATA do Q01 (rev. 20): um helper com dependencia faltando (db) e OUTRO
# helper com atribuicao local do mesmo nome. A uniao de locais escondia o `db`.
Q01_REV20 = ast.parse(
    "def _valid_command_entry(key, value):\n"
    "    return _helper_missing(key) and _helper_local(value)\n"
    "def _helper_missing(key):\n"
    "    return db.ok(key)\n"
    "def _helper_local(value):\n"
    "    db = 1\n"
    "    return value == db\n"
)
_nodes, _ = extract_closure(Q01_REV20, "_valid_command_entry")
assert unresolved_names(_nodes, PROVIDED) == ["db"], unresolved_names(_nodes, PROVIDED)
# Complementos: global declarado e closure real resolvem certo; closure sem envolvente nao existe.
_ok = ast.parse(
    "LIMIT = 3\n"
    "def _valid_command_entry(key, value):\n"
    "    n = len(key)\n"
    "    def inner():\n"
    "        return n < LIMIT and math.isfinite(time.time())\n"
    "    return inner()\n"
)
_nodes, _ = extract_closure(_ok, "_valid_command_entry")
assert unresolved_names(_nodes, PROVIDED) == [], unresolved_names(_nodes, PROVIDED)
_bad_global = ast.parse(
    "def _valid_command_entry(key, value):\n"
    "    global cache\n"
    "    cache = None\n"
    "    return other_missing(key)\n"
)
_nodes, _ = extract_closure(_bad_global, "_valid_command_entry")
assert unresolved_names(_nodes, PROVIDED) == ["other_missing"], unresolved_names(_nodes, PROVIDED)
_bad_module_level = ast.parse("X = missing_at_module()\ndef _valid_command_entry(key, value):\n    return X\n")
_nodes, _ = extract_closure(_bad_module_level, "_valid_command_entry")
assert unresolved_names(_nodes, PROVIDED) == ["missing_at_module"], unresolved_names(_nodes, PROVIDED)

picked, _external = extract_closure(e01_tree, "_valid_command_entry")
unresolved = unresolved_names(picked, PROVIDED)
# Nome sem resolucao seria NameError engolido pelo try/except do E01 -> falso "invalido".
assert not unresolved, f"validador do E01 depende de nomes nao extraiveis: {unresolved}"
found = {getattr(n, "name", None) or (n.targets[0].id if isinstance(n, ast.Assign) else n.target.id) for n in picked}
for const in ("UNRESOLVED_COMMAND_STATES", "COMMAND_STATE_ACTIONS", "COMMAND_IDENTITY_REQUIRED",
              "COMMAND_STATE_FUTURE_TOLERANCE_SECONDS"):
    assert const in found, f"constante {const} nao alcancada a partir de _valid_command_entry"
if True:
    ns = dict(PROVIDED)
    exec(compile(ast.Module(body=picked, type_ignores=[]), str(E01_SOURCE), "exec"), ns)
    e01_valid = ns["_valid_command_entry"]
    # Sanidade: o caso valido TEM de ser aceito pelo E01. Extracao incompleta (NameError
    # engolido pelo try/except do E01) daria False em tudo e uma paridade falsa.
    assert e01_valid("G-1", GOOD) is True, "validador do E01 extraido recusa o caso valido: extracao incompleta"
    assert e01_valid("G-1", {**GOOD, "identity": {**IDENT, "host": "h"}}) is True
    assert set(ns["UNRESOLVED_COMMAND_STATES"]) == set(mod.JOURNAL_STATES)
    assert set(ns["COMMAND_STATE_ACTIONS"]) == set(mod.JOURNAL_ACTIONS)
    assert ns["COMMAND_IDENTITY_REQUIRED"] == mod.JOURNAL_IDENTITY_REQUIRED
    assert ns["COMMAND_STATE_FUTURE_TOLERANCE_SECONDS"] == mod.JOURNAL_FUTURE_TOLERANCE_SECONDS
    cases = {"valido": GOOD, **DEVIATIONS, **EXTRA_CASES}
    e01_type_errors: list[str] = []
    for label, entry in cases.items():
        for key in ("G-1", "", 7):
            mine = mod.valid_journal_entry(key, entry, _time.time())
            try:
                theirs = e01_valid(key, entry)
            except TypeError:
                # validador do E01 (ate f23602e) levanta TypeError em state/action nao
                # hashable; para o diario isso e recusa. Reportado ao M01 (setor do E01).
                theirs = False
                e01_type_errors.append(label)
            assert mine == theirs, (label, key, mine, theirs)
    # o conjunto de executores tambem e o mesmo: cada um aceito/recusado igual
    for executor in (*mod.JOURNAL_EXECUTORS, "x", "IG200_PRIVILEGED"):
        entry = {**GOOD, "identity": {**IDENT, "executor": executor}}
        assert mod.valid_journal_entry("G", entry) == e01_valid("G", entry), executor
    # Contraprova (Q01 rev. 19): so _valid_command_entry, sem os helpers, tem de ser detectado.
    helpers = sorted(n.name for n in picked if isinstance(n, ast.FunctionDef) and n.name != "_valid_command_entry")
    if helpers:
        ns_bad = dict(PROVIDED)
        exec(compile(ast.Module(body=[
            n for n in picked if not (isinstance(n, ast.FunctionDef) and n.name in helpers)
        ], type_ignores=[]), "contraprova", "exec"), ns_bad)
        assert ns_bad["_valid_command_entry"]("G-1", GOOD) is not True, "contraprova: extracao parcial nao detectada"
    print(f"Paridade com o validador do E01 ({E01_SOURCE.name}; helpers extraidos: {helpers or 'nenhum'}): {len(cases) * 3} casos iguais"
          + (f"; E01 levanta TypeError em: {sorted(set(e01_type_errors))}" if e01_type_errors else ""))

# Caminhos vindos do EnvironmentFile (so as 3 chaves de caminho; segredos ignorados).
with tempfile.TemporaryDirectory(prefix="rc-envp-") as tmp:
    envf = Path(tmp, "rc.env")
    envf.write_text("RC_SECRET_TOKEN=nao-pode-aparecer\nexport RC_DATA_DIR='/srv/rc'\nRC_DB_FILE=/srv/rc/x.db\n# RC_COMMAND_STATE_FILE=/x\n", encoding="utf-8")
    saved = {k: os.environ.pop(k, None) for k in mod.PATH_KEYS}
    try:
        paths = mod.env_paths(envf)
        assert paths == {"RC_DATA_DIR": "/srv/rc", "RC_DB_FILE": "/srv/rc/x.db"}, paths
        j, d = mod.default_journal_and_db(envf)
        assert j.as_posix() == "/srv/rc/command-state.json" and d.as_posix() == "/srv/rc/x.db", (j, d)
    finally:
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v

# O runbook traz a 1a instalacao e a perda do diario.
rb = " ".join(RUNBOOK.read_text(encoding="utf-8").replace("\\\n", " ").split())
for needed in ("command-state init --confirm", "--force-after-loss", "bridge_readonly_check.py journal",
               "PRIMEIRA_INSTALACAO", "PERDA_SUSPEITA", "nunca em upgrade"):
    assert needed in rb, f"runbook sem: {needed}"

# 4. Parse do ss (portas vindas do inventario, nao de faixas fixas).
ss_listen = ("LISTEN 0      4096   0.0.0.0:15001   0.0.0.0:*\nLISTEN 0  4096  127.0.0.1:25001  0.0.0.0:*\n"
             "LISTEN 0 4096 [::]:22 [::]:*\n0 4096 [::ffff:10.0.0.1]:15030 [::]:*\n")
assert mod.listening_ports(ss_listen) == {15001, 25001, 22, 15030}, mod.listening_ports(ss_listen)
ss_est = "0 0 10.10.10.130:15001 100.64.1.2:40000\n0 0 127.0.0.1:25001 127.0.0.1:51000\n0 0 127.0.0.1:51000 127.0.0.1:25001\n"
assert mod.established_local_ports(ss_est) == [15001, 25001, 51000]

# 5. O runbook nao rotula o vm-smoke como somente leitura e trata o esquema no rollback.
runbook = RUNBOOK.read_text(encoding="utf-8")
flat = " ".join(runbook.replace("\\\n", " ").split())
assert "bridge_readonly_check.py check --expected-sha" in flat
assert "bridge_readonly_check.py schema --snapshot" in flat
assert "15099" not in runbook and "25099" not in runbook, "faixa fixa de portas no runbook"
assert "ESCREVE" in runbook, "runbook deve marcar o vm-smoke como etapa que escreve"

print("RC Geradores bridge readonly check: OK")
