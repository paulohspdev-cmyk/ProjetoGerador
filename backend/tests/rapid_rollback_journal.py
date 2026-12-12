"""FAB-0115 itens 2+3 (Q01 rev 86): rollback atômico por arquivo, journal para retomar, folga de tempo.

O SIGKILL do provision_service (TERMINATE_GRACE após o SIGTERM) podia cortar um rollback de vários
arquivos no meio. Prova:
J1. SIGKILL DENTRO de uma restauração (antes do rename): o alvo fica inteiro (versão nova), nunca
    meio escrito; sobra só o temporário. A retomada restaura todos e limpa o temporário;
J2. journal "committed" (mutação consolidada): a retomada NÃO volta arquivos, só religa os
    serviços parados;
J3. provision() e deprovision() começam pela retomada (antes de ler qualquer coisa);
J4. o rollback real de 6 arquivos com tamanho de produção cabe com folga em
    ROLLBACK_BUDGET_SECONDS (medido), e o orçamento fica bem abaixo da folga exigida do
    TERMINATE_GRACE/TimeoutStopSec.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
tmp = tempfile.TemporaryDirectory(prefix="rc-115-journal-", ignore_cleanup_errors=True)
root = Path(tmp.name)
os.environ.update({"RC_DATA_DIR": str(root / "data"), "RC_DB_FILE": str(root / "data" / "j.db"),
                   "RC_PROJECT_ROOT": str(REPO), "RC_RAPID_BINDINGS": str(root / "data" / "b.json"),
                   "RC_RAPID_RETIRED_BINDINGS": str(root / "data" / "r.json"),
                   "RC_RAPID_MUTATION_FILE": str(root / "run" / "m.json"), "RC_RAPID_SERVER_SETTLE_SECONDS": "0"})
os.environ.pop("RC_ENVIRONMENT", None)
sys.path.insert(0, str(REPO / "rapid" / "provisioning"))
os.geteuid = lambda: 0
for _name in ("fchown", "chown", "fchmod"):
    if not hasattr(os, _name):
        setattr(os, _name, lambda *a, **k: None)

import rollback_journal as rj  # noqa: E402

STATE = root / "state"
STATE.mkdir()


def scenario(name, sizes):
    base = root / name
    backup, live = base / "backup", base / "live"
    backup.mkdir(parents=True)
    live.mkdir()
    restore = []
    for fname, size in sizes.items():
        (backup / fname).write_bytes(b"O" * size)
        (live / fname).write_bytes(b"O" * size)  # antes da mutação: igual ao backup
        restore.append((fname, live / fname))
    return backup, live, restore


def mutate(live):
    for path in live.iterdir():
        path.write_bytes(b"N" * len(path.read_bytes()))
    (live / "new-only.json").write_text("[]", encoding="utf-8")  # não existia: some no rollback


# J1) SIGKILL dentro da restauração do 2º arquivo, antes do rename.
backup, live, restore = scenario("j1", {"commline.dat": 1000, "device.dat": 2000, "cnl.dat": 4000, "cfg.xml": 3000})
rj.begin(STATE, operation="provision", generator_id="g1", backup=backup, restore=restore, delete=[live / "new-only.json"])
mutate(live)
CUT = r'''
import json, os, sys
sys.path.insert(0, sys.argv[2])
import rapid_dat, rollback_journal as rj
for _name in ("fchown", "chown", "fchmod"):
    if not hasattr(os, _name):
        setattr(os, _name, lambda *a, **k: None)
count = [0]
real_replace = os.replace
def replace_then_die(src, dst):
    count[0] += 1
    if count[0] == 2:
        os._exit(137)  # SIGKILL depois de escrever o temporário, antes do rename
    real_replace(src, dst)
rapid_dat.os.replace = replace_then_die
rj.apply_rollback(json.loads(open(sys.argv[1], encoding="utf-8").read()))
'''
proc = subprocess.run([sys.executable, "-c", CUT, str(rj.journal_path(STATE)), str(REPO / "rapid" / "provisioning")],
                      stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=60, check=False)
assert proc.returncode == 137, proc.stdout
contents = {p.name: set(p.read_bytes()) for p in live.iterdir() if p.suffix != ".json" and not p.name.startswith(".")}
assert contents["commline.dat"] == {ord("O")} and contents["device.dat"] == {ord("N")}, contents  # inteiro, nunca misto
assert all(len(v) == 1 for v in contents.values()), contents
temps = [p.name for p in live.iterdir() if p.name.startswith(".device.dat.")]
assert temps, list(live.iterdir())
calls = []
report = rj.resume_pending(STATE, reload=lambda entry, committed: calls.append(("reload", committed)))
assert report and not report["committed"] and calls == [("reload", False)], (report, calls)
assert all(p.read_bytes() == (backup / p.name).read_bytes() for p in live.iterdir()), list(live.iterdir())
assert not (live / "new-only.json").exists() and not [p for p in live.iterdir() if p.name.startswith(".")]
assert not rj.journal_path(STATE).exists()
assert rj.resume_pending(STATE, reload=None) is None  # sem journal: nada
print("J1) SIGKILL dentro da restauração: cada arquivo inteiro (antigo ou novo, nunca misto); retomada restaura "
      "todos, apaga o que não existia, limpa o temporário e recarrega server+comm: OK")

# J2) journal consolidado: só religa serviços.
backup, live, restore = scenario("j2", {"cnl.dat": 500})
rj.begin(STATE, operation="deprovision", generator_id="g2", backup=backup, restore=restore, delete=[],
         db_restore={"generatorId": "g2", "rapidDeviceNum": 210})
mutate(live)
rj.note_service_state(STATE, {"scadacomm6.service": True})
rj.commit(STATE)
calls.clear()
report = rj.resume_pending(STATE, reload=lambda entry, committed: calls.append(("reload", committed, entry["serviceState"])),
                           restore_db=lambda d: calls.append(("db", d)))
assert report["committed"] and report["files"] == [] and calls == [("reload", True, {"scadacomm6.service": True})], (report, calls)
assert (live / "cnl.dat").read_bytes() == b"N" * 500
print("J2) mutação consolidada (commit) cortada depois: arquivos e cadastro mantidos, só religa os serviços parados: OK")

# J2b) Q01 rev 89: retomada que falha (exceção ou divergência) mantém o journal; a seguinte conclui.
backup, live, restore = scenario("j2b", {"device.dat": 300, "cnl.dat": 400})
rj.begin(STATE, operation="provision", generator_id="g2b", backup=backup, restore=restore, delete=[live / "new-only.json"])
mutate(live)
real_atomic = rj._atomic_replace


def disk_full(*a, **k):
    raise OSError("disco cheio (simulado)")


rj._atomic_replace = disk_full
try:
    rj.resume_pending(STATE, reload=lambda entry, committed: None)
    raise AssertionError("retomada com disco cheio não falhou")
except OSError:
    pass
assert rj.journal_path(STATE).exists()
rj._atomic_replace = real_atomic
real_apply = rj.apply_rollback
rj.apply_rollback = lambda entry: []  # "termina" sem restaurar
try:
    rj.resume_pending(STATE, reload=lambda entry, committed: None)
    raise AssertionError("retomada sem conferência passou")
except rj.RollbackIncomplete as exc:
    assert "journal mantido" in str(exc) and "difere do backup" in str(exc), exc
assert rj.journal_path(STATE).exists()
rj.apply_rollback = real_apply
# recarga que falha também mantém o journal
try:
    rj.resume_pending(STATE, reload=lambda entry, committed: (_ for _ in ()).throw(RuntimeError("scadacomm6 não ativo")))
    raise AssertionError("retomada com recarga falha passou")
except RuntimeError as exc:
    assert "não ativo" in str(exc)
assert rj.journal_path(STATE).exists()
assert rj.resume_pending(STATE, reload=lambda entry, committed: None)["files"]
assert not rj.journal_path(STATE).exists() and (live / "device.dat").read_bytes() == b"O" * 300
# finish_after_rollback: erro do rollback ou cadastro divergente mantém o journal.
backup, live, restore = scenario("j2c", {"device.dat": 100})
rj.begin(STATE, operation="deprovision", generator_id="g2c", backup=backup, restore=restore, delete=[],
         db_restore={"generatorId": "g2c", "rapidDeviceNum": 210})
mutate(live)
rj.apply_rollback(json.loads(rj.journal_path(STATE).read_text(encoding="utf-8")))
for kwargs, needle in (({"error": OSError("serviço não religou")}, "serviço não religou"),
                       ({"check_db": lambda d: False}, "rapid_device_num anterior")):
    try:
        rj.finish_after_rollback(STATE, **kwargs)
        raise AssertionError(kwargs)
    except rj.RollbackIncomplete as exc:
        assert needle in str(exc), exc
    assert rj.journal_path(STATE).exists()
rj.finish_after_rollback(STATE, check_db=lambda d: True)
assert not rj.journal_path(STATE).exists()
print("J2b) retomada com disco cheio ou sem conferir, erro de serviço ou cadastro divergente: journal mantido, "
      "RollbackIncomplete explícito; só o rollback completo e verificado apaga o journal: OK")

# J2d) Q01 rev 90 (1): backup AUSENTE nunca é "pulado".
backup, live, restore = scenario("j2d", {"device.dat": 120, "cnl.dat": 130})
rj.begin(STATE, operation="provision", generator_id="g2d", backup=backup, restore=restore, delete=[])
mutate(live)
(backup / "cnl.dat").unlink()  # backup sumiu depois do begin
for attempt in (lambda: rj.apply_rollback(rj.load(STATE)),
                lambda: rj.resume_pending(STATE, reload=lambda entry, committed: None)):
    try:
        attempt()
        raise AssertionError("backup ausente foi pulado")
    except rj.RollbackIncomplete as exc:
        assert "backup ausente" in str(exc), exc
    assert rj.journal_path(STATE).exists()
assert "backup ausente para cnl.dat" in rj.verify(rj.load(STATE))
try:
    rj.finish_after_rollback(STATE)
    raise AssertionError("finish com backup ausente")
except rj.RollbackIncomplete as exc:
    assert "backup ausente" in str(exc) and "journal mantido" in str(exc), exc
assert rj.journal_path(STATE).exists() and (live / "cnl.dat").read_bytes() == b"N" * 130
rj.finish(STATE)
# e no begin: alvo existente sem backup (ou com backup diferente) -> mutação recusada, sem journal.
backup, live, restore = scenario("j2e", {"device.dat": 50})
(backup / "device.dat").unlink()
try:
    rj.begin(STATE, operation="provision", generator_id="g2e", backup=backup, restore=restore, delete=[])
    raise AssertionError("begin aceitou backup ausente")
except rj.RollbackIncomplete as exc:
    assert "mutação recusada" in str(exc), exc
assert not rj.journal_path(STATE).exists()
print("J2d) backup ausente: apply_rollback, retomada e finish recusam (RollbackIncomplete, journal mantido, alvo "
      "intocado); no begin, alvo sem backup recusa a mutação sem journal: OK")

# J3) provision() e deprovision() retomam ANTES de qualquer outra coisa.
import deprovision_generator as dg  # noqa: E402
import provision_generator as pg  # noqa: E402

pg.STATE = STATE
for label, call in (("provision", lambda: pg.provision("inexistente")), ("deprovision", lambda: dg.deprovision("inexistente"))):
    backup, live, restore = scenario(f"j3-{label}", {"device.dat": 300})
    rj.begin(STATE, operation=label, generator_id="gx", backup=backup, restore=restore, delete=[])
    mutate(live)
    rj.note_reload(STATE, "server+comm", {"scadaserver6.service": True, "scadacomm6.service": True})
    seen = []
    pg.reload_previous = lambda scope, pre, **k: seen.append((scope, k.get("no_block", False))) or True
    try:
        call()
        raise AssertionError(f"{label} não falhou para gerador inexistente")
    except ValueError as exc:
        assert "não encontrado" in str(exc), exc
    assert (live / "device.dat").read_bytes() == b"O" * 300 and not rj.journal_path(STATE).exists(), label
    assert seen == [("server+comm", False)], (label, seen)
print("J3) provision() e deprovision() retomam o rollback pendente antes de qualquer validação: OK")

# J4) orçamento: rollback real (fsync) de 6 arquivos com tamanho de produção.
backup, live, restore = scenario("j4", {"commline.dat": 64_000, "device.dat": 256_000, "cnl.dat": 4_000_000,
                                        "ScadaCommConfig.xml": 512_000, "b.json": 256_000, "r.json": 256_000})
mutate(live)
entry = {"backup": str(backup), "restore": [[n, str(t), True] for n, t in restore], "delete": []}
started = time.monotonic()
rj.apply_rollback(entry)
elapsed = time.monotonic() - started
assert elapsed < rj.ROLLBACK_BUDGET_SECONDS / 4, elapsed
assert rj.ROLLBACK_BUDGET_SECONDS * 2 <= 30, "TERMINATE_GRACE/TimeoutStopSec precisam de 2x o orçamento"
print(f"J4) rollback de 6 arquivos (~5,3 MB, com fsync) em {elapsed:.3f}s; orçamento {rj.ROLLBACK_BUDGET_SECONDS:.0f}s "
      "(folga >= 4x); TERMINATE_GRACE 30 s e TimeoutStopSec 60 s ficam >= 2x o orçamento: OK")
print("RC Geradores rollback do Rapid atômico por arquivo e retomável (FAB-0115): OK")
