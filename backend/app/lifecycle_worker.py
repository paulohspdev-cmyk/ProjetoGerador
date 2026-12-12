import asyncio
import signal
import time

from fastapi import HTTPException

from . import db, domain_store, platform_store
from .domain_routes import execute_lifecycle_operation

running = True


def failure_message(exc: BaseException) -> str:
    """FAB-0115 (1): nunca uma mensagem vazia. ``TimeoutError()`` tem ``str`` vazio e o registro
    trata erro vazio como sucesso: o revert 1761 do G-113 ficou ``succeeded`` com ``{}``."""
    if isinstance(exc, HTTPException):
        detail = str(exc.detail or "").strip()
        return detail or f"HTTP {exc.status_code}"
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else f"{type(exc).__name__} sem mensagem"


def incomplete_reason(kind: str, result) -> str:
    """FAB-0115 (1): sucesso só com resultado completo; devolve o motivo da recusa ou ''."""
    if not isinstance(result, dict) or not result:
        return "resultado vazio"
    if result.get("ok") is not True:
        return "resultado sem ok=true"
    steps = result.get("steps")
    if kind == "reconfigure" and result.get("changed"):
        if not isinstance(steps, dict) or not steps:
            return "reconfiguração sem registro dos passos"
        pending = [name for name, state in steps.items() if state not in {"done", "not_needed"}]
        if pending:
            return "passos não concluídos: " + ", ".join(f"{name}={steps[name]}" for name in pending)
    return ""


def process_item(item: dict) -> None:
    """Executa uma operação e grava o desfecho: falha sempre com mensagem, sucesso só completo."""
    operation_id = item["operationId"]
    try:
        result = asyncio.run(execute_lifecycle_operation(item))
    except Exception as exc:
        message = failure_message(exc)
        platform_store.touch_worker_heartbeat("lifecycle", "degraded", message)
        platform_store.finish_lifecycle_operation(operation_id, error=message)
        return
    reason = incomplete_reason(str(item.get("kind") or ""), result)
    if reason:
        message = f"operação incompleta ({reason}); estado industrial deve ser conferido antes de repetir"
        platform_store.touch_worker_heartbeat("lifecycle", "degraded", message)
        platform_store.finish_lifecycle_operation(operation_id, result=result if isinstance(result, dict) else None,
                                                  error=message)
        return
    platform_store.finish_lifecycle_operation(operation_id, result=result)


def stop(*_args):
    global running
    running = False


def main():
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    db.init_db()
    platform_store.init_platform_db()
    domain_store.init_domain_db()
    platform_store.touch_worker_heartbeat("lifecycle", "ok", "iniciado")
    last_heartbeat = time.monotonic()
    print("[lifecycle-worker] fila industrial rastreável iniciada", flush=True)
    while running:
        now = time.monotonic()
        if now - last_heartbeat >= 15:
            platform_store.touch_worker_heartbeat("lifecycle", "ok")
            last_heartbeat = now
        item = platform_store.claim_lifecycle_operation()
        if not item:
            time.sleep(1)
            continue
        process_item(item)
    platform_store.touch_worker_heartbeat("lifecycle", "stopped", "encerrado")
    print("[lifecycle-worker] finalizado", flush=True)


if __name__ == "__main__":
    main()
