"""Fechamento de um comando industrial nas rotas HTTP (RCG-07 FAB-0089, Q01 B3 / E01 N08).

Depois que o pedido pode ter saído para a bridge, nada transforma o resultado em "falhou":
- 409 só para recusa: erro de gate/contrato (ValueError) ou CommandNotSentError (nenhum byte
  saiu), e commandState "rejected" informado pela bridge (nada escrito ou protocolo recusou);
- qualquer outra exceção do despacho = commandState "indeterminate" (HTTP 200, state
  "in_progress": a UI mostra "não repita" e confere o estado do gerador);
- falha ao gravar a auditoria depois do envio = commandState "indeterminate" + alerta
  (revisão Q01 05 / M01), preservando o estado informado em bridgeCommandState.
"""

import logging

from fastapi import HTTPException

from . import db
from .control import CommandNotSentError, classify_command_result

logger = logging.getLogger("rc.command")
AUDIT_ALERT = (
    "ALERTA: auditoria do comando não foi gravada; resultado tratado como indeterminado. "
    "Não repita: confira o estado do gerador."
)


def record_command_audit(actor: str, audit_action: str, generator_id: str, detail: str) -> bool:
    try:
        db.add_audit(actor, audit_action, "generator", generator_id, detail)
        return True
    except Exception as exc:  # auditoria nunca muda a decisão de recusa
        logger.critical("auditoria %s de %s não gravada: %s", audit_action, generator_id, exc)
        return False


def command_state_of(result: dict) -> str:
    """Mesma classificação da API (control.classify_command_result): um só critério."""
    return classify_command_result(result)


def _indeterminate(result: dict, original_state: str, reason: str, *, audited: bool) -> dict:
    return {
        **result,
        "ok": False,
        "commandState": "indeterminate",
        "bridgeCommandState": original_state,
        "state": "in_progress",
        "auditPersisted": audited,
        "reason": reason,
    }


def finalize_command(
    result: dict,
    *,
    actor: str,
    action: str,
    generator_id: str,
    audit_prefix: str = "",
    rejected_detail: str | None = None,
) -> dict:
    state = command_state_of(result)
    reason = result.get("reason") or result.get("error") or ""
    audited = record_command_audit(
        actor,
        f"command_{action}",
        generator_id,
        f"{audit_prefix}commandState={state}; accepted={result.get('accepted') is True}; {reason}",
    )
    if state == "rejected":
        # Recusa (nada escrito / protocolo recusou) continua recusa, com ou sem auditoria.
        raise HTTPException(
            status_code=409,
            detail=rejected_detail or reason or "Controlador recusou o comando",
        )
    if not audited:
        logger.critical("comando %s de %s: %s", action, generator_id, AUDIT_ALERT)
        return _indeterminate(result, state, AUDIT_ALERT, audited=False)
    return {**result, "commandState": state, "auditPersisted": True}


def command_dispatch_failure(
    exc: Exception,
    *,
    actor: str,
    action: str,
    generator_id: str,
    audit_prefix: str = "",
    rejected_detail: str | None = None,
) -> dict:
    """Exceção de send_homologated_command: recusa pré-envio (409) ou indeterminado (200)."""
    if isinstance(exc, (ValueError, CommandNotSentError)):
        record_command_audit(actor, f"command_{action}_failed", generator_id, f"{audit_prefix}{exc}")
        raise HTTPException(status_code=409, detail=rejected_detail or str(exc)) from exc
    reason = (
        f"Resultado indeterminado após o despacho ({type(exc).__name__}: {exc}). "
        "Não repita: confira o estado do gerador."
    )
    audited = record_command_audit(
        actor, f"command_{action}_indeterminate", generator_id, f"{audit_prefix}{reason}"
    )
    logger.error("comando %s de %s: %s", action, generator_id, reason)
    return _indeterminate(
        {"accepted": False, "action": action}, "unknown",
        reason if audited else f"{reason} {AUDIT_ALERT}", audited=audited,
    )
