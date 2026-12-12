"""Journal de rollback das mutações do Rapid (FAB-0115 itens 2+3, Q01 rev 86).

O provision_service manda SIGTERM ao grupo no prazo e SIGKILL TERMINATE_GRACE depois. O rollback
em except/finally restaura vários arquivos; um SIGKILL no meio deixava BaseDAT/XML/bindings
misturados (parte nova, parte restaurada) sem ninguém para terminar. Agora:

- cada arquivo é restaurado de forma atômica (rapid_dat._atomic_replace: temp, fsync, rename,
  fsync do diretório). Um corte deixa o arquivo inteiro antigo ou inteiro novo, nunca meio escrito;
- ANTES da primeira escrita, o journal ``<STATE>/rollback-journal.json`` registra o backup, os
  pares (arquivo do backup -> alvo), os alvos que não existiam (apagar no rollback), o estado
  dos serviços e o rapid_device_num ANTERIOR do cadastro (Q01 rev 88: um corte depois do
  update/clear no banco e antes do commit deixava o cadastro com o valor novo e os arquivos
  antigos). É removido só quando a operação se consolida (commit) ou o rollback termina;
- a próxima provisão ou retirada começa por ``resume_pending``: se o journal ficou (processo
  morto no meio da mutação ou do rollback), refaz o rollback inteiro, de forma idempotente, e
  religa o Rapid antes de qualquer outra coisa.

ROLLBACK_BUDGET_SECONDS é o pior caso aceito do rollback em processo (restaurar até 6 arquivos e
enfileirar o reinício sem bloquear). O teste mede o real contra ele. TERMINATE_GRACE do
provision_service e TimeoutStopSec da unit de provisão precisam ficar acima dele, com folga.
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

from rapid_dat import _atomic_replace

ROLLBACK_BUDGET_SECONDS = 10.0


class RollbackIncomplete(RuntimeError):
    """Rollback (em processo ou retomado) que falhou ou não confere: o journal FICA para a próxima operação."""
JOURNAL_NAME = "rollback-journal.json"


def journal_path(state_dir: Path) -> Path:
    return Path(state_dir) / JOURNAL_NAME


def _write(path: Path, entry: dict) -> None:
    _atomic_replace(str(path), json.dumps(entry, ensure_ascii=False, indent=2).encode("utf-8"))


def begin(
    state_dir: Path,
    *,
    operation: str,
    generator_id: str,
    backup: Path,
    restore: list[tuple[str, Path]],
    delete: list[Path],
    service_state: dict | None = None,
    db_restore: dict | None = None,
) -> Path:
    """Grava o journal ANTES da primeira escrita da mutação."""
    path = journal_path(state_dir)
    _write(path, {
        "operation": operation,
        "generatorId": str(generator_id),
        "pid": os.getpid(),
        "startedAt": int(time.time()),
        "backup": str(backup),
        "restore": [[name, str(target)] for name, target in restore],
        "delete": [str(target) for target in delete],
        "serviceState": service_state,
        "db": db_restore,
    })
    return path


def note_service_state(state_dir: Path, service_state: dict | None) -> None:
    """Registra os serviços parados pela mutação (a retirada para o Rapid antes de escrever)."""
    path = journal_path(state_dir)
    entry = json.loads(path.read_text(encoding="utf-8"))
    entry["serviceState"] = service_state
    _write(path, entry)


def commit(state_dir: Path) -> None:
    """A mutação se consolidou (bindings e cadastro gravados). Um corte depois disso NÃO volta os
    arquivos; a retomada só religa os serviços que a mutação tinha parado."""
    path = journal_path(state_dir)
    if path.exists():
        entry = json.loads(path.read_text(encoding="utf-8"))
        entry["committed"] = True
        _write(path, entry)


def finish(state_dir: Path) -> None:
    """Commit, ou rollback concluído: nada a retomar."""
    journal_path(state_dir).unlink(missing_ok=True)


def apply_rollback(entry: dict) -> list[str]:
    """Restaura TODOS os alvos do backup (atômico por arquivo) e apaga os que não existiam.

    Idempotente: pode ser repetido depois de um corte em qualquer ponto.
    """
    backup = Path(entry["backup"])
    done: list[str] = []
    for name, target in entry.get("restore") or []:
        source = backup / name
        if source.exists():
            Path(target).parent.mkdir(parents=True, exist_ok=True)
            _atomic_replace(str(target), source.read_bytes())
            done.append(f"restored:{name}")
    for target in entry.get("delete") or []:
        path = Path(target)
        if path.exists():
            path.unlink()
            done.append(f"deleted:{path.name}")
    for _, target in entry.get("restore") or []:
        # Temporário de um _atomic_replace cortado antes do rename: o alvo ficou inteiro; só sobra lixo.
        for stale in Path(target).parent.glob(f".{Path(target).name}.*.tmp"):
            stale.unlink(missing_ok=True)
    return done


def verify(entry: dict, check_db=None) -> list[str]:
    """Confere o rollback: cada alvo byte a byte igual ao backup, os que não existiam ausentes e o cadastro
    com o rapid_device_num anterior. Devolve as divergências (vazio = completo)."""
    backup = Path(entry["backup"])
    problems = []
    for name, target in entry.get("restore") or []:
        source, path = backup / name, Path(target)
        if source.exists() and (not path.exists() or path.read_bytes() != source.read_bytes()):
            problems.append(f"{path.name} difere do backup")
    for target in entry.get("delete") or []:
        if Path(target).exists():
            problems.append(f"{Path(target).name} deveria ter sido apagado")
    if entry.get("db") and check_db is not None and not check_db(entry["db"]):
        problems.append(f"cadastro sem o rapid_device_num anterior ({entry['db'].get('rapidDeviceNum')})")
    return problems


def pending_problems(state_dir: Path, check_db=None) -> list[str]:
    return verify(json.loads(journal_path(state_dir).read_text(encoding="utf-8")), check_db)


def finish_after_rollback(state_dir: Path, *, check_db=None, error: BaseException | None = None,
                          original: BaseException | None = None) -> None:
    """Q01 rev 89: apaga o journal SÓ depois de um rollback completo e verificado.

    ``error`` é a falha do próprio rollback (restauração, banco ou serviços). Com falha ou divergência,
    o journal fica e sai RollbackIncomplete (rc != 0); a próxima provisão/retirada retoma."""
    path = journal_path(state_dir)
    entry = json.loads(path.read_text(encoding="utf-8"))
    problems = [f"{type(error).__name__}: {error}"] if error is not None else []
    problems += verify(entry, check_db)
    if problems:
        detail = "; ".join(problems) + (f"; falha original: {original}" if original is not None else "")
        raise RollbackIncomplete(
            f"rollback incompleto; journal mantido em {path} para a próxima provisão/retirada retomar: {detail}"
        ) from (error or original)
    finish(state_dir)


def resume_pending(state_dir: Path, *, restore_services, restart_all, restore_db=None, check_db=None) -> dict | None:
    """Retoma o rollback deixado por um processo morto. Sem journal, não faz nada.

    ``restore_db(db)`` devolve ao cadastro o rapid_device_num anterior (mutação não consolidada).
    ``restore_services(state)`` religa o que a mutação tinha parado. ``restart_all()`` recarrega
    server+comm com os arquivos restaurados, porque o corte pode ter vindo depois do reinício
    que carregou a configuração nova.
    """
    path = journal_path(state_dir)
    if not path.exists():
        return None
    entry = json.loads(path.read_text(encoding="utf-8"))
    committed = bool(entry.get("committed"))
    done = [] if committed else apply_rollback(entry)
    if not committed and entry.get("db") and restore_db is not None:
        restore_db(entry["db"])
        done.append(f"db:rapid_device_num={entry['db'].get('rapidDeviceNum')}")
    problems = [] if committed else verify(entry, check_db)
    if problems:  # journal fica; a operação atual não segue sobre um Rapid inconsistente
        raise RollbackIncomplete(f"retomada do rollback incompleta; journal mantido em {path}: " + "; ".join(problems))
    if entry.get("serviceState"):
        restore_services(entry["serviceState"])
    elif not committed:
        restart_all()
    finish(state_dir)
    report = {"resumedRollback": entry.get("operation"), "generatorId": entry.get("generatorId"),
              "pid": entry.get("pid"), "committed": committed, "files": done}
    print(json.dumps({"warning": "rollback interrompido retomado", **report}, ensure_ascii=False), file=sys.stderr)
    return report
