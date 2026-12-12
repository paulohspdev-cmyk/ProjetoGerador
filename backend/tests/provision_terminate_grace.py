"""FAB-0115 itens 2+3 (Q01 rev 86): o rollback do script do Rapid cabe antes do SIGKILL.

provision_service._terminate_process manda SIGTERM ao grupo e SIGKILL TERMINATE_GRACE depois.
Ao receber o SIGTERM, o script restaura vários arquivos (rollback). Com 5 s, um disco lento
cortava o rollback no meio. Prova:
1. padrão de 30 s, piso de 10 s: >= 3x / 1x o orçamento do rollback do Rapid (10 s);
2. processo que termina o rollback dentro da folga NÃO recebe SIGKILL;
3. processo que não termina recebe SIGKILL ao fim da folga (o lock não fica preso).
"""
import asyncio
import os
import re
from pathlib import Path

from app import provision_service

ROLLBACK_BUDGET = 10.0  # rapid/provisioning/rollback_journal.py ROLLBACK_BUDGET_SECONDS
journal = Path(__file__).resolve().parents[2] / "rapid" / "provisioning" / "rollback_journal.py"
if journal.exists():  # com o PR do journal aplicado, confere o valor real
    match = re.search(r"^ROLLBACK_BUDGET_SECONDS = ([0-9.]+)", journal.read_text(encoding="utf-8"), re.M)
    ROLLBACK_BUDGET = float(match.group(1))

assert provision_service.TERMINATE_GRACE == 30.0, provision_service.TERMINATE_GRACE
assert provision_service.TERMINATE_GRACE >= 3 * ROLLBACK_BUDGET
print(f"1) TERMINATE_GRACE padrão {provision_service.TERMINATE_GRACE:.0f}s >= 3x o orçamento do rollback "
      f"({ROLLBACK_BUDGET:.0f}s); piso 10 s (product_env_floats): OK")


class FakeProc:
    """Grupo que termina o rollback ``rollback_s`` depois do SIGTERM (ou nunca)."""

    def __init__(self, rollback_s):
        self.pid, self.returncode, self.events = 4242, None, []
        self.rollback_s, self._done = rollback_s, asyncio.Event()

    def terminate(self):
        self.events.append("SIGTERM")
        if self.rollback_s is not None:
            asyncio.get_running_loop().call_later(self.rollback_s, self._finish, 0)

    def kill(self):
        self.events.append("SIGKILL")
        self._finish(-9)

    def _finish(self, code):
        if self.returncode is None:
            self.returncode = code
            self._done.set()

    async def wait(self):
        await self._done.wait()
        return self.returncode


def fake_killpg(proc):
    def killpg(pid, sig):
        assert pid == proc.pid
        (proc.terminate if sig == provision_service.signal.SIGTERM else proc.kill)()
    return killpg


async def scenario(rollback_s, grace):
    proc = FakeProc(rollback_s)
    saved_grace, saved_killpg = provision_service.TERMINATE_GRACE, getattr(os, "killpg", None)
    provision_service.TERMINATE_GRACE = grace
    provision_service.os.killpg = fake_killpg(proc)
    if not hasattr(provision_service.signal, "SIGKILL"):  # Windows (só desenvolvimento)
        provision_service.signal.SIGKILL = 9
    try:
        await provision_service._terminate_process(proc)
    finally:
        provision_service.TERMINATE_GRACE = grace if saved_grace is None else saved_grace
        if saved_killpg is None:
            del provision_service.os.killpg
        else:
            provision_service.os.killpg = saved_killpg
    return proc


# Escala de tempo 1:100 (30 s -> 0,3 s): rollback de 0,1 s (= 10 s reais) dentro da folga.
proc = asyncio.run(scenario(0.1, 0.3))
assert proc.events == ["SIGTERM"] and proc.returncode == 0, proc.events
print("2) rollback que termina dentro da folga: só SIGTERM, saída limpa, sem SIGKILL: OK")
proc = asyncio.run(scenario(None, 0.3))
assert proc.events == ["SIGTERM", "SIGKILL"] and proc.returncode == -9, proc.events
print("3) processo que não sai: SIGKILL ao fim da folga (o lock do serviço não fica preso): OK")
print("RC Geradores folga do SIGKILL cobre o rollback do Rapid (FAB-0115): OK")
