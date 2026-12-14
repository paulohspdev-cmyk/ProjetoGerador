"""FAB-0110: python -m app.cli generator remap (root, sem sessão web) e --revert.

O comando enfileira a MESMA operação "reconfigure" da API; aqui um lifecycle worker simulado
executa ``domain_routes.execute_lifecycle_operation`` de verdade (validações, auditoria, retirada
e provisionamento com rollback). Só o serviço privilegiado do Rapid é simulado.

Casos:
  1) dry-run é o padrão: valida, mostra o plano e não grava nada (nem auditoria nem fila);
  2) validações: porta fora da faixa, Unit 0, porta/Unit já usados por outro gerador, transporte
     que não é TCP reverso, --confirm sem --reason, gerador inexistente;
  3) worker sem heartbeat: --confirm recusado (69), nada enfileirado;
  4) --confirm: G-114 15014/Unit 1 -> 15032/Unit 11, retirada + provisionamento, auditorias
     cli_remap/reconfigure_queued/reconfigure/cli_remap_result com o ator cli:<SUDO_USER>;
  5) --revert <id>: dry-run mostra a volta; --confirm volta a 15014/Unit 1; reverter de novo a
     mesma auditoria é recusado (65: o cadastro não está mais no estado deixado por ela);
  6) provisionamento falha no alvo: operação "failed" (70) e cadastro restaurado pela API;
  7) não root: 77; parser do env sem shell; o módulo não importa bridge/control (sem comando
     a geradores).
"""

import asyncio
import io
import json
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-cli-", ignore_cleanup_errors=True)
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "cli.db")
os.environ["RC_RAPID_BINDINGS_FILE"] = str(Path(tmp.name) / "bindings.json")

from app import cli, db, domain_routes, domain_store, platform_store  # noqa: E402

db.init_db()
platform_store.init_platform_db()
domain_store.init_domain_db()


def make(tag, port, unit, transport="reverse_tcp", host=""):
    g = db.create_generator({
        "tag": tag, "site": "Ensaio", "controller_type": "COMAP", "controller_model": "InteliGen NT",
        "transport": transport, "host": host, "listen_port": port, "modbus_unit": unit,
    }, actor="test")
    domain_store.sync_legacy_generators()
    return g


g114 = make("G-114", 15014, 1)
make("G-200", 15040, 3)
make("G-DIR", 502, 1, transport="modbus_tcp_direct", host="10.0.0.9")

# Rapid simulado: binding ativo por gerador; o resto do caminho é o real.
bindings = {g114["id"]: {"generator_id": g114["id"], "device": 114}}
calls = []
fail_provision_at = {"port": None}


async def fake_privileged(generator_id, operation):
    generator = db.get_generator(generator_id)
    calls.append((operation, int(generator["listen_port"]), int(generator["modbus_unit"])))
    if operation == "provision":
        if fail_provision_at["port"] == int(generator["listen_port"]):
            raise RuntimeError("Rapid recusou (simulado)")
        bindings[generator_id] = {"generator_id": generator_id, "device": 114}
    else:
        bindings.pop(generator_id, None)
    return {"ok": True, "operation": operation}


domain_routes._privileged_operation = fake_privileged
domain_routes._active_binding = lambda generator_id: bindings.get(generator_id)

stop = threading.Event()
alive = threading.Event()


def lifecycle_worker():
    while not stop.is_set():
        if alive.is_set():
            platform_store.touch_worker_heartbeat("lifecycle", "ok")
        item = platform_store.claim_lifecycle_operation()
        if not item:
            time.sleep(0.05)
            continue
        try:
            result = asyncio.run(domain_routes.execute_lifecycle_operation(item))
        except Exception as exc:  # noqa: BLE001 - como app.lifecycle_worker
            platform_store.finish_lifecycle_operation(item["operationId"], error=str(getattr(exc, "detail", exc)))
        else:
            platform_store.finish_lifecycle_operation(item["operationId"], result=result)


worker = threading.Thread(target=lifecycle_worker, daemon=True)
worker.start()


def run(*argv):
    out, err = io.StringIO(), io.StringIO()
    real_err = sys.stderr
    sys.stderr = err
    try:
        code = cli.run(list(argv), requester="paulo", out=out)
    finally:
        sys.stderr = real_err
    return code, out.getvalue(), err.getvalue()


def counts():
    with db.connect() as conn:
        audits = conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
        ops = conn.execute("SELECT COUNT(*) FROM lifecycle_operations").fetchone()[0]
    return audits, ops


def where():
    g = db.get_generator(g114["id"])
    return int(g["listen_port"]), int(g["modbus_unit"])


# 1) dry-run padrão.
before = counts()
code, out, _ = run("generator", "remap", "--id", "G-114", "--port", "15032", "--unit", "11")
plan = json.loads(out)
assert code == 0 and plan["mode"] == "dry-run" and plan["to"] == "reverse_tcp:15032/Unit 11", out
assert "retirada + provisionamento" in plan["rapid"], plan
assert counts() == before and where() == (15014, 1) and calls == []
print("Dry-run (padrão): plano validado, nada gravado nem enfileirado: OK")

# 2) Validações.
for argv, needle in (
    (("--id", "G-114", "--port", "70000", "--unit", "11"), "inválido"),
    (("--id", "G-114", "--port", "15032", "--unit", "0"), "inválido"),
    (("--id", "G-114", "--port", "15040", "--unit", "3"), "recusaria"),
    (("--id", "G-DIR", "--port", "15032", "--unit", "11"), "só para TCP reverso"),
    (("--id", "G-404", "--port", "15032", "--unit", "11"), "não encontrado"),
):
    code, _out, err = run("generator", "remap", *argv)
    assert code == cli.EXIT_INVALID and needle in err, (argv, code, err)
code, _out, err = run("generator", "remap", "--id", "G-114", "--port", "15032", "--unit", "11", "--confirm")
assert code == cli.EXIT_USAGE and "--reason" in err, (code, err)
assert counts() == before and where() == (15014, 1)
print("Validações (porta, Unit, conflito, transporte, gerador, --reason): recusadas sem gravar: OK")

# 3) Worker sem heartbeat.
code, _out, err = run("generator", "remap", "--id", "G-114", "--port", "15032", "--unit", "11",
                      "--confirm", "--reason", "teste de campo 10 min")
assert code == cli.EXIT_WORKER and "nada enfileirado" in err, (code, err)
assert counts() == before
print("Lifecycle worker sem heartbeat: --confirm recusado, nada enfileirado: OK")

# 4) --confirm.
alive.set()
# Espera o heartbeat existir: com um tempo fixo, em runner lento o CLI recusava (69) antes dele.
deadline = time.monotonic() + 30
while not cli._worker_alive()[0]:
    assert time.monotonic() < deadline, "worker simulado não gravou heartbeat em 30 s"
    time.sleep(0.05)
code, out, err = run("generator", "remap", "--id", "G-114", "--port", "15032", "--unit", "11",
                     "--confirm", "--reason", "teste de campo 10 min", "--poll", "0.05")
result = json.loads(out)
assert code == 0 and result["operation"]["status"] == "succeeded", (code, out, err)
assert where() == (15032, 11)
assert calls == [("deprovision", 15014, 1), ("provision", 15032, 11)], calls
audit_id = result["auditId"]
with db.connect() as conn:
    rows = [dict(r) for r in conn.execute(
        "SELECT id,actor,action,detail FROM audit_log WHERE id>=? ORDER BY id", (audit_id,)
    ).fetchall()]
actions = [r["action"] for r in rows]
for needed in ("cli_remap", "reconfigure_queued", "reconfigure", "cli_remap_result"):
    assert needed in actions, actions
assert all(r["actor"] == "cli:paulo" for r in rows if r["action"] != "update"), rows
detail = json.loads(rows[0]["detail"])
assert detail["from"]["listen_port"] == 15014 and detail["to"]["modbus_unit"] == 11
assert detail["reason"] == "teste de campo 10 min"
print(f"--confirm: G-114 15014/1 -> 15032/11 pela fila da API; auditoria {audit_id} (cli:paulo): OK")

# 5) --revert.
calls.clear()
code, out, _ = run("generator", "remap", "--revert", str(audit_id))
assert code == 0 and json.loads(out)["to"] == "reverse_tcp:15014/Unit 1" and where() == (15032, 11), out
code, out, err = run("generator", "remap", "--revert", str(audit_id), "--confirm",
                     "--reason", "fim do teste de 10 min", "--poll", "0.05")
assert code == 0, (code, out, err)
assert where() == (15014, 1) and calls == [("deprovision", 15032, 11), ("provision", 15014, 1)], calls
revert_audit = json.loads(out)["auditId"]
with db.connect() as conn:
    revert_detail = json.loads(conn.execute("SELECT detail FROM audit_log WHERE id=?", (revert_audit,)).fetchone()[0])
assert revert_detail["revertOf"] == audit_id
code, _out, err = run("generator", "remap", "--revert", str(audit_id), "--confirm", "--reason", "de novo")
assert code == cli.EXIT_REVERT and "nada foi feito" in err, (code, err)
code, _out, err = run("generator", "remap", "--revert", "1")
assert code == cli.EXIT_REVERT, (code, err)
print("--revert: volta a 15014/1 pelo mesmo caminho; reverter de novo / auditoria errada: recusado: OK")

# 5b) Q01 rev 63: remapeamento concorrente entre a checagem da CLI e a execução no worker.
code, out, err = run("generator", "remap", "--id", "G-114", "--port", "15032", "--unit", "11",
                     "--confirm", "--reason", "teste concorrente", "--poll", "0.05")
assert code == 0 and where() == (15032, 11), (code, out, err)
race_audit = json.loads(out)["auditId"]
real_enqueue = platform_store.enqueue_lifecycle_operation


def enqueue_after_concurrent_remap(*args, **kwargs):
    # Outro operador remapeia G-114 depois de a CLI conferir a auditoria e antes do worker.
    db.update_generator(g114["id"], {"listen_port": 15050, "modbus_unit": 12}, actor="outro",
                        allow_industrial_identity=True)
    return real_enqueue(*args, **kwargs)


platform_store.enqueue_lifecycle_operation = enqueue_after_concurrent_remap
calls.clear()
try:
    code, out, err = run("generator", "remap", "--revert", str(race_audit), "--confirm",
                         "--reason", "revert em corrida", "--poll", "0.05")
finally:
    platform_store.enqueue_lifecycle_operation = real_enqueue
operation = json.loads(out)["operation"]
assert code == cli.EXIT_FAILED and operation["status"] == "failed", (code, out, err)
assert "mudou" in operation["error"] and "nada foi feito" in operation["error"], operation
assert where() == (15050, 12) and calls == [], (where(), calls)  # nada sobrescrito, nada retirado
print("Revert com remapeamento concorrente: worker confere a identidade (CAS) e recusa; o "
      "remapeamento do outro operador fica intacto: OK")

# O worker confere mesmo sem a CLI: operação na fila com identidade esperada vencida.
platform_store.enqueue_lifecycle_operation(
    "cas-direto-0001", g114["id"], "reconfigure",
    {"operationId": "cas-direto-0001", "transport": "reverse_tcp", "ip": "", "listenPort": 15014,
     "modbusUnit": 1, "enabled": None, "confirmation": "RECONFIGURAR G-114",
     "expectedIdentity": {"transport": "reverse_tcp", "host": "", "listen_port": 15032, "modbus_unit": 11}},
    "teste", "administrador",
)
direct = cli._wait("cas-direto-0001", 10, 0.05)
assert direct["status"] == "failed" and "mudou" in direct["error"] and where() == (15050, 12), direct
db.update_generator(g114["id"], {"listen_port": 15014, "modbus_unit": 1}, actor="teste",
                    allow_industrial_identity=True)
print("Worker recusa operação com identidade esperada vencida (sem a CLI no meio): OK")

# 6) Provisionamento falha no alvo: rollback da API, operação failed.
calls.clear()
fail_provision_at["port"] = 15033
code, out, err = run("generator", "remap", "--id", "G-114", "--port", "15033", "--unit", "11",
                     "--confirm", "--reason", "teste de falha", "--poll", "0.05")
assert code == cli.EXIT_FAILED and json.loads(out)["operation"]["status"] == "failed", (code, out, err)
assert where() == (15014, 1) and g114["id"] in bindings, (where(), bindings)
print("Falha no provisionamento do alvo: operação failed (70), cadastro e binding restaurados: OK")

stop.set()
worker.join(5)

# 7) Root, env e ausência de caminho de comando.
try:
    cli.require_root_and_drop(geteuid=lambda: 1000)
    raise AssertionError("não root aceito")
except cli.CliError as exc:
    assert exc.code == cli.EXIT_NOT_ROOT
# Root: troca para o dono do banco (grupos, depois gid, depois uid) antes de abrir o SQLite.
drops = []
saved = {name: getattr(os, name, None) for name in ("setgroups", "setgid", "setuid")}
os.setgroups = lambda groups: drops.append(("groups", tuple(groups)))
os.setgid = lambda gid: drops.append(("gid", gid))
os.setuid = lambda uid: drops.append(("uid", uid))
real_stat = Path.stat
Path.stat = lambda self, *a, **k: type("St", (), {"st_uid": 997, "st_gid": 996})() if str(self) == os.environ["RC_DB_FILE"] else real_stat(self, *a, **k)
os.environ["SUDO_USER"] = "paulo"
try:
    assert cli.require_root_and_drop(geteuid=lambda: 0) == "paulo"
finally:
    Path.stat = real_stat
    for name, fn in saved.items():
        if fn is None:
            delattr(os, name)
        else:
            setattr(os, name, fn)
assert drops == [("groups", ()), ("gid", 996), ("uid", 997)], drops
env_file = Path(tmp.name) / "env"
env_file.write_text("# c\nRC_CLI_T1='a b|c&d'\nexport RC_CLI_T2=\"x\"\nRC_CLI_T3=$(touch pwned)\n", encoding="utf-8")
assert cli.load_env_file(str(env_file)) == 3
assert os.environ["RC_CLI_T1"] == "a b|c&d" and os.environ["RC_CLI_T2"] == "x"
assert os.environ["RC_CLI_T3"] == "$(touch pwned)" and not Path("pwned").exists()
source = Path(cli.__file__).read_text(encoding="utf-8")
for forbidden in ("import bridge", "from .bridge", "from . import bridge", "control", "ig4_prod"):
    assert forbidden not in source.split('"""', 2)[2], forbidden
print("Não root: 77; env lido sem shell; módulo sem bridge/control (nenhum comando a gerador): OK")
print("RC Geradores CLI generator remap (FAB-0110): OK")

# FAB-0133: "generator rename-tag" e a rota da API (processo separado).
import subprocess as _fab0133_subprocess  # noqa: E402

_fab0133 = _fab0133_subprocess.run(
    [sys.executable, str(Path(__file__).resolve().parent / "fab0133_api_rename_tag.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_fab0133_subprocess.PIPE,
    stderr=_fab0133_subprocess.STDOUT, text=True, timeout=300, check=False,
)
assert _fab0133.returncode == 0, _fab0133.stdout
print("Renomear tag API e CLI (FAB-0133): OK")

# FAB-0115 (4): "generator provision" pela mesma fila do worker (processo separado).
import subprocess as _fab0115_subprocess  # noqa: E402

_fab0115 = _fab0115_subprocess.run(
    [sys.executable, str(Path(__file__).resolve().parent / "cli_generator_provision.py")],
    cwd=Path(__file__).resolve().parents[1], stdout=_fab0115_subprocess.PIPE,
    stderr=_fab0115_subprocess.STDOUT, text=True, timeout=300, check=False,
)
assert _fab0115.returncode == 0, _fab0115.stdout
print("CLI generator provision (FAB-0115): OK")
