"""FAB-0106 (auditoria FAB-0105): nenhum teste do repositório fica fora do CI sem ninguém ver.

A auditoria achou backend/tests/modem_admission_contract.py sem nenhuma referência, e
ops/test_deploy_backup_retention.sh e ops/test_periodic_backup_schedule.sh nunca executados;
prune_deploy_backups.sh e verify_npm_route.sh não tinham nem ``bash -n``.

Regras verificadas:
1. todo backend/tests/*.py é alcançável a partir da lista TESTS de ops/run_backend_tests.sh,
   seguindo os testes encadeados (nome "x.py" citado num teste já alcançável);
2. todo ops/test_*.sh é executado por um workflow (``bash ops/x.sh``) ou por outro
   ops/test_*.sh alcançável;
3. todo outro ops/*.sh aparece num workflow (``bash -n`` ou execução).
"""

import pathlib
import re

root = pathlib.Path(__file__).resolve().parents[1]
workflows = "\n".join(p.read_text(encoding="utf-8") for p in sorted((root / ".github/workflows").glob("*.yml")))

# 1) Testes Python do backend.
runner = (root / "ops/run_backend_tests.sh").read_text(encoding="utf-8")
block = re.search(r"^TESTS=\((.*?)^\)", runner, re.S | re.M)
assert block, "lista TESTS não encontrada em ops/run_backend_tests.sh"
tests_dir = root / "backend/tests"
all_tests = {p.name for p in tests_dir.glob("*.py")}
reached = set(block.group(1).split())
assert reached <= all_tests, sorted(reached - all_tests)
pending = list(reached)
mention = re.compile(r"""["']([A-Za-z0-9_]+\.py)["']""")
while pending:
    text = (tests_dir / pending.pop()).read_text(encoding="utf-8")
    for name in mention.findall(text):
        if name in all_tests and name not in reached:
            reached.add(name)
            pending.append(name)
orphans = sorted(all_tests - reached)
assert not orphans, f"testes do backend fora do CI: {orphans}"

# 2) Testes Bash de ops/.
ops = root / "ops"
ops_tests = {p.name for p in ops.glob("test_*.sh")}
run_ref = re.compile(r"(?<!-n )\bbash\s+ops/(test_[A-Za-z0-9_]+\.sh)")
chain_ref = re.compile(r"ops/(test_[A-Za-z0-9_]+\.sh)")
reached_ops = {name for name in run_ref.findall(workflows) if name in ops_tests}
pending = list(reached_ops)
while pending:
    text = (ops / pending.pop()).read_text(encoding="utf-8")
    for name in chain_ref.findall(text):
        if name in ops_tests and name not in reached_ops:
            reached_ops.add(name)
            pending.append(name)
orphan_ops = sorted(ops_tests - reached_ops)
assert not orphan_ops, f"testes de ops/ nunca executados no CI: {orphan_ops}"

# 3) Demais scripts de ops/: ao menos checagem de sintaxe num workflow.
unchecked = sorted(
    p.name for p in ops.glob("*.sh")
    if p.name not in ops_tests and f"ops/{p.name}" not in workflows
)
assert not unchecked, f"scripts de ops/ sem bash -n no CI: {unchecked}"

print(f"Alcance do CI: {len(reached)} testes backend, {len(reached_ops)} testes ops: OK")
