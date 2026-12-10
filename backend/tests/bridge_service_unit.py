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


code_notifies = app_code_mentions(r"WATCHDOG=1|sd_notify|NOTIFY_SOCKET")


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

    # Preservado do hardening existente (nao regredir).
    assert last(s, "User") == "rcgeradores" and last(s, "CapabilityBoundingSet") == ""
    assert "-m app.bridge_runtime" in last(s, "ExecStart")
    assert last(s, "RuntimeDirectoryPreserve") == "yes"


single = parse_unit(UNIT.read_text(encoding="utf-8"))
check_bridge_unit(single)

# Setor 6: template multi-instancia (RCG-07 FAB-0091). Mesmas garantias da unit
# unica + falha fechada: sem arquivo do grupo, sem suporte no codigo ou com
# identidade sobreposta por EnvironmentFile, nenhuma instancia abre portas.
if TEMPLATE.exists():
    template = parse_unit(TEMPLATE.read_text(encoding="utf-8"))
    check_bridge_unit(template)
    tu, ts = template["Unit"], template["Service"]
    assert "rc-geradores-bridge.service" in words(tu, "Conflicts"), "instancia e unit unica nas mesmas portas"
    assert "/etc/rc-geradores/bridge-%i.env" in tu.get("AssertPathExists", []), "instancia sem arquivo de grupo serviria todas as portas"
    assert "/etc/rc-geradores/bridge-%i.env" in ts.get("EnvironmentFile", []), "arquivo do grupo deve ser obrigatorio"
    assert "-/etc/rc-geradores/bridge-%i.env" not in ts.get("EnvironmentFile", [])
    exec_start = last(ts, "ExecStart")
    # EnvironmentFile= sobrepoe Environment=: identidade fixada no ExecStart.
    assert "RC_BRIDGE_INSTANCE=%i" in exec_start and "RC_BRIDGE_STATUS_FILE=/run/rc-geradores/bridge-%i-status.json" in exec_start, (
        "identidade/status da instancia fora do ExecStart: um EnvironmentFile global faria as instancias colidirem"
    )
    if not app_code_mentions(r"RC_BRIDGE_PORT_GROUP"):
        assert any("RC_BRIDGE_PORT_GROUP" in v for v in ts.get("ExecCondition", [])), (
            "template ativavel sem suporte a grupo de portas no codigo: cada instancia abriria todas as portas"
        )
    assert "DefaultInstance" not in template.get("Install", {}), "enable sem instancia explicita nao pode criar grupo"
    # As duas units nao podem divergir no que importa.
    for key in ("Type", "User", "Group", "Restart", "RestartSec", "RestartSteps", "RestartMaxDelaySec",
                "TimeoutStopSec", "LimitNOFILE", "WatchdogSec", "NotifyAccess", "CapabilityBoundingSet",
                "ReadWritePaths", "RestrictAddressFamilies", "ProtectSystem", "NoNewPrivileges", "UMask"):
        assert last(ts, key) == last(single["Service"], key), f"template diverge da unit unica em {key}"

print("RC Geradores bridge systemd unit: OK")
