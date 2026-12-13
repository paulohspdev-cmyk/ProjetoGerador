"""FAB-0126 (13): horário exibido no fuso da operação (America/Sao_Paulo), nunca o UTC do servidor.

Caso da auditoria FAB-0125: sessão criada às 04:45:29 locais e "Último acesso" mostrando 07:45:29
(UTC formatado como local). O processo deste teste roda com TZ=UTC, como a VM.
"""
import os
import time
from pathlib import Path
from tempfile import TemporaryDirectory

os.environ["TZ"] = "UTC"
if hasattr(time, "tzset"):
    time.tzset()
tmp = TemporaryDirectory(prefix="rc-tz-")
os.environ["RC_DATA_DIR"] = tmp.name
os.environ["RC_DB_FILE"] = str(Path(tmp.name) / "tz.db")

from app.local_time import format_local  # noqa: E402

# 2026-12-12 07:45:29 UTC = 04:45:29 em São Paulo (UTC-3, sem horário de verão)
EPOCH = 1797061529
assert time.strftime("%H:%M:%S", time.gmtime(EPOCH)) == "07:45:29"
assert format_local(EPOCH) == "12/12/2026 04:45:29", format_local(EPOCH)
assert format_local(EPOCH, "%H:%M") == "04:45"
# virada de dia: 02:10 UTC do dia 13 ainda é dia 12 em São Paulo
assert format_local(1797127800) == "12/12/2026 23:10:00", format_local(1797127800)
for empty in (None, 0, "", "x"):
    assert format_local(empty) is None, empty
print("1) epoch UTC formatado em America/Sao_Paulo (07:45 UTC = 04:45 local; virada de dia correta): OK")

from app import auth, main, reporting  # noqa: E402

for module in (auth, main, reporting):
    src = Path(module.__file__).read_text(encoding="utf-8")
    assert "time.localtime(" not in src.replace("time.localtime())", ""), module.__name__
assert "format_local(last_access)" in Path(auth.__file__).read_text(encoding="utf-8")
print("2) último acesso, data do backup e rótulo do relatório usam o fuso da operação: OK")
# R94-B1 (Q01 rev 94): fuso configurado inválido falha visível; só a base IANA ausente usa UTC-3
import subprocess  # noqa: E402
import sys  # noqa: E402

backend_dir = str(Path(__file__).resolve().parents[1])


def import_with(tz_name):
    env = {**os.environ, "RC_DISPLAY_TIMEZONE": tz_name, "PYTHONPATH": backend_dir}
    return subprocess.run(
        [sys.executable, "-c", "import app.local_time as m; print(m.format_local(1797061529))"],
        env=env, capture_output=True, text=True, timeout=60,
    )


for bad in ("Mars/Olympus", "America/Nao_Existe", "../etc/passwd"):
    proc = import_with(bad)
    assert proc.returncode != 0, (bad, proc.stdout)
    assert "RC_DISPLAY_TIMEZONE" in proc.stderr and bad in proc.stderr, proc.stderr[-400:]
print("3) RC_DISPLAY_TIMEZONE inválido derruba o import com mensagem clara (não vira UTC-3 em silêncio): OK")

from app import local_time  # noqa: E402
from zoneinfo import ZoneInfoNotFoundError  # noqa: E402


def missing(_name):
    raise ZoneInfoNotFoundError(_name)


fallback = local_time.resolve_display_zone("America/Sao_Paulo", loader=missing, available=lambda: set())
assert fallback.utcoffset(None).total_seconds() == -3 * 3600
for name, available in (("America/Sao_Paulo", lambda: {"UTC"}), ("Europe/Lisbon", lambda: set())):
    try:
        local_time.resolve_display_zone(name, loader=missing, available=available)
    except ValueError as exc:
        assert "RC_DISPLAY_TIMEZONE" in str(exc)
    else:
        raise AssertionError(f"{name}: deveria falhar")
print("4) UTC-3 fixo só para o padrão sem base IANA; base presente sem o fuso ou outro fuso sem base = erro: OK")

for bad_epoch in (float("nan"), float("inf"), float("-inf"), "nan", 1e300):
    assert format_local(bad_epoch) is None, bad_epoch
print("5) epoch NaN/inf/fora de faixa = None (sem exceção): OK")

import inspect  # noqa: E402

assert "except Exception" not in inspect.getsource(local_time), "except genérico"
print("6) sem except genérico em local_time: OK")
print("FAB-0126 fuso de exibição: OK")
