"""FAB-0109: PersistenceWorker.close drena a fila e para a thread antes do fim do processo.

Defeito (CI do #333): a thread ``bridge-persistence`` era daemon e não tinha como ser parada.
O processo terminava com observações ainda na fila; a gravação seguia durante o shutdown do
interpretador (diretório temporário já removido, print no fim) e dava "Fatal Python error".

Cenário: um processo filho enfileira observações lentas e uma prioridade e sai sem esperar.
Esperado: todas são gravadas antes do fim (fechamento no atexit), returncode 0, sem
"Fatal Python error". Também: close() explícito drena, é idempotente e recusa trabalho novo.
"""

import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
CHILD = r"""
import os, sys, time
from pathlib import Path
out = Path(sys.argv[1])
os.environ["RC_DATA_DIR"] = str(out.parent)
os.environ["RC_DB_FILE"] = str(out.parent / "child.db")
from app import bridge

def slow_write(i):
    time.sleep(0.05)
    with out.open("a", encoding="utf-8") as fh:
        fh.write(f"{i}\n")

for i in range(20):
    bridge.persistence.submit_observation(("peer", i), slow_write, i)
bridge.persistence.submit_priority(slow_write, "prio")
print("filho saindo", flush=True)
"""

with tempfile.TemporaryDirectory(prefix="rc-pclose-", ignore_cleanup_errors=True) as tmp:
    out = Path(tmp) / "writes.txt"
    proc = subprocess.run(
        [sys.executable, "-c", CHILD, str(out)], cwd=BACKEND, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, text=True, timeout=60, check=False,
    )
    written = out.read_text(encoding="utf-8").split() if out.exists() else []
    assert proc.returncode == 0, proc.stdout
    assert "Fatal Python error" not in proc.stdout, proc.stdout
    assert sorted(written) == sorted([str(i) for i in range(20)] + ["prio"]), (written, proc.stdout)
print("Fim do processo drena a fila de persistência (21 gravações, rc 0, sem Fatal): OK")

os.environ.setdefault("RC_DATA_DIR", tempfile.mkdtemp(prefix="rc-pclose2-"))
sys.path.insert(0, str(BACKEND))
from app import bridge  # noqa: E402

worker = bridge.PersistenceWorker()
done = []
for i in range(5):
    worker.submit_observation(("k", i), lambda i=i: (time.sleep(0.02), done.append(i)))
future = worker.submit_priority(lambda: "ok")
assert worker.close(timeout=5) is True
assert sorted(done) == [0, 1, 2, 3, 4] and future.result(timeout=0) == "ok", done
assert worker.snapshot()["closed"] is True and worker.snapshot()["observationsQueued"] == 0
assert worker.close(timeout=1) is True  # idempotente
try:
    worker.submit_priority(lambda: None)
except bridge.PersistenceQueueFull:
    pass
else:
    raise AssertionError("prioridade aceita depois do close")
assert worker.submit_observation(("k", 9), lambda: None) is False
assert worker.snapshot()["droppedObservations"] == 1
print("close() explícito drena, é idempotente e recusa trabalho novo (prioridade avisa): OK")

# Prazo: tarefa presa além do timeout -> close devolve False sem travar o chamador.
stuck = bridge.PersistenceWorker()
stuck.submit_priority(time.sleep, 1.0)
time.sleep(0.05)
started = time.monotonic()
assert stuck.close(timeout=0.2) is False
assert time.monotonic() - started < 0.8
assert stuck.close(timeout=3) is True
print("close() respeita o prazo com tarefa presa e conclui depois: OK")

# Q01 rev 73: prazo vencido no fim do processo não pode sair com 0 perdendo comando/auditoria.
SLOW_PRIO = r"""
import os, sys, time
from pathlib import Path
out = Path(sys.argv[1])
os.environ["RC_DATA_DIR"] = str(out.parent)
os.environ["RC_DB_FILE"] = str(out.parent / "child.db")
from app import bridge

def slow_prio():
    time.sleep(float(sys.argv[2]))
    out.write_text("gravado", encoding="utf-8")

bridge.persistence.submit_observation(("peer", 1), lambda: None)
bridge.persistence.submit_priority(slow_prio)
print("filho saindo", flush=True)
"""


def run_slow(tmp, budget, task_s):
    out = Path(tmp) / f"prio-{budget}-{task_s}.txt"
    env = {**os.environ, "RC_BRIDGE_PERSIST_DRAIN_TIMEOUT": str(budget)}
    started = time.monotonic()
    proc = subprocess.run(
        [sys.executable, "-c", SLOW_PRIO, str(out), str(task_s)], cwd=BACKEND, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=60, check=False,
    )
    return proc, out.exists(), time.monotonic() - started


with tempfile.TemporaryDirectory(prefix="rc-pclose3-", ignore_cleanup_errors=True) as tmp:
    proc, written, elapsed = run_slow(tmp, 1, 4)
    assert proc.returncode == 70, (proc.returncode, proc.stdout, proc.stderr)
    assert not written
    assert "ALERTA CRÍTICO: persistência não drenou em 1s" in proc.stderr, proc.stderr
    assert "1 gravação(ões) de comando/auditoria" in proc.stderr, proc.stderr
    assert "Fatal Python error" not in proc.stderr, proc.stderr
    assert elapsed < 3.5, elapsed  # respeita o orçamento: não espera a tarefa de 4 s
    print("Prioridade além do orçamento: alerta crítico com a contagem e saída 70 (não 0): OK")

    proc, written, _ = run_slow(tmp, 4, 1.5)
    assert proc.returncode == 0 and written, (proc.returncode, proc.stdout, proc.stderr)
    assert "ALERTA" not in proc.stderr, proc.stderr
    print("Prioridade dentro do orçamento: aguarda e grava, saída 0: OK")

assert bridge.PERSIST_DRAIN_TIMEOUT == 20.0  # cabe no TimeoutStopSec=30 com 3 s + 5 s de parada
busy = bridge.PersistenceWorker()
busy.submit_priority(time.sleep, 0.6)
busy.submit_priority(lambda: None)
time.sleep(0.1)
assert busy.pending() == {"priority": 2, "observations": 0}, busy.pending()
assert busy.close(timeout=3) is True and busy.pending() == {"priority": 0, "observations": 0}
print("pending() conta a prioridade em execução e as da fila: OK")
print("RC Geradores PersistenceWorker.close (FAB-0109): OK")
