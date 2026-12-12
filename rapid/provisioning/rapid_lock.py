"""Lock de arquivo das mutações do Rapid entre PROCESSOS (FAB-0115 item 5, Q01 rev 86).

O provision_service serializa provisão e retirada com um asyncio.Lock interno, que nenhum outro
processo alcança. Por isso o comando manual de remoção de Line/Device órfão podia validar,
uma provisão mudar bindings ou BaseDAT no meio, e ele apagar uma linha que tinha passado a ser
válida. Este lock (flock exclusivo em arquivo) é tomado pelos scripts de provisão, de retirada e
de remoção de órfão. Quem o segura revalida tudo dentro dele antes de escrever.

Arquivo: RC_RAPID_PROVISION_LOCK, ou ``rapid-provision.lock`` no diretório da janela de mutação
(/run/rc-geradores). Espera: RC_RAPID_PROVISION_LOCK_WAIT (padrão 45 s, faixa 0–600). O padrão
cabe no prazo de 90 s do serviço privilegiado. Esgotada a espera, a operação falha sem alterar
nada.
"""

from __future__ import annotations

import os
import time
from contextlib import contextmanager
from pathlib import Path

try:
    import fcntl  # produção (Linux)
except ImportError:  # pragma: no cover - Windows, só desenvolvimento e testes
    fcntl = None
    import msvcrt


def _wait_seconds() -> float:
    try:
        value = float(os.environ.get("RC_RAPID_PROVISION_LOCK_WAIT", "") or 45.0)
    except ValueError:
        return 45.0
    if value != value or value in (float("inf"), float("-inf")):
        return 45.0
    return min(600.0, max(0.0, value))


def lock_path() -> Path:
    explicit = os.environ.get("RC_RAPID_PROVISION_LOCK")
    if explicit:
        return Path(explicit)
    mutation = Path(os.environ.get("RC_RAPID_MUTATION_FILE", "/run/rc-geradores/rapid-mutation.json"))
    return mutation.parent / "rapid-provision.lock"


class RapidLockBusy(RuntimeError):
    """Outra mutação do Rapid segura o lock além da espera permitida; nada foi alterado."""


def _try_lock(fd: int) -> bool:
    try:
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        return True
    except (BlockingIOError, PermissionError, OSError):
        return False


def _unlock(fd: int) -> None:
    if fcntl is not None:
        fcntl.flock(fd, fcntl.LOCK_UN)
    else:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


@contextmanager
def rapid_mutation_lock(label: str, wait: float | None = None):
    path = lock_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_RDWR | os.O_CREAT, 0o640)
    try:
        deadline = time.monotonic() + (_wait_seconds() if wait is None else max(0.0, wait))
        while not _try_lock(fd):
            if time.monotonic() >= deadline:
                raise RapidLockBusy(
                    f"{label}: outra mutação do Rapid em andamento (lock {path}); nada foi alterado"
                )
            time.sleep(0.1)
        try:
            yield path
        finally:
            _unlock(fd)
    finally:
        os.close(fd)
