"""Regressao RCG-07 FAB-0091 (setor 5, servico): unit systemd da bridge.

Achados cobertos (FAB-0086): P2 (LimitNOFILE soft 1024), P7 (Restart=on-failure
com StartLimit que desiste de vez), P8 (sem ordem com o scadacomm6) e P1 (watchdog
so pode ser ligado junto com sd_notify no codigo).
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
UNIT = ROOT / "infrastructure" / "systemd" / "rc-geradores-bridge.service"
TEMPLATE = ROOT / "infrastructure" / "systemd" / "rc-geradores-bridge@.service"
APP = ROOT / "backend" / "app"


def parse_unit(text: str) -> dict[str, dict[str, list[str]]]:
    sections: dict[str, dict[str, list[str]]] = {}
    current = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        header = re.fullmatch(r"\[([A-Za-z]+)\]", line)
        if header:
            current = sections.setdefault(header.group(1), {})
            continue
        assert current is not None, f"diretiva fora de secao: {line}"
        key, _, value = line.partition("=")
        current.setdefault(key.strip(), []).append(value.strip())
    return sections


def last(section: dict[str, list[str]], key: str, default: str | None = None) -> str | None:
    values = section.get(key)
    return values[-1] if values else default


def words(section: dict[str, list[str]], key: str) -> set[str]:
    return {w for value in section.get(key, []) for w in value.split()}


def seconds(value: str) -> float:
    match = re.fullmatch(r"(\d+(?:\.\d+)?)(ms|s|min)?", value)
    assert match, f"duracao nao suportada no teste: {value}"
    number, unit = float(match.group(1)), match.group(2) or "s"
    return number / 1000 if unit == "ms" else number * 60 if unit == "min" else number


def app_code_mentions(pattern: str) -> bool:
    return any(re.search(pattern, path.read_text(encoding="utf-8")) for path in APP.rglob("*.py"))


# O codigo precisa enviar os DOIS: READY=1 (fim da partida) e WATCHDOG=1 (pings).
code_notifies = app_code_mentions(r"READY=1") and app_code_mentions(r"WATCHDOG=1") and app_code_mentions(r"NOTIFY_SOCKET")


def check_bridge_unit(unit: dict[str, dict[str, list[str]]]) -> None:
    u, s = unit["Unit"], unit["Service"]

    # P2 / N12: descritores para 500 modems com margem.
    # Por porta ativa: listener publico + listener local + modem + ate 2 do Rapid.
    PORTS_TARGET, FDS_PER_PORT, MARGIN = 500, 5, 4
    nofile = last(s, "LimitNOFILE")
    assert nofile is not None, "LimitNOFILE ausente: o padrao do systemd (soft 1024) limita a ~200 portas"
    soft = int(nofile.split(":")[0])
    hard = int(nofile.split(":")[-1])
    assert soft >= PORTS_TARGET * FDS_PER_PORT * MARGIN, f"LimitNOFILE soft {soft} sem margem para {PORTS_TARGET} modems"
    assert hard >= soft
    assert soft <= 1048576, "LimitNOFILE acima de fs.nr_open padrao (1048576) falha no start"

    # P8: bridge (servidor 250xx) antes do Rapid (cliente), so ordenacao.
    assert "scadacomm6.service" in words(u, "Before"), "bridge precisa subir antes do scadacomm6"
    assert "scadacomm6.service" not in words(u, "After"), "After+Before do scadacomm6 = ciclo"
    for strong in ("Wants", "Requires", "BindsTo", "PartOf", "Requisite"):
        assert "scadacomm6.service" not in words(u, strong), f"{strong}=scadacomm6 acopla a vida do Rapid a da bridge"
    assert "network-online.target" in words(u, "After")

    # P7: nunca desistir de vez; backoff limitado.
    assert last(s, "Restart") == "always", "Restart=on-failure nao reinicia saida 0 inesperada"
    assert last(u, "StartLimitIntervalSec") == "0" or last(u, "StartLimitBurst") == "0", (
        "StartLimit ativo: apos N falhas rapidas o systemd desiste para sempre"
    )
    restart_sec = seconds(last(s, "RestartSec", "0.1"))
    assert 1 <= restart_sec <= 10, "RestartSec inicial deve ficar entre 1 e 10 s"
    if last(s, "RestartSteps") is not None:
        assert int(last(s, "RestartSteps")) >= 1
        max_delay = seconds(last(s, "RestartMaxDelaySec", "0"))
        assert restart_sec < max_delay <= 120, "backoff maximo deve ficar entre RestartSec e 120 s"
    assert seconds(last(s, "TimeoutStopSec", "90")) <= 60, "parada travada nao pode segurar o reinicio por 90 s"

    # P1 / N11: watchdog so com sd_notify no codigo; nunca meio ativado.
    service_type = last(s, "Type", "simple")
    if last(s, "WatchdogSec") not in (None, "0"):
        assert service_type == "notify", "WatchdogSec sem Type=notify nao tem efeito util"
        assert code_notifies, "WatchdogSec ativo sem sd_notify no codigo: systemd mataria a bridge a cada ciclo"
    if service_type == "notify":
        assert code_notifies, "Type=notify sem sd_notify no codigo: start nunca conclui"
        assert last(s, "NotifyAccess") in ("main", "exec", "all")
    # RCG-07 FAB-0091 (d), codigo E01 1181b27: readiness e watchdog ATIVOS (H09).
    assert code_notifies, "codigo da bridge sem READY=1/WATCHDOG=1/NOTIFY_SOCKET"
    assert service_type == "notify", "Type=notify desligado: READY antes dos listeners nao e garantido"
    assert last(s, "NotifyAccess") == "main", "so o processo principal pode notificar"
    watchdog = seconds(last(s, "WatchdogSec", "0"))
    assert 15 <= watchdog <= 30, "WatchdogSec deve reagir em <= 30 s (H09) com folga para 3 pings de 10 s"
    start_timeout = last(s, "TimeoutStartSec")
    assert start_timeout is not None, "TimeoutStartSec explicito com Type=notify"
    assert watchdog < seconds(start_timeout) <= 120, "TimeoutStartSec entre WatchdogSec e 120 s"

    # Preservado do hardening existente (nao regredir).
    assert last(s, "User") == "rcgeradores" and last(s, "CapabilityBoundingSet") == ""
    assert "-m app.bridge_runtime" in last(s, "ExecStart")
    assert last(s, "RuntimeDirectoryPreserve") == "yes"


single = parse_unit(UNIT.read_text(encoding="utf-8"))
check_bridge_unit(single)

# Setor 6: template multi-instancia (RCG-07 FAB-0091). Obrigatorio e com as mesmas
# garantias da unit unica. Falha fechada por pre-condicao EXECUTAVEL (Q01 rev. 02):
# grupo vazio/invalido, codigo sem capacidade, sobreposicao e unit unica ativa
# recusam a instancia; nada de grep textual nem Conflicts= que pare a producao.
assert TEMPLATE.exists(), "template rc-geradores-bridge@.service ausente"
template = parse_unit(TEMPLATE.read_text(encoding="utf-8"))
check_bridge_unit(template)
tu, ts = template["Unit"], template["Service"]
assert "rc-geradores-bridge.service" not in words(tu, "Conflicts"), (
    "Conflicts= pararia a unit unica de producao mesmo com a instancia recusada"
)
assert "/etc/rc-geradores/bridge-%i.env" in tu.get("AssertPathExists", []), "instancia sem arquivo de grupo"
assert "/etc/rc-geradores/bridge-%i.env" in ts.get("EnvironmentFile", []), "arquivo do grupo deve ser obrigatorio"
assert "-/etc/rc-geradores/bridge-%i.env" not in ts.get("EnvironmentFile", [])
conditions = ts.get("ExecCondition", [])
assert len(conditions) == 1, "uma unica pre-condicao executavel"
condition = conditions[0].split()
assert condition[0].endswith("/python") and condition[1] == "/opt/rc-geradores/ops/bridge_instance_check.py" and condition[2:] == ["%i"], (
    f"ExecCondition deve rodar o verificador de instancia: {conditions[0]}"
)
assert not any("grep" in c for c in conditions), "grep textual aceita comentario como prova de suporte"
exec_start = last(ts, "ExecStart")
# EnvironmentFile= sobrepoe Environment=: identidade fixada no ExecStart.
assert "RC_BRIDGE_INSTANCE=%i" in exec_start and "RC_BRIDGE_STATUS_FILE=/run/rc-geradores/bridge-%i-status.json" in exec_start, (
    "identidade/status da instancia fora do ExecStart: um EnvironmentFile global faria as instancias colidirem"
)
assert "DefaultInstance" not in template.get("Install", {}), "enable sem instancia explicita nao pode criar grupo"
for key in ("Type", "User", "Group", "Restart", "RestartSec", "RestartSteps", "RestartMaxDelaySec",
            "TimeoutStopSec", "TimeoutStartSec", "LimitNOFILE", "WatchdogSec", "NotifyAccess", "CapabilityBoundingSet",
            "ReadWritePaths", "RestrictAddressFamilies", "ProtectSystem", "NoNewPrivileges", "UMask"):
    assert last(ts, key) == last(single["Service"], key), f"template diverge da unit unica em {key}"

# Comportamento do verificador (executado de verdade).
import subprocess
import sys
import tempfile

CHECKER = ROOT / "ops" / "bridge_instance_check.py"
assert CHECKER.exists()
with tempfile.TemporaryDirectory(prefix="rc-instance-") as tmp:
    base = Path(tmp)
    app_ok, app_comment, app_none = base / "app_ok", base / "app_comment", base / "app_none"
    for d in (app_ok, app_comment, app_none):
        d.mkdir()
    (app_ok / "bridge_runtime.py").write_text("BRIDGE_PORT_GROUP_CONTRACT = 1\n", encoding="utf-8")
    (app_comment / "bridge_runtime.py").write_text(
        "# BRIDGE_PORT_GROUP_CONTRACT = 1 RC_BRIDGE_PORT_GROUP\nX = 'BRIDGE_PORT_GROUP_CONTRACT = 1'\n", encoding="utf-8")
    (app_none / "bridge_runtime.py").write_text("BRIDGE_PORT_GROUP_CONTRACT = 0\n", encoding="utf-8")
    env_dir = base / "etc"
    env_dir.mkdir()
    fake = base / "fake_systemctl.py"
    # systemctl falso: FAKE_STATE vira a saida de `show -p ActiveState --value`;
    # FAKE_RC forca o codigo de saida; FAKE_ERR escreve em stderr.
    fake.write_text(
        "import os, sys\n"
        "assert sys.argv[1:] == ['show', '--property=ActiveState', '--value', 'rc-geradores-bridge.service'], sys.argv\n"
        "sys.stderr.write(os.environ.get('FAKE_ERR', ''))\n"
        "sys.stdout.write(os.environ.get('FAKE_STATE', 'inactive') + '\\n')\n"
        "sys.exit(int(os.environ.get('FAKE_RC', '0')))\n",
        encoding="utf-8",
    )
    systemctl = f'"{sys.executable}" "{fake}"'

    def instance(name, group, app=app_ok, control="0", single_active=False, others=None, state=None, fake_rc="0", fake_err=""):
        for f in env_dir.glob("*.env"):
            f.unlink()
        for other, (other_group, other_control) in (others or {}).items():
            (env_dir / f"bridge-{other}.env").write_text(
                f"RC_BRIDGE_PORT_GROUP={other_group}\nRC_BRIDGE_CONTROL={other_control}\n", encoding="utf-8")
        env = {k: v for k, v in __import__("os").environ.items() if not k.startswith("RC_BRIDGE_")}
        if group is not None:
            env["RC_BRIDGE_PORT_GROUP"] = group
        env["RC_BRIDGE_CONTROL"] = control
        env["FAKE_STATE"] = state if state is not None else ("active" if single_active else "inactive")
        env["FAKE_RC"] = fake_rc
        env["FAKE_ERR"] = fake_err
        result = subprocess.run([sys.executable, str(CHECKER), name, "--app", str(app), "--env-dir", str(env_dir),
                                 "--systemctl", systemctl], capture_output=True, text=True, env=env)
        return result.returncode, result.stdout + result.stderr

    rc, out = instance("a", "15001-15010,15030")
    assert rc == 0 and "11 porta(s)" in out, out
    refusals = {
        "grupo ausente": (dict(group=None), "vazio"),
        "grupo vazio": (dict(group="  "), "vazio"),
        "texto": (dict(group="abc"), "invalido"),
        "faixa invertida": (dict(group="15020-15001"), "faixa invalida"),
        "porta 0": (dict(group="0"), "faixa invalida"),
        "porta > 65535": (dict(group="70000"), "faixa invalida"),
        "repetida": (dict(group="15001-15005,15003"), "repetidas"),
        "capacidade em comentario/texto": (dict(group="15001", app=app_comment), "sem BRIDGE_PORT_GROUP_CONTRACT"),
        "capacidade 0": (dict(group="15001", app=app_none), "sem BRIDGE_PORT_GROUP_CONTRACT"),
        "sobreposicao": (dict(group="15001-15010", others={"b": ("15010-15020", "0")}), "sobreposto"),
        "grupo vazio em outra": (dict(group="15001", others={"b": ("", "0")}), "instancia b"),
        "dois controles": (dict(group="15001", control="1", others={"b": ("15002", "1")}), "RC_BRIDGE_CONTROL=1"),
        "unit unica ativa": (dict(group="15001", single_active=True), "'active'"),
        "unit unica ativando": (dict(group="15001", state="activating"), "'activating'"),
        "unit unica parando": (dict(group="15001", state="deactivating"), "'deactivating'"),
        "unit unica recarregando": (dict(group="15001", state="reloading"), "'reloading'"),
        "estado vazio": (dict(group="15001", state=""), "ilegivel"),
        "estado desconhecido": (dict(group="15001", state="banana"), "'banana'"),
        # Q01 rev. 04: systemctl executa mas falha (rc 1, erro no stderr) -> recusa.
        "systemctl com erro": (dict(group="15001", state="inactive", fake_rc="1", fake_err="Failed to connect to bus"), "saiu com 1"),
        "systemctl rc 3": (dict(group="15001", state="inactive", fake_rc="3"), "saiu com 3"),
        "nome invalido": (dict(group="15001"), "nome de instancia"),
    }
    for label, (kwargs, expected) in refusals.items():
        name = "../x" if label == "nome invalido" else "a"
        rc, out = instance(name, **kwargs)
        assert rc == 1 and expected in out, f"{label}: rc={rc} {out}"
    rc, out = instance("a", "15001", others={"b": ("15002-15003", "1")})
    assert rc == 0, out
    rc, out = instance("a", "15001", state="failed")
    assert rc == 0, out
    # Erro interno ou uso invalido do verificador tambem recusa (nunca libera).
    result = subprocess.run([sys.executable, str(CHECKER)], capture_output=True, text=True)
    assert result.returncode == 1, result
    result = subprocess.run([sys.executable, str(CHECKER), "a", "--app", str(app_ok), "--env-dir", str(env_dir),
                             "--systemctl", '"sem-fechar'], capture_output=True, text=True,
                            env={**__import__("os").environ, "RC_BRIDGE_PORT_GROUP": "15001"})
    assert result.returncode == 1 and "NAO sobe" in result.stderr, result
    # systemctl indisponivel = recusa (falha fechada)
    result = subprocess.run([sys.executable, str(CHECKER), "a", "--app", str(app_ok), "--env-dir", str(env_dir),
                             "--systemctl", str(base / "nao-existe")], capture_output=True, text=True,
                            env={**__import__("os").environ, "RC_BRIDGE_PORT_GROUP": "15001"})
    assert result.returncode == 1 and "nao foi possivel consultar" in result.stderr, result

print("RC Geradores bridge systemd unit: OK")

# FAB-0115 (Q01 rev 86): unit de provisão com tempo para o rollback do Rapid (processo separado).
import subprocess as _fab0115_subprocess  # noqa: E402
import sys as _fab0115_sys  # noqa: E402

_fab0115 = _fab0115_subprocess.run(
    [_fab0115_sys.executable, str(Path(__file__).resolve().parent / "provision_service_unit.py")],
    stdout=_fab0115_subprocess.PIPE, stderr=_fab0115_subprocess.STDOUT, text=True, timeout=60, check=False,
)
assert _fab0115.returncode == 0, _fab0115.stdout
print("Unit de provisão com tempo para o rollback do Rapid (FAB-0115): OK")
