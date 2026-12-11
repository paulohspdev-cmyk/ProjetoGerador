"""FAB-0109 M2: auditoria do modo de validação em campo fora do event loop da bridge.

Defeito (FAB-0105 M2): authorize_command_write() rodava db.add_audit SÍNCRONO no loop, dentro
do remote_lock, com timeout=15 do SQLite. Com o banco travado por outro processo, o loop inteiro
da bridge (todas as portas, leituras Rapid, admissão) parava até 15 s (contraria o H08).

Agora os executores chamam ``await authorize_command_write_async()``: a auditoria vai para a fila
de prioridade da thread de persistência. Verificações:
  1) banco travado por 1,5 s (lock EXCLUSIVO real noutra conexão): a autorização espera, a
     auditoria é gravada, e o loop segue (atraso máximo da sonda < 150 ms);
  2) a janela que vence durante a auditoria assíncrona: nada autorizado;
  3) fila de prioridade cheia: PermissionError (nada escrito);
  4) os 5 executores reais aguardam a versão assíncrona (nenhum chama a síncrona).
"""

import asyncio
import inspect
import os
import sqlite3
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

tmp = tempfile.TemporaryDirectory(prefix="rc-m2-", ignore_cleanup_errors=True)
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "m2.db")

from app import bridge, db  # noqa: E402
from app.controller_library import pack_for_model  # noqa: E402

db.init_db()
BASEBOX = {"id": "gen-basebox", "tag": "G-BB", "controller_model": "InteliGen NT BaseBox",
           "listen_port": 502, "modbus_unit": 1}
PACK = pack_for_model("InteliGen NT BaseBox")


def window(seconds: float) -> None:
    expiry = datetime.fromtimestamp(int(time.time() + seconds), timezone.utc)
    os.environ["RC_FIELD_VALIDATION_WINDOWS"] = f"gen-basebox@{expiry.strftime('%Y-%m-%dT%H:%M:%SZ')}"


def audits() -> int:
    with db.connect() as conn:
        return conn.execute(
            "SELECT COUNT(*) FROM audit_log WHERE action='command_start_field_validation_mode'"
        ).fetchone()[0]


def hold_write_lock(seconds: float, ready: threading.Event) -> None:
    conn = sqlite3.connect(db.DB_FILE, timeout=1, isolation_level=None)
    conn.execute("BEGIN EXCLUSIVE")
    ready.set()
    time.sleep(seconds)
    conn.execute("COMMIT")
    conn.close()


async def probe(stop: asyncio.Event, lags: list) -> None:
    while not stop.is_set():
        start = time.monotonic()
        await asyncio.sleep(0.05)
        lags.append(time.monotonic() - start - 0.05)


async def main() -> None:
    # 1) SQLite travado por 1,5 s: a autorização espera; o loop não.
    window(3600)
    before = audits()
    ready = threading.Event()
    locker = threading.Thread(target=hold_write_lock, args=(1.5, ready))
    locker.start()
    ready.wait(5)
    stop, lags = asyncio.Event(), []
    probe_task = asyncio.create_task(probe(stop, lags))
    started = time.monotonic()
    with bridge.command_authorization_scope(PACK, "start", BASEBOX):
        decision = await bridge.authorize_command_write_async()
    waited = time.monotonic() - started
    stop.set()
    await probe_task
    locker.join()
    assert decision["mode"] == "field_validation", decision
    assert audits() == before + 1
    assert waited >= 1.0, waited  # esperou o banco (a auditoria vem antes da escrita)
    assert max(lags) < 0.15, max(lags)
    print(f"Banco travado 1,5 s: autorização esperou {waited:.2f} s, auditoria gravada, atraso "
          f"máximo do loop {max(lags) * 1000:.0f} ms: OK")

    # 2) Janela vence durante a auditoria assíncrona: nada autorizado.
    window(1)
    real_add = db.add_audit

    def slow_audit(*args, **kwargs):
        time.sleep(1.6)
        return real_add(*args, **kwargs)

    bridge.db.add_audit = slow_audit
    try:
        with bridge.command_authorization_scope(PACK, "start", BASEBOX):
            await bridge.authorize_command_write_async()
        raise AssertionError("janela vencida durante a auditoria não pode autorizar")
    except PermissionError as exc:
        assert "venceu durante a autorização" in str(exc), exc
    finally:
        bridge.db.add_audit = real_add
    print("Janela que vence durante a auditoria assíncrona: nada autorizado: OK")

    # 3) Fila de prioridade cheia: PermissionError, nada escrito.
    window(3600)
    real_submit = bridge.persistence.submit_priority

    def full(*args, **kwargs):
        raise bridge.PersistenceQueueFull("cheia (teste)")

    bridge.persistence.submit_priority = full
    try:
        with bridge.command_authorization_scope(PACK, "start", BASEBOX):
            await bridge.authorize_command_write_async()
        raise AssertionError("fila cheia não pode autorizar")
    except PermissionError as exc:
        assert "não registrado na auditoria" in str(exc), exc
    finally:
        bridge.persistence.submit_priority = real_submit
    os.environ.pop("RC_FIELD_VALIDATION_WINDOWS", None)
    print("Fila de persistência cheia: comando bloqueado (auditoria obrigatória): OK")


asyncio.run(main())

for function in (bridge.BridgePort.ig200_command, bridge.BridgePort.ig4_command,
                 bridge.BridgePort.icnt_command, bridge.il4_amf25_command,
                 bridge.ignt_basebox_command):
    source = inspect.getsource(function)
    assert "await authorize_command_write_async()" in source, function.__name__
    assert "authorize_command_write()" not in source, function.__name__
print("Os 5 executores aguardam a autorização assíncrona: OK")
print("RC Geradores auditoria de comando fora do event loop (FAB-0109 M2): OK")
