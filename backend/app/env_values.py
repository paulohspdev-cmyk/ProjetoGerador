"""Leitura validada de números do ambiente (FAB-0109 M16).

``float(os.environ[...])`` sem validação derrubava o import com "abc" e aceitava inf/nan, que
viravam prazos sem fim (ou OverflowError em wait/join). Aqui: inválido ou não finito volta ao
padrão, com um alerta por variável e valor; o resultado fica sempre em [low, high].
"""

from __future__ import annotations

import logging
import math
import os

LOG = logging.getLogger("rc.env")
_WARNED: set[tuple[str, str]] = set()


def env_float(name: str, default: float, low: float, high: float) -> float:
    raw = os.environ.get(name)
    value = float(default)
    if raw is not None and raw.strip():
        try:
            parsed = float(raw)
        except ValueError:
            parsed = math.nan
        if math.isfinite(parsed):
            value = parsed
        elif (name, raw) not in _WARNED:
            _WARNED.add((name, raw))
            LOG.warning("%s=%r inválido ou não finito; usando %g", name, raw, default)
    return min(float(high), max(float(low), value))
