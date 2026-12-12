"""FAB-0126 (13): horários exibidos ao usuário sempre no fuso da operação (America/Sao_Paulo).

O servidor roda em UTC; ``time.localtime`` formatava "07:45" para um acesso feito às 04:45 locais.
Carimbos continuam gravados em epoch (UTC). Só a FORMATAÇÃO para exibição usa este fuso.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

DISPLAY_TIMEZONE_NAME = os.environ.get("RC_DISPLAY_TIMEZONE", "America/Sao_Paulo").strip() or "America/Sao_Paulo"


def _display_zone():
    try:
        from zoneinfo import ZoneInfo

        return ZoneInfo(DISPLAY_TIMEZONE_NAME)
    except Exception:  # noqa: BLE001 - sem base IANA (ex.: Windows sem tzdata)
        # Brasília não tem horário de verão desde 2019: UTC-3 fixo é exato para São Paulo.
        return timezone(timedelta(hours=-3), "BRT")


DISPLAY_ZONE = _display_zone()


def format_local(epoch, fmt: str = "%d/%m/%Y %H:%M:%S") -> str | None:
    """Formata um epoch (segundos, UTC) no fuso de exibição; None se vazio/inválido."""
    try:
        value = float(epoch)
    except (TypeError, ValueError, OverflowError):
        return None
    if not value:
        return None
    return datetime.fromtimestamp(value, tz=timezone.utc).astimezone(DISPLAY_ZONE).strftime(fmt)
