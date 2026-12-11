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
        self._dirs: dict[str, set[str]] = {}

    def listdir(self, directory: str) -> set[str]:
        """Nomes (arquivos e diretorios) dentro de `directory` na revisao."""
        if directory not in self._dirs:
            if self.root is not None:
                import os

                target = os.path.join(self.root, directory)
                self._dirs[directory] = set(os.listdir(target)) if os.path.isdir(target) else set()
            else:
                result = subprocess.run(
                    ["git", "-c", f"safe.directory={self.repo}", "-C", self.repo, "ls-tree", "--name-only",
                     f"{self.rev}", f"{directory}/"],
                    capture_output=True,
                )
                if result.returncode != 0:
                    raise RuntimeError(f"git ls-tree falhou em {self.rev}:{directory}")
                names = result.stdout.decode("utf-8").splitlines()
                self._dirs[directory] = {name.rsplit("/", 1)[-1] for name in names}
        return self._dirs[directory]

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
    # `python -m` poe o WorkingDirectory em sys.path[0]: e ali que `app` e resolvido.
    workdirs = [l.split("=", 1)[1].strip() for l in unit.splitlines() if l.strip().startswith("WorkingDirectory=")]
    if not workdirs or workdirs[-1].rstrip("/").rsplit("/", 1)[-1] != APP_DIR.rsplit("/", 1)[0]:
        raise RuntimeError(f"WorkingDirectory da unit {workdirs[-1:]} nao aponta para {APP_DIR.rsplit('/', 1)[0]}/")
    for line in unit.splitlines():
        line = line.strip()
        if line.startswith("ExecStart="):
            argv = shlex.split(line.split("=", 1)[1].lstrip("-@+!:"))
            if "-m" in argv:
                module = argv[argv.index("-m") + 1]
                if module.startswith("app."):
                    return module[len("app."):]
            raise RuntimeError(f"ExecStart sem 'python -m app.<modulo>': {line}")
    raise RuntimeError("unit da bridge sem ExecStart")


# Modulos sao nomes pontuados relativos ao pacote `app`: "" e o proprio pacote
# (app/__init__.py), "bridge" e app.bridge, "sub.mod" e app.sub.mod.


# Sufixos que o FileFinder do Python tambem carregaria para o mesmo nome. A ordem
# real e: pacote (diretorio com __init__) > extensao (.so/.pyd) > .py > .pyc.
_OTHER_SUFFIX = re.compile(r"\.(?:[A-Za-z0-9_.-]+\.)?(?:so|pyd)$|\.pyc$|\.pyw$")


def module_file(tree: Tree, name: str) -> tuple[str, bool] | None:
    """Arquivo que o Python carregaria para app.<name> e se e pacote.

    Resolve pelo caminho real, na mesma precedencia do import. Layout ambiguo
    (pacote e modulo homonimos) ou variante nao analisavel (extensao/bytecode)
    e erro: o deploy reinicia a bridge em vez de adivinhar.
    """
    parts = ["app", *name.split(".")] if name else ["app"]
    parent = "/".join([APP_DIR.rsplit("/", 1)[0], *parts[:-1]])
    leaf = parts[-1]
    entries = tree.listdir(parent)
    is_package = leaf in entries and tree.read(f"{parent}/{leaf}/__init__.py") is not None
    if leaf in entries and not is_package:
        inner = tree.listdir(f"{parent}/{leaf}")
        if any(n.startswith("__init__.") for n in inner):
            raise RuntimeError(f"{parent}/{leaf}/ com __init__ nao analisavel: {sorted(n for n in inner if n.startswith('__init__.'))}")
    module_py = f"{leaf}.py" in entries
    others = sorted(n for n in entries if n.startswith(leaf + ".") and n != f"{leaf}.py" and _OTHER_SUFFIX.search(n[len(leaf):]))
    if others:
        raise RuntimeError(f"{join('app', name) or 'app'}: variante nao analisavel {others} em {parent}/")
    if is_package and module_py:
        raise RuntimeError(f"{join('app', name) or 'app'} ambiguo: {parent}/{leaf}/__init__.py e {parent}/{leaf}.py")
    if is_package:
        return f"{parent}/{leaf}/__init__.py", True
    if module_py:
        return f"{parent}/{leaf}.py", False
    return None


def join(*parts: str) -> str:
    return ".".join(part for part in parts if part)


def ancestors(name: str) -> list[str]:
    """Pacotes que o Python importa antes de `name`: "", "a", "a.b" para "a.b.c"."""
    parts = name.split(".") if name else []
    return [".".join(parts[:i]) for i in range(len(parts))]


def imports_of(source: str, path: str, module: str, is_package: bool) -> list[tuple[str, str | None]]:
    """Lista (alvo, nome): alvo e um modulo obrigatorio; nome, quando presente, e
    `from alvo import nome`, que pode ser submodulo alvo.nome ou simbolo do pacote."""
    package = module if is_package else module.rpartition(".")[0]
    found: list[tuple[str, str | None]] = []
    for node in ast.walk(ast.parse(source, filename=path)):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if node.level == 0:
                if mod != "app" and not mod.startswith("app."):
                    continue
                target = mod[len("app"):].lstrip(".")
            else:
                parts = package.split(".") if package else []
                if node.level - 1 > len(parts):
                    raise RuntimeError(f"import relativo acima do pacote app em {path}")
                target = join(".".join(parts[: len(parts) - (node.level - 1)]), mod)
            found.append((target, None))
            found.extend((target, alias.name) for alias in node.names if alias.name != "*")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "app" or alias.name.startswith("app."):
                    found.append((alias.name[len("app"):].lstrip("."), None))
    return found


def package_defines(tree: Tree, package: str, name: str) -> bool:
    located = module_file(tree, package)
    source = tree.read(located[0]) if located else None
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

    Percorre o ExecStart, cada pacote ancestral (os __init__.py e os imports DELES)
    e todos os imports internos. Dependencia obrigatoria ausente e erro (o deploy
    reinicia por falha segura), nunca um arquivo a menos no conjunto.
    """
    files: set[str] = set()
    prefixes: set[str] = set()
    pending: list[tuple[str, str]] = [(entry_module(tree), UNIT_PATH)]
    seen: set[str] = set()
    while pending:
        name, origin = pending.pop()
        if name in seen:
            continue
        located = module_file(tree, name)
        if located is None:
            raise RuntimeError(f"dependencia obrigatoria ausente: {join('app', name)} (importada por {origin})")
        seen.add(name)
        path, is_package = located
        files.add(path)
        pending.extend((pkg, path) for pkg in ancestors(name))
        for target, symbol in imports_of(tree.read(path) or "", path, name, is_package):
            if symbol is None:
                pending.append((target, path))
                continue
            sub = join(target, symbol)
            target_file = module_file(tree, target)
            if module_file(tree, sub) is not None:
                pending.append((sub, path))
            elif target_file is not None and target_file[1] and not package_defines(tree, target, symbol):
                raise RuntimeError(f"'{symbol}' importado de {join('app', target)} por {path} nao e modulo nem nome do pacote")
            # alvo modulo comum: o simbolo e atributo dele (o modulo ja esta na fila)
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
