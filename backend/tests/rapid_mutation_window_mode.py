"""FAB-0106 A7 (auditoria FAB-0105): a janela de mutação Rapid é legível pela API e pelo worker.

O provision (User=root) grava /run/rc-geradores/rapid-mutation.json com _atomic_replace, que usa
mkstemp: arquivo NOVO = 0600 com dono root. A API e o worker (rcgeradores) recebiam
PermissionError, engolido em _mutation_window, e a janela do FAB-0097 R1 nunca era vista em
produção. Os testes passavam porque escritor e leitor eram o mesmo usuário.

Verifica: o arquivo novo recebe 0640 e o grupo do diretório (chamadas registradas em qualquer SO;
modo/grupo reais conferidos em POSIX); arquivo existente mantém modo/dono; leitura sem permissão
gera UM alerta em vez de silêncio.
"""

import contextlib
import io
import json
import os
import stat
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[2]
tmp = tempfile.TemporaryDirectory(prefix="rc-mutation-mode-")
root = Path(tmp.name)
run_dir = root / "run"
run_dir.mkdir()
os.environ["RC_DATA_DIR"] = str(root / "data")
os.environ["RC_DB_FILE"] = str(root / "data" / "mode.db")
os.environ["RC_RAPID_MUTATION_FILE"] = str(run_dir / "rapid-mutation.json")
sys.path.insert(0, str(REPO / "rapid" / "provisioning"))
sys.path.insert(0, str(REPO / "backend"))

import rapid_apply  # noqa: E402
import rapid_dat  # noqa: E402
from app import rapid  # noqa: E402

POSIX = os.name == "posix"
calls = {"fchmod": [], "fchown": []}
real_fchmod = os.fchmod
real_fchown = getattr(os, "fchown", None)


def spy_fchmod(fd, mode):
    calls["fchmod"].append(mode)
    return real_fchmod(fd, mode)


def spy_fchown(fd, uid, gid):
    calls["fchown"].append((uid, gid))
    if real_fchown is not None:
        return real_fchown(fd, uid, gid)
    return None


# 1) Janela nova: 0640 e grupo do diretório (o /run/rc-geradores é root:rcgeradores 0770).
dir_gid = run_dir.stat().st_gid
with patch.object(rapid_dat.os, "fchmod", spy_fchmod), \
        patch.object(rapid_dat.os, "fchown", spy_fchown, create=True):
    assert not rapid_apply.MUTATION_FILE.exists()
    with rapid_apply.mutation_window("g-1", "provision", "server+comm"):
        assert calls["fchmod"] == [0o640], f"arquivo novo sem modo legível pelo grupo: {calls}"
        assert calls["fchown"] == [(-1, dir_gid)], f"arquivo novo sem o grupo do diretório: {calls}"
        if POSIX:
            info = rapid_apply.MUTATION_FILE.stat()
            assert stat.S_IMODE(info.st_mode) == 0o640, oct(info.st_mode)
            assert info.st_gid == dir_gid, (info.st_gid, dir_gid)
        window = rapid._mutation_window()
        assert window is not None and window.get("generatorId") == "g-1", window
    assert not rapid_apply.MUTATION_FILE.exists(), "janela não foi encerrada"
print("janela de mutação nova: 0640 + grupo do diretório: OK")

# 2) Arquivo existente (BaseDAT/config) segue preservando modo e dono; sem new_file_mode,
#    arquivo novo continua 0600 (nada muda para os demais chamadores).
calls["fchmod"].clear()
calls["fchown"].clear()
existing = root / "existing.dat"
existing.write_bytes(b"old")
if POSIX:
    existing.chmod(0o644)
with patch.object(rapid_dat.os, "fchmod", spy_fchmod), \
        patch.object(rapid_dat.os, "fchown", spy_fchown, create=True):
    rapid_dat._atomic_replace(str(existing), b"new", new_file_mode=0o640)
    assert calls["fchmod"] == [stat.S_IMODE(existing.stat().st_mode)], calls  # modo anterior
    calls["fchmod"].clear()
    fresh = root / "fresh.dat"
    rapid_dat._atomic_replace(str(fresh), b"x")
    assert calls["fchmod"] == [], f"sem new_file_mode o arquivo novo não deve mudar: {calls}"
assert existing.read_bytes() == b"new"
if POSIX:
    assert stat.S_IMODE(existing.stat().st_mode) == 0o644
    assert stat.S_IMODE(fresh.stat().st_mode) == 0o600
print("arquivo existente preserva modo; demais chamadores inalterados: OK")

# O diretório do Rapid pode ser root:root. O leitor usa o grupo dos bindings.
if POSIX:
    source = root / "source.xml"
    target = root / "template.xml"
    source.write_bytes(b"<Modbus/>")
    with patch.dict(os.environ, {"RC_RAPID_BINDINGS": str(run_dir / "bindings.json")}):
        with patch.object(os, "fchown", wraps=os.fchown) as change_group:
            assert rapid_apply.copy_if_changed(source, target)
            assert change_group.call_args.args[1:] == (-1, run_dir.stat().st_gid)
        assert stat.S_IMODE(target.stat().st_mode) == 0o640
        assert target.stat().st_gid == run_dir.stat().st_gid
        assert not rapid_apply.copy_if_changed(source, target)
        target.chmod(0o644)
        source.write_bytes(b"<Updated/>")
        assert rapid_apply.copy_if_changed(source, target)
        assert stat.S_IMODE(target.stat().st_mode) == 0o644
    print("template novo legível pelo grupo de backup: OK")

# 3) Janela ilegível: um alerta (antes: silêncio) e None, sem repetir a cada leitura.
rapid_apply.MUTATION_FILE.write_text(json.dumps({"startedAt": 0, "deadline": 1}), encoding="utf-8")
out = io.StringIO()
with patch.object(Path, "read_text", side_effect=PermissionError(13, "Permission denied")), \
        contextlib.redirect_stdout(out):
    assert rapid._mutation_window() is None
    assert rapid._mutation_window() is None
alerts = [line for line in out.getvalue().splitlines() if "janela de mutação ilegível" in line]
assert len(alerts) == 1, out.getvalue()
print("janela ilegível gera um alerta: OK")

print("FAB-0106 A7 janela de mutação legível pela API/worker: OK")
