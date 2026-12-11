#!/usr/bin/env python3
"""Pre-condicao de uma instancia rc-geradores-bridge@<grupo> (RCG-07 FAB-0091, Setor 6).

Chamado pelo ExecCondition do template. Saida 0 = pode subir; 1 = NAO sobe (o
systemd pula a partida e registra o motivo no journal, sem laco de restart).

Recusa quando:
- o codigo instalado nao declara a capacidade (atribuicao real de modulo
  `BRIDGE_PORT_GROUP_CONTRACT = <int >= 1>` em backend/app, lida por AST; comentario
  ou texto nao contam);
- RC_BRIDGE_PORT_GROUP do ambiente da instancia esta vazio ou invalido;
- o grupo se sobrepoe ao de outra instancia em /etc/rc-geradores/bridge-*.env;
- RC_BRIDGE_CONTROL=1 em mais de uma instancia;
- a unit unica rc-geradores-bridge.service esta ativa (as portas sao dela; a
  migracao para instancias exige para-la antes, em janela). Sem systemctl = recusa.
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

CAPABILITY = "BRIDGE_PORT_GROUP_CONTRACT"
SINGLE_UNIT = "rc-geradores-bridge.service"
RANGE_RE = re.compile(r"^(\d{1,5})(?:-(\d{1,5}))?$")
INSTANCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")


class Refused(Exception):
    pass


def parse_group(text: str) -> set[int]:
    text = (text or "").strip()
    if not text:
        raise Refused("RC_BRIDGE_PORT_GROUP vazio: uma instancia serviria todas as portas")
    ports: set[int] = set()
    for item in text.split(","):
        match = RANGE_RE.match(item.strip())
        if not match:
            raise Refused(f"RC_BRIDGE_PORT_GROUP invalido: {item.strip()!r}")
        first = int(match.group(1))
        last = int(match.group(2) or first)
        if not (1 <= first <= last <= 65535):
            raise Refused(f"RC_BRIDGE_PORT_GROUP faixa invalida: {item.strip()!r}")
        chunk = set(range(first, last + 1))
        if ports & chunk:
            raise Refused(f"RC_BRIDGE_PORT_GROUP com portas repetidas: {item.strip()!r}")
        ports |= chunk
    return ports


def read_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")) or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key.startswith("export "):
            key = key[len("export "):].strip()
        values[key] = value.strip().strip("'\"")
    return values


def code_supports_groups(app_dir: Path) -> bool:
    for path in sorted(app_dir.rglob("*.py")):
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        except (OSError, SyntaxError, UnicodeDecodeError):
            continue
        for node in tree.body:
            targets = []
            if isinstance(node, ast.Assign):
                targets = [t.id for t in node.targets if isinstance(t, ast.Name)]
                value = node.value
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                targets, value = [node.target.id], node.value
            if CAPABILITY in targets and isinstance(value, ast.Constant) and type(value.value) is int and value.value >= 1:
                return True
    return False


# Unico estado que libera: parada de forma inequivoca. Ativa, em transicao
# (activating/deactivating/reloading/refreshing/maintenance), vazia ou desconhecida = recusa.
STOPPED_STATES = {"inactive", "failed"}


def single_unit_state(systemctl: str) -> str:
    """ActiveState da unit unica, consultado com retorno verificado."""
    try:
        result = subprocess.run(
            [*shlex.split(systemctl), "show", "--property=ActiveState", "--value", SINGLE_UNIT],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise Refused(f"nao foi possivel consultar {SINGLE_UNIT}: {type(exc).__name__}") from exc
    if result.returncode != 0:
        raise Refused(f"nao foi possivel consultar {SINGLE_UNIT}: systemctl saiu com {result.returncode}")
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if len(lines) != 1:
        raise Refused(f"estado de {SINGLE_UNIT} ilegivel: {result.stdout.strip()!r}")
    return lines[0]


def check(instance: str, app_dir: Path, env_dir: Path, systemctl: str, environ: dict[str, str]) -> set[int]:
    if not INSTANCE_RE.match(instance):
        raise Refused(f"nome de instancia invalido: {instance!r}")
    if not code_supports_groups(app_dir):
        raise Refused(f"codigo instalado sem {CAPABILITY} (Setor 6 ainda nao implementado)")
    own = parse_group(environ.get("RC_BRIDGE_PORT_GROUP", ""))
    own_control = environ.get("RC_BRIDGE_CONTROL", "0").strip() == "1"
    for other in sorted(env_dir.glob("bridge-*.env")):
        name = other.name[len("bridge-"):-len(".env")]
        if name == instance:
            continue
        try:
            values = read_env(other)
        except OSError as exc:
            raise Refused(f"nao foi possivel ler {other}: {type(exc).__name__}") from exc
        try:
            ports = parse_group(values.get("RC_BRIDGE_PORT_GROUP", ""))
        except Refused as exc:
            raise Refused(f"instancia {name}: {exc}") from exc
        overlap = own & ports
        if overlap:
            raise Refused(f"grupo sobreposto com a instancia {name}: {min(overlap)}..{max(overlap)}")
        if own_control and values.get("RC_BRIDGE_CONTROL", "0").strip() == "1":
            raise Refused(f"RC_BRIDGE_CONTROL=1 tambem na instancia {name}")
    state = single_unit_state(systemctl)
    if state not in STOPPED_STATES:
        raise Refused(f"{SINGLE_UNIT} em estado {state!r}: pare-a na janela de migracao antes de subir instancias")
    return own


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description="pre-condicao de instancia da bridge")
    parser.add_argument("instance")
    parser.add_argument("--app", default="/opt/rc-geradores/backend/app")
    parser.add_argument("--env-dir", default="/etc/rc-geradores")
    parser.add_argument("--systemctl", default="/usr/bin/systemctl")
    args = parser.parse_args(argv)
    try:
        ports = check(args.instance, Path(args.app), Path(args.env_dir), args.systemctl, dict(os.environ))
    except Refused as exc:
        print(f"rc-geradores-bridge@{args.instance}: NAO sobe: {exc}", file=sys.stderr)
        return 1
    print(f"rc-geradores-bridge@{args.instance}: grupo com {len(ports)} porta(s) liberado")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except SystemExit as exc:
        # argparse/uso invalido tambem recusa (ExecCondition: 1 = pular a partida)
        sys.exit(0 if exc.code == 0 else 1)
    except BaseException as exc:  # falha fechada: qualquer erro recusa a instancia
        print(f"rc-geradores-bridge: NAO sobe: erro no verificador: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)
