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
print("FAB-0126 fuso de exibição: OK")
