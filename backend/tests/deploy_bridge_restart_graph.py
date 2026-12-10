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
          "[Service]\nExecStart=/opt/x/.venv/bin/python -m app.entry\n")
    write("backend/app/__init__.py", "")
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
          "[Service]\nExecStart=/opt/x/.venv/bin/python -m app.unrelated\n")
    assert "backend/app/entry.py" not in listed("--root", tmp)

    # 3. Modo git: dependencia removida no release novo ainda reinicia (uniao old+new).
    if shutil.which("git"):
        git = ["git", "-C", tmp, "-c", "user.name=t", "-c", "user.email=t@t"]
        write("infrastructure/systemd/rc-geradores-bridge.service",
              "[Service]\nExecStart=/opt/x/.venv/bin/python -m app.entry\n")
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
        # revisao inexistente: erro (2) e o deploy trata como reiniciar
        bad = run("--repo", tmp, "--old", "deadbeef", "--new", new, "--changed-from-stdin", stdin="x\n")
        assert bad.returncode == 2, bad

# 4. O deploy usa o analisador e nao a regex fixa; erro = restart (falha segura).
deploy = DEPLOY.read_text(encoding="utf-8")
assert "bridge_restart_deps.py" in deploy
assert "backend/app/(bridge|bridge_runtime|config" not in deploy, "regex fixa antiga voltou ao deploy"
assert "BRIDGE_DEPS_RC == 1" in deploy and "FALHA SEGURA" in deploy
preserve_block = deploy.split("BRIDGE_DEPS_RC == 1", 1)[1].split("elif", 1)[0]
assert "BRIDGE_RESTART_NEEDED=0" in preserve_block, "so o codigo 1 pode preservar a bridge"
assert deploy.count("BRIDGE_RESTART_NEEDED=0") == 1

print("RC Geradores deploy bridge restart graph: OK")
