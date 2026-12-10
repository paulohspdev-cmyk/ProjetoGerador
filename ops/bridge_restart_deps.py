#!/usr/bin/env python3
"""Decide se um release precisa reiniciar a bridge (RCG-07 FAB-0091, achado E01 N10).

O conjunto de arquivos que exige restart e DERIVADO, nao uma lista fixa:

1. le a unit `infrastructure/systemd/rc-geradores-bridge.service` e extrai o modulo
   do ExecStart (`python -m app.<modulo>`);
2. percorre por AST o grafo de imports internos do pacote `backend/app`
   (`from . import x`, `from .x import y`, `from app import x`, `from app.x import y`,
   `import app.x`), incluindo `app/__init__.py`;
3. soma os dados que os modulos do grafo leem em tempo de execucao (DATA_DEPS,
   declarados por modulo; so entram se o modulo estiver no grafo) e os artefatos
   de runtime fora do Python (RUNTIME_FILES: a propria unit, requirements e Rapid).

O grafo e calculado na revisao ANTERIOR e na NOVA e unido: adicionar, alterar ou
remover uma dependencia em qualquer lado reinicia a bridge.

A lista de alterados deve vir de `git diff --name-only --no-renames`: um rename
aparece como remocao (caminho antigo, presente no grafo da revisao anterior) mais
adicao, e reinicia a bridge. Com deteccao de rename o git so emitiria o caminho novo.

Uso no deploy (le as revisoes pelo git, sem checkout):
    bridge_restart_deps.py --repo BASE --old PREV_HEAD --new COMMIT --changed-from-stdin
Saida: 0 = reiniciar (imprime os arquivos que motivam), 1 = preservar a bridge,
2 = erro (o deploy deve tratar como reiniciar).
Uso de diagnostico: --root DIR --list (arvore de arquivos local).
"""

from __future__ import annotations

import argparse
import ast
import re
import shlex
import subprocess
import sys
from pathlib import PurePosixPath

UNIT_PATH = "infrastructure/systemd/rc-geradores-bridge.service"
APP_DIR = "backend/app"
# Dados lidos em tempo de execucao por modulo do grafo (nao derivaveis de import).
DATA_DEPS = {
    "controller_library": ("controllers/catalog/", "controllers/schema/", "controllers/production/", "controllers/lab/"),
}
# Artefatos de runtime fora do grafo Python. A unit vem primeiro: ela define o ExecStart.
RUNTIME_FILES = (
    UNIT_PATH,
    "backend/requirements.txt",
    "rapid/",
    "ops/configure_rapid_network.sh",
)


class Tree:
    """Leitura de arquivos de uma revisao git ou de um diretorio."""

    def __init__(self, repo: str | None = None, rev: str | None = None, root: str | None = None):
        self.repo, self.rev, self.root = repo, rev, root

    def read(self, path: str) -> str | None:
        if self.root is not None:
            from pathlib import Path

            target = Path(self.root, path)
            return target.read_text(encoding="utf-8") if target.is_file() else None
        result = subprocess.run(
            ["git", "-c", f"safe.directory={self.repo}", "-C", self.repo, "show", f"{self.rev}:{path}"],
            capture_output=True,
        )
        if result.returncode != 0:
            return None
        return result.stdout.decode("utf-8")


def entry_module(tree: Tree) -> str:
    unit = tree.read(UNIT_PATH)
    if unit is None:
        raise RuntimeError(f"{UNIT_PATH} ausente")
    for line in unit.splitlines():
        line = line.strip()
        if line.startswith("ExecStart="):
            argv = shlex.split(line.split("=", 1)[1].lstrip("-@+!:"))
            if "-m" in argv:
                module = argv[argv.index("-m") + 1]
                if module.startswith("app."):
                    return module.split(".", 2)[1]
            raise RuntimeError(f"ExecStart sem 'python -m app.<modulo>': {line}")
    raise RuntimeError("unit da bridge sem ExecStart")


def module_file(tree: Tree, name: str) -> str | None:
    for candidate in (f"{APP_DIR}/{name}.py", f"{APP_DIR}/{name}/__init__.py"):
        if tree.read(candidate) is not None:
            return candidate
    return None


def imported_modules(source: str, path: str) -> tuple[set[str], set[str]]:
    """Retorna (modulos obrigatorios, nomes que podem ser modulo ou simbolo do pacote).

    `from .x import y`, `from app.x import y` e `import app.x` exigem o modulo x.
    `from . import n` / `from app import n` aceitam n como submodulo OU como nome
    definido em app/__init__.py; qualquer outra coisa e dependencia ausente.
    """
    required: set[str] = set()
    package_names: set[str] = set()
    for node in ast.walk(ast.parse(source, filename=path)):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if node.level == 1 or (node.level == 0 and (module == "app" or module.startswith("app."))):
                rel = module[len("app"):].lstrip(".") if node.level == 0 else module
                if rel:
                    required.add(rel.split(".")[0])
                else:
                    package_names.update(alias.name.split(".")[0] for alias in node.names)
            elif node.level > 1:
                raise RuntimeError(f"import relativo acima do pacote app em {path}")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("app."):
                    required.add(alias.name.split(".")[1])
    return required, package_names


def package_defines(tree: "Tree", name: str) -> bool:
    source = tree.read(f"{APP_DIR}/__init__.py")
    if not source:
        return False
    for node in ast.parse(source).body:
        targets: list[str] = []
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            targets = [node.name]
        elif isinstance(node, ast.Assign):
            targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
        elif isinstance(node, (ast.AnnAssign, ast.AugAssign)) and isinstance(node.target, ast.Name):
            targets = [node.target.id]
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            targets = [(a.asname or a.name).split(".")[0] for a in node.names]
        if name in targets:
            return True
    return False


def dependency_files(tree: Tree) -> tuple[set[str], set[str]]:
    """Retorna (arquivos exatos, prefixos de diretorio) que exigem restart.

    Dependencia obrigatoria ausente na revisao e erro (o deploy reinicia por
    falha segura), nunca um arquivo a menos no conjunto.
    """
    files: set[str] = {f"{APP_DIR}/__init__.py"} if tree.read(f"{APP_DIR}/__init__.py") is not None else set()
    prefixes: set[str] = set()
    entry = entry_module(tree)
    pending: list[tuple[str, bool, str]] = [(entry, True, UNIT_PATH)]
    seen: set[str] = set()
    while pending:
        name, required, origin = pending.pop()
        if name in seen:
            continue
        path = module_file(tree, name)
        if path is None:
            if required:
                raise RuntimeError(f"dependencia obrigatoria ausente: app.{name} (importada por {origin})")
            if not package_defines(tree, name):
                raise RuntimeError(f"'{name}' importado de app por {origin} nao e modulo nem nome do pacote")
            continue  # simbolo definido em app/__init__.py (ja esta no conjunto)
        seen.add(name)
        files.add(path)
        required_mods, package_names = imported_modules(tree.read(path) or "", path)
        pending.extend((mod, True, path) for mod in required_mods)
        pending.extend((mod, False, path) for mod in package_names)
        for dep in DATA_DEPS.get(name, ()):
            (prefixes if dep.endswith("/") else files).add(dep)
    for item in RUNTIME_FILES:
        (prefixes if item.endswith("/") else files).add(item)
    return files, prefixes


def matches(changed: list[str], files: set[str], prefixes: set[str]) -> list[str]:
    hits = []
    for raw in changed:
        path = str(PurePosixPath(raw.strip().replace("\\", "/")))
        if not raw.strip():
            continue
        if path in files or any(path.startswith(prefix) for prefix in prefixes):
            hits.append(path)
    return hits


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--repo")
    parser.add_argument("--old")
    parser.add_argument("--new")
    parser.add_argument("--root", action="append", default=[])
    parser.add_argument("--changed-from-stdin", action="store_true")
    parser.add_argument("--list", action="store_true")
    args = parser.parse_args(argv)

    trees = [Tree(root=root) for root in args.root]
    if args.repo:
        trees += [Tree(repo=args.repo, rev=rev) for rev in (args.old, args.new) if rev]
    if not trees:
        parser.error("informe --repo com --old/--new ou --root")

    files: set[str] = set()
    prefixes: set[str] = set()
    for tree in trees:
        tree_files, tree_prefixes = dependency_files(tree)
        files |= tree_files
        prefixes |= tree_prefixes

    if args.list:
        for item in sorted(files) + sorted(p + "**" for p in prefixes):
            print(item)
        return 0
    if not args.changed_from_stdin:
        parser.error("use --changed-from-stdin ou --list")
    hits = matches(sys.stdin.read().splitlines(), files, prefixes)
    for hit in hits:
        print(hit)
    return 0 if hits else 1


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except SystemExit:
        raise
    except Exception as exc:  # fail-safe: o deploy reinicia a bridge
        print(f"bridge_restart_deps: erro: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(2)
