"""FAB-0126 (13): horários exibidos ao usuário sempre no fuso da operação (America/Sao_Paulo).

O servidor roda em UTC; ``time.localtime`` formatava "07:45" para um acesso feito às 04:45 locais.
Carimbos continuam gravados em epoch (UTC). Só a FORMATAÇÃO para exibição usa este fuso.
"""

from __future__ import annotations

import math
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones

DEFAULT_DISPLAY_TIMEZONE = "America/Sao_Paulo"
DISPLAY_TIMEZONE_NAME = (
    os.environ.get("RC_DISPLAY_TIMEZONE", DEFAULT_DISPLAY_TIMEZONE).strip() or DEFAULT_DISPLAY_TIMEZONE
)
# Brasília não tem horário de verão desde 2019: UTC-3 fixo é exato para São Paulo.
_SAO_PAULO_FIXED = timezone(timedelta(hours=-3), "BRT")


def resolve_display_zone(name, *, loader=ZoneInfo, available=available_timezones):
    """R94-B1 (Q01 rev 94): só a AUSÊNCIA da base IANA (ex.: Windows sem tzdata) com o fuso padrão
    usa o UTC-3 fixo. Nome configurado inválido, ou base presente sem o fuso, falha visível em vez de
    exibir horário errado em silêncio."""
    try:
        return loader(name)
    except ZoneInfoNotFoundError as exc:
        if name == DEFAULT_DISPLAY_TIMEZONE and not available():
            return _SAO_PAULO_FIXED
        raise ValueError(
            f"RC_DISPLAY_TIMEZONE={name!r} não encontrado na base IANA; corrija a configuração"
        ) from exc
    except ValueError as exc:  # chave malformada (ex.: caminho)
        raise ValueError(f"RC_DISPLAY_TIMEZONE={name!r} inválido: {exc}") from exc


DISPLAY_ZONE = resolve_display_zone(DISPLAY_TIMEZONE_NAME)


def format_local(epoch, fmt: str = "%d/%m/%Y %H:%M:%S") -> str | None:
    """Formata um epoch (segundos, UTC) no fuso de exibição; None se vazio/inválido."""
    try:
        value = float(epoch)
    except (TypeError, ValueError, OverflowError):
        return None
    if not value or not math.isfinite(value):
        return None
    try:
        moment = datetime.fromtimestamp(value, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):  # fora da faixa representável
        return None
    return moment.astimezone(DISPLAY_ZONE).strftime(fmt)
