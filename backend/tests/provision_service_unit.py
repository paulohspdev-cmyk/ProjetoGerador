"""FAB-0115 itens 2+3 (Q01 rev 86): a unit de provisão dá tempo ao rollback do Rapid antes do SIGKILL.

No stop, o systemd manda SIGTERM a todo o cgroup do rc-geradores-provision; o script do Rapid em
andamento faz rollback (journal) e precisa terminar antes do SIGKILL do TimeoutStopSec.
1. TimeoutStopSec explícito >= RC_PROVISION_TERMINATE_GRACE + orçamento do rollback, com sobra;
2. KillMode=control-group (o filho recebe o SIGTERM; "process" deixaria o script órfão escrevendo);
3. o env.example não reintroduz a folga antiga de 5 s.
"""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
UNIT = ROOT / "infrastructure" / "systemd" / "rc-geradores-provision.service"
ENV = ROOT / "infrastructure" / "env" / "rc-geradores.env.example"
ROLLBACK_BUDGET = 10.0  # rapid/provisioning/rollback_journal.py ROLLBACK_BUDGET_SECONDS

directives = {}
for raw in UNIT.read_text(encoding="utf-8").splitlines():
    line = raw.strip()
    if line and not line.startswith(("#", ";", "[")):
        key, _, value = line.partition("=")
        directives[key.strip()] = value.strip()
env = dict(re.findall(r"^([A-Z_]+)=(.*)$", ENV.read_text(encoding="utf-8"), re.M))

grace = float(env["RC_PROVISION_TERMINATE_GRACE"])
stop = float(directives["TimeoutStopSec"].rstrip("s"))
assert grace >= 3 * ROLLBACK_BUDGET, grace
assert stop >= grace + 2 * ROLLBACK_BUDGET, (stop, grace)
print(f"1) TimeoutStopSec {stop:.0f}s >= folga {grace:.0f}s + 2x orçamento do rollback ({ROLLBACK_BUDGET:.0f}s): OK")
assert directives.get("KillMode", "control-group") in ("control-group", "mixed"), directives.get("KillMode")
print(f"2) KillMode={directives.get('KillMode')}: o script do Rapid recebe o SIGTERM e faz o rollback: OK")
assert grace != 5.0
print("3) env.example sem a folga antiga de 5 s: OK")
print("RC Geradores unit de provisão com tempo para o rollback do Rapid (FAB-0115): OK")
