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
print("RC Geradores PersistenceWorker.close (FAB-0109): OK")
