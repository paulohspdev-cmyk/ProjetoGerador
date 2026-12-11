"""Regressao RCG-07 FAB-0091 (achado E01 N10): restart da bridge no deploy.

A regra antiga era uma regex fixa e omitia bridge_runtime_port_override.py (o
proprio ExecStart), binding_store, ig4_prod, ignt_basebox, il4_amf25 e icnt.
Agora o conjunto e derivado do grafo de imports (ops/bridge_restart_deps.py).
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "ops" / "bridge_restart_deps.py"
DEPLOY = ROOT / "ops" / "deploy_release_v2.sh"


def run(*args: str, stdin: str = "") -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPT), *args], input=stdin, capture_output=True, text=True)


def listed(*args: str) -> set[str]:
    result = run(*args, "--list")
    assert result.returncode == 0, result.stderr
    return set(result.stdout.split())


def decide(changed: list[str], *args: str) -> tuple[int, list[str]]:
    result = run(*args, "--changed-from-stdin", stdin="\n".join(changed) + "\n")
    assert result.returncode in (0, 1), f"rc={result.returncode} {result.stderr}"
    return result.returncode, result.stdout.split()


# 1. Repositorio real: o grafo inclui o ExecStart e todas as dependencias que a regex omitia.
deps = listed("--root", str(ROOT))
for required in (
    "backend/app/bridge_runtime_port_override.py",  # ExecStart (N10)
    "backend/app/bridge_runtime.py",
    "backend/app/bridge.py",
    "backend/app/binding_store.py",
    "backend/app/ig4_prod.py",
    "backend/app/ignt_basebox.py",
    "backend/app/il4_amf25.py",
    "backend/app/icnt.py",
    "backend/app/traffic_store.py",
    "backend/app/db.py",
    "infrastructure/systemd/rc-geradores-bridge.service",
    "backend/requirements.txt",
    "controllers/production/**",
):
    assert required in deps, f"dependencia da bridge fora do grafo: {required}"
for unrelated in ("backend/app/main.py", "frontend/src/main.tsx", "docs/ARCHITECTURE.md"):
    assert unrelated not in deps, f"{unrelated} nao deveria reiniciar a bridge"

rc, hits = decide(["backend/app/bridge_runtime_port_override.py"], "--root", str(ROOT))
assert rc == 0 and hits == ["backend/app/bridge_runtime_port_override.py"], "override nao reinicia a bridge (N10)"
rc, _ = decide(["backend/app/main.py", "frontend/src/main.tsx", "docs/x.md"], "--root", str(ROOT))
assert rc == 1, "release so de API/frontend/docs deve preservar a bridge"
rc, _ = decide(["controllers/production/comap/ig4-200/manifest.json"], "--root", str(ROOT))
assert rc == 0, "pack lido pela bridge em runtime deve reiniciar"

# 2. Arvore sintetica: o grafo segue o ExecStart e todas as formas de import.
with tempfile.TemporaryDirectory(prefix="rc-bridge-deps-") as tmp:
    base = Path(tmp)

    def write(path: str, text: str) -> None:
        target = base / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    write("infrastructure/systemd/rc-geradores-bridge.service",
          "[Service]\nWorkingDirectory=/opt/x/backend\nExecStart=/opt/x/.venv/bin/python -m app.entry\n")
    write("backend/app/__init__.py", "CONST = 1\n")
    write("backend/app/entry.py", "from . import alpha\nfrom .beta import B\nimport app.gamma\nfrom app import delta, CONST\n")
    write("backend/app/alpha.py", "from app.epsilon import E\n")
    for name in ("beta", "gamma", "delta", "epsilon", "unrelated"):
        write(f"backend/app/{name}.py", "B = E = 1\n")
    synthetic = listed("--root", tmp)
    for name in ("entry", "alpha", "beta", "gamma", "delta", "epsilon", "__init__"):
        assert f"backend/app/{name}.py" in synthetic, f"import de {name} nao seguido"
    assert "backend/app/unrelated.py" not in synthetic

    # O ExecStart manda: trocar o modulo de entrada muda o grafo.
    write("infrastructure/systemd/rc-geradores-bridge.service",
          "[Service]\nWorkingDirectory=/opt/x/backend\nExecStart=/opt/x/.venv/bin/python -m app.unrelated\n")
    assert "backend/app/entry.py" not in listed("--root", tmp)

    # 3. Modo git: dependencia removida no release novo ainda reinicia (uniao old+new).
    if shutil.which("git"):
        git = ["git", "-C", tmp, "-c", "user.name=t", "-c", "user.email=t@t"]
        write("infrastructure/systemd/rc-geradores-bridge.service",
              "[Service]\nWorkingDirectory=/opt/x/backend\nExecStart=/opt/x/.venv/bin/python -m app.entry\n")
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "add", "-A"], check=True)
        subprocess.run([*git, "commit", "-qm", "old"], check=True)
        old = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        write("backend/app/entry.py", "from . import alpha\n")  # remove beta/gamma/delta do grafo
        write("backend/app/gamma.py", "B = 2\n")
        subprocess.run([*git, "commit", "-qam", "new"], check=True)
        new = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        rc, hits = decide(["backend/app/gamma.py"], "--repo", tmp, "--old", old, "--new", new)
        assert rc == 0 and hits == ["backend/app/gamma.py"], "dependencia removida no release deve reiniciar"
        rc, _ = decide(["backend/app/unrelated.py"], "--repo", tmp, "--old", old, "--new", new)
        assert rc == 1
        # Rename de dependencia (Q01 FAB-0092): com --no-renames, como no deploy, o
        # caminho antigo aparece e esta no grafo da revisao anterior -> reiniciar.
        # O import antigo e mantido de proposito (candidato incompleto): a revisao
        # nova fica com dependencia obrigatoria ausente, o que tambem e erro -> reinicia.
        subprocess.run([*git, "mv", "backend/app/epsilon.py", "backend/app/epsilon2.py"], check=True)
        subprocess.run([*git, "commit", "-qm", "rename"], check=True)
        renamed = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        with_renames = subprocess.run([*git, "diff", "--name-only", new, renamed], capture_output=True, text=True, check=True).stdout
        assert with_renames.split() == ["backend/app/epsilon2.py"], with_renames  # o que a regra anterior via
        no_renames = subprocess.run([*git, "diff", "--name-only", "--no-renames", new, renamed], capture_output=True, text=True, check=True).stdout
        result = run("--repo", tmp, "--old", new, "--new", renamed, "--changed-from-stdin", stdin=no_renames)
        assert result.returncode == 2 and "obrigatoria ausente" in result.stderr, result
        # Rename completo (import atualizado): o caminho antigo ainda dispara o restart.
        write("backend/app/alpha.py", "from app.epsilon2 import E\n")
        subprocess.run([*git, "commit", "-qam", "import novo"], check=True)
        fixed = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        no_renames = subprocess.run([*git, "diff", "--name-only", "--no-renames", new, fixed], capture_output=True, text=True, check=True).stdout
        rc, hits = decide(no_renames.split(), "--repo", tmp, "--old", new, "--new", fixed)
        assert rc == 0 and "backend/app/epsilon.py" in hits and "backend/app/epsilon2.py" in hits, hits
        # So o caminho novo (deteccao de rename) tambem reinicia, pois epsilon2 esta no grafo novo.
        rc, _ = decide(["backend/app/epsilon2.py"], "--repo", tmp, "--old", new, "--new", fixed)
        assert rc == 0
        # Delete de dependencia sem ajustar o import: erro -> reiniciar.
        subprocess.run([*git, "rm", "-q", "backend/app/delta.py"], check=True)
        write("backend/app/entry.py", "from . import alpha\nfrom app import delta\n")
        subprocess.run([*git, "commit", "-qam", "delete"], check=True)
        deleted = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        bad = run("--repo", tmp, "--old", fixed, "--new", deleted, "--changed-from-stdin", stdin="backend/app/delta.py\n")
        assert bad.returncode == 2 and "nao e modulo nem nome do pacote" in bad.stderr, bad
        # revisao inexistente: erro (2) e o deploy trata como reiniciar
        bad = run("--repo", tmp, "--old", "deadbeef", "--new", new, "--changed-from-stdin", stdin="x\n")
        assert bad.returncode == 2, bad

# 3b. Q01 revisao 02: imports feitos por app/__init__.py (reexportacao) e por
# __init__ de subpacotes entram no grafo; relativo em subpacote resolve no subpacote.
with tempfile.TemporaryDirectory(prefix="rc-bridge-deps-init-") as tmp:
    base = Path(tmp)

    def put(path: str, text: str) -> None:
        target = base / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    put("infrastructure/systemd/rc-geradores-bridge.service", "[Service]\nWorkingDirectory=/opt/x/backend\nExecStart=/x/python -m app.entry\n")
    put("backend/app/__init__.py", "from .helper import VALUE\n")
    put("backend/app/entry.py", "from app import VALUE\nfrom .sub.mod import X\n")
    put("backend/app/helper.py", "from . import deep\nVALUE = 1\n")
    put("backend/app/deep.py", "D = 1\n")
    put("backend/app/sub/__init__.py", "from . import subinit_dep\n")
    put("backend/app/sub/subinit_dep.py", "S = 1\n")
    put("backend/app/sub/mod.py", "from . import sibling\nfrom .. import outside\nX = 1\n")
    put("backend/app/sub/sibling.py", "Y = 1\n")
    put("backend/app/outside.py", "Z = 1\n")
    put("backend/app/sub/unused.py", "U = 1\n")
    put("backend/app/sibling.py", "# mesmo nome no pacote raiz: nao e dependencia\n")
    graph = listed("--root", tmp)
    for needed in ("__init__.py", "helper.py", "deep.py", "sub/__init__.py", "sub/subinit_dep.py",
                   "sub/mod.py", "sub/sibling.py", "outside.py"):
        assert f"backend/app/{needed}" in graph, f"{needed} fora do grafo (import via __init__/subpacote)"
    assert "backend/app/sub/unused.py" not in graph and "backend/app/sibling.py" not in graph, graph
    rc, hits = decide(["backend/app/helper.py"], "--root", tmp)
    assert rc == 0 and hits == ["backend/app/helper.py"], "reexportacao em app/__init__.py preservou a bridge"
    rc, _ = decide(["backend/app/deep.py"], "--root", tmp)
    assert rc == 0, "import transitivo do __init__ preservou a bridge"
    (base / "backend/app/helper.py").unlink()
    gone = run("--root", tmp, "--changed-from-stdin", stdin="backend/app/helper.py\n")
    assert gone.returncode == 2 and "obrigatoria ausente" in gone.stderr, gone

# 3c. Q01 revisao 04: resolucao pelo caminho real, como o import do Python.
with tempfile.TemporaryDirectory(prefix="rc-bridge-deps-homonimo-") as tmp:
    base = Path(tmp)

    def put(path: str, text: str) -> None:
        target = base / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    unit = "[Service]\nWorkingDirectory=/opt/x/backend\nExecStart=/x/python -m app.entry\n"
    put("infrastructure/systemd/rc-geradores-bridge.service", unit)
    put("backend/app/__init__.py", "")
    put("backend/app/entry.py", "from . import dep\n")
    put("backend/app/dep/__init__.py", "from .helper import VALUE\n")
    put("backend/app/dep/helper.py", "VALUE = 1\n")
    # O Python carrega o PACOTE (o analisador segue o mesmo caminho real).
    loaded = subprocess.run([sys.executable, "-c", "import app.dep as d; print(d.__file__)"],
                            cwd=base / "backend", capture_output=True, text=True, check=True).stdout
    assert loaded.strip().endswith("__init__.py"), loaded
    graph = listed("--root", tmp)
    assert "backend/app/dep/__init__.py" in graph and "backend/app/dep/helper.py" in graph, graph
    rc, hits = decide(["backend/app/dep/helper.py"], "--root", tmp)
    assert rc == 0 and hits == ["backend/app/dep/helper.py"], "helper do pacote carregado preservou a bridge"
    # Homonimo (pacote + modulo): ambiguo -> erro -> o deploy reinicia.
    put("backend/app/dep.py", "VALUE = 2\n")
    amb = run("--root", tmp, "--changed-from-stdin", stdin="backend/app/dep/helper.py\n")
    assert amb.returncode == 2 and "ambiguo" in amb.stderr, amb
    (base / "backend/app/dep.py").unlink()
    # Variantes que o import carregaria e o AST nao le: erro.
    for variant in ("dep.cpython-312-x86_64-linux-gnu.so", "dep.pyd", "entry.pyc"):
        put(f"backend/app/{variant}", "")
        bad = run("--root", tmp, "--changed-from-stdin", stdin="x\n")
        assert bad.returncode == 2 and "nao analisavel" in bad.stderr, (variant, bad)
        (base / f"backend/app/{variant}").unlink()
    # `app` homonimo no diretorio de trabalho (backend/app.py) tambem e ambiguo.
    put("backend/app.py", "")
    amb = run("--root", tmp, "--changed-from-stdin", stdin="x\n")
    assert amb.returncode == 2 and "ambiguo" in amb.stderr, amb
    (base / "backend/app.py").unlink()
    # sys.path vem do WorkingDirectory da unit: diretorio diferente = erro.
    put("infrastructure/systemd/rc-geradores-bridge.service", unit.replace("/opt/x/backend", "/opt/x"))
    bad = run("--root", tmp, "--changed-from-stdin", stdin="x\n")
    assert bad.returncode == 2 and "WorkingDirectory" in bad.stderr, bad
    put("infrastructure/systemd/rc-geradores-bridge.service", unit)
    # Modo git (ls-tree) resolve igual ao modo diretorio.
    if shutil.which("git"):
        git = ["git", "-C", tmp, "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "add", "-A"], check=True)
        subprocess.run([*git, "commit", "-qm", "pkg"], check=True)
        rev1 = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        put("backend/app/dep/helper.py", "VALUE = 3\n")
        subprocess.run([*git, "commit", "-qam", "helper"], check=True)
        rev2 = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        rc, hits = decide(["backend/app/dep/helper.py"], "--repo", tmp, "--old", rev1, "--new", rev2)
        assert rc == 0 and hits == ["backend/app/dep/helper.py"], hits
        put("backend/app/dep.py", "VALUE = 2\n")
        subprocess.run([*git, "add", "-A"], check=True)
        subprocess.run([*git, "commit", "-qm", "homonimo"], check=True)
        rev3 = subprocess.run([*git, "rev-parse", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        amb = run("--repo", tmp, "--old", rev2, "--new", rev3, "--changed-from-stdin", stdin="backend/app/dep.py\n")
        assert amb.returncode == 2 and "ambiguo" in amb.stderr, amb

# 4. O deploy usa o analisador e nao a regex fixa; erro = restart (falha segura).
deploy = DEPLOY.read_text(encoding="utf-8")
assert "bridge_restart_deps.py" in deploy
assert "diff --name-only --no-renames" in deploy, "sem --no-renames o caminho antigo de um rename some da lista"
assert "backend/app/(bridge|bridge_runtime|config" not in deploy, "regex fixa antiga voltou ao deploy"
assert "BRIDGE_DEPS_RC == 1" in deploy and "FALHA SEGURA" in deploy
preserve_block = deploy.split("BRIDGE_DEPS_RC == 1", 1)[1].split("elif", 1)[0]
assert "BRIDGE_RESTART_NEEDED=0" in preserve_block, "so o codigo 1 pode preservar a bridge"
assert deploy.count("BRIDGE_RESTART_NEEDED=0") == 1

print("RC Geradores deploy bridge restart graph: OK")

# FAB-0109 M11: restore_backup.py religa o que parou se uma parada falhar (processo separado).
import subprocess as _fab0109_subprocess  # noqa: E402
import sys as _fab0109_sys  # noqa: E402
from pathlib import Path as _Fab0109Path  # noqa: E402

_fab0109 = _fab0109_subprocess.run(
    [_fab0109_sys.executable, str(_Fab0109Path(__file__).resolve().parent / "restore_stop_rollback.py")],
    cwd=_Fab0109Path(__file__).resolve().parents[1], stdout=_fab0109_subprocess.PIPE,
    stderr=_fab0109_subprocess.STDOUT, text=True, timeout=300, check=False,
)
assert _fab0109.returncode == 0, _fab0109.stdout
print("Restore religa o que parou (FAB-0109 M11): OK")
