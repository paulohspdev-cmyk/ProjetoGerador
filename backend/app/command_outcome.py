"""Fechamento de um comando industrial nas rotas HTTP (RCG-07 FAB-0089, Q01 B3 / E01 N08).

Depois que send_homologated_command devolve, o comando pode ter sido escrito no controlador.
Daqui em diante nada pode transformar esse resultado em "falhou":
- falha ao gravar a auditoria só é informada (auditPersisted=false), nunca vira 409/500;
- só commandState "rejected" responde 409; sent/indeterminate/expired respondem 200 com
  state "in_progress" (a UI mostra "não repita" e confere o estado do gerador).
"""

import logging

from fastapi import HTTPException

from . import db

logger = logging.getLogger("rc.command")


def record_command_audit(actor: str, audit_action: str, generator_id: str, detail: str) -> bool:
    try:
        db.add_audit(actor, audit_action, "generator", generator_id, detail)
        return True
    except Exception as exc:  # auditoria nunca muda o estado do comando
        logger.error("auditoria %s de %s não gravada: %s", audit_action, generator_id, exc)
        return False


def command_state_of(result: dict) -> str:
    state = str(result.get("commandState") or "")
    if state:
        return state
    # Resposta sem commandState (versão antiga): só "aceito" ou "em andamento" não são recusa.
    if result.get("state") == "in_progress":
        return "sent"
    if result.get("accepted"):
        return "confirmed" if result.get("feedback_confirmed") else "expired"
    return "rejected"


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
        f"{audit_prefix}commandState={state}; accepted={bool(result.get('accepted'))}; {reason}",
    )
    result = {**result, "commandState": state, "auditPersisted": audited}
    if state == "rejected":
        raise HTTPException(
            status_code=409,
            detail=rejected_detail or reason or "Controlador recusou o comando",
        )
    return result
