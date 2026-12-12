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
  morto, rollback que falhou ou recarga não confirmada), refaz o rollback inteiro, de forma
  idempotente, e religa/recarrega o Rapid CONFIRMANDO, antes de qualquer outra coisa.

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
JOURNAL_NAME = "rollback-journal.json"


class RollbackIncomplete(RuntimeError):
    """Rollback (em processo ou retomado) que falhou ou não confere: o journal FICA para a próxima operação.

    Regra (Q01 rev 90): qualquer exceção ou verificação negativa no caminho de rollback/recarga
    mantém o journal; só um rollback completo, verificado e com o Rapid confirmado o apaga."""


def journal_path(state_dir: Path) -> Path:
    return Path(state_dir) / JOURNAL_NAME


def load(state_dir: Path) -> dict:
    return json.loads(journal_path(state_dir).read_text(encoding="utf-8"))


def _write(path: Path, entry: dict) -> None:
    _atomic_replace(str(path), json.dumps(entry, ensure_ascii=False, indent=2).encode("utf-8"))


def _restore_one(source: Path, target: Path) -> None:
    """Restauração atômica de um arquivo (temp, fsync, rename, fsync do diretório)."""
    target.parent.mkdir(parents=True, exist_ok=True)
    _atomic_replace(str(target), source.read_bytes())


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
    """Grava o journal ANTES da primeira escrita da mutação.

    Registra, por alvo, se ele existia: existia -> o backup TEM de existir e ser idêntico, senão a
    mutação é recusada aqui, sem nada alterado; não existia -> o rollback o apaga."""
    backup = Path(backup)
    pairs = []
    for name, target in restore:
        target, source = Path(target), backup / name
        present = target.exists()
        if present and (not source.exists() or source.read_bytes() != target.read_bytes()):
            raise RollbackIncomplete(f"backup ausente ou diferente para {target} ({source}); mutação recusada, nada alterado")
        pairs.append([name, str(target), present])
    path = journal_path(state_dir)
    _write(path, {
        "operation": operation,
        "generatorId": str(generator_id),
        "pid": os.getpid(),
        "startedAt": int(time.time()),
        "backup": str(backup),
        "restore": pairs,
        "delete": [str(target) for target in delete],
        "serviceState": service_state,
        "reload": None,
        "db": db_restore,
    })
    return path


def _update(state_dir: Path, **fields) -> None:
    path = journal_path(state_dir)
    entry = json.loads(path.read_text(encoding="utf-8"))
    entry.update(fields)
    _write(path, entry)


def note_service_state(state_dir: Path, service_state: dict | None) -> None:
    """Registra os serviços parados pela mutação (a retirada para o Rapid antes de escrever)."""
    _update(state_dir, serviceState=service_state)


def note_reload(state_dir: Path, scope: str, pre_active: dict) -> None:
    """Antes do reinício que carrega a configuração nova: escopo e quem estava ativo. Daqui em diante o
    rollback precisa recarregar o Rapid com a configuração anterior e confirmar que voltou."""
    _update(state_dir, reload={"scope": scope, "preActive": pre_active})


def commit(state_dir: Path) -> None:
    """A mutação se consolidou (bindings e cadastro gravados). Um corte depois disso NÃO volta os
    arquivos; a retomada só religa os serviços que a mutação tinha parado."""
    _update(state_dir, committed=True)


def finish(state_dir: Path) -> None:
    """Commit, ou rollback concluído e confirmado: nada a retomar."""
    journal_path(state_dir).unlink(missing_ok=True)


def _pairs(entry: dict):
    for item in entry.get("restore") or []:
        name, target = item[0], Path(item[1])
        present = bool(item[2]) if len(item) > 2 else True  # sem a marca: estrito (backup obrigatório)
        yield name, target, present


def apply_rollback(entry: dict) -> list[str]:
    """Restaura TODOS os alvos do backup (atômico por arquivo) e apaga os que não existiam.

    Idempotente. Backup AUSENTE de um alvo que existia = RollbackIncomplete (nunca "pula")."""
    backup = Path(entry["backup"])
    done: list[str] = []
    missing = [str(backup / name) for name, _target, present in _pairs(entry) if present and not (backup / name).exists()]
    if missing:
        raise RollbackIncomplete("backup ausente: " + ", ".join(missing))
    for name, target, present in _pairs(entry):
        if present:
            _restore_one(backup / name, target)
            done.append(f"restored:{name}")
        elif target.exists():
            target.unlink()
            done.append(f"deleted:{target.name}")
    for target in entry.get("delete") or []:
        path = Path(target)
        if path.exists():
            path.unlink()
            done.append(f"deleted:{path.name}")
    for _name, target, _present in _pairs(entry):
        # Temporário de um _atomic_replace cortado antes do rename: o alvo ficou inteiro; só sobra lixo.
        for stale in target.parent.glob(f".{target.name}.*.tmp"):
            stale.unlink()
    return done


def verify(entry: dict, check_db=None) -> list[str]:
    """Confere o rollback: alvos que existiam byte a byte iguais ao backup (backup ausente é divergência),
    os que não existiam ausentes e o cadastro com o rapid_device_num anterior."""
    backup = Path(entry["backup"])
    problems = []
    for name, target, present in _pairs(entry):
        source = backup / name
        if present:
            if not source.exists():
                problems.append(f"backup ausente para {target.name}")
            elif not target.exists() or target.read_bytes() != source.read_bytes():
                problems.append(f"{target.name} difere do backup")
        elif target.exists():
            problems.append(f"{target.name} não existia e deveria ter sido apagado")
    for target in entry.get("delete") or []:
        if Path(target).exists():
            problems.append(f"{Path(target).name} deveria ter sido apagado")
    if entry.get("db") and check_db is not None and not check_db(entry["db"]):
        problems.append(f"cadastro sem o rapid_device_num anterior ({entry['db'].get('rapidDeviceNum')})")
    return problems


def finish_after_rollback(state_dir: Path, *, check_db=None, error: BaseException | None = None,
                          original: BaseException | None = None) -> None:
    """Apaga o journal SÓ depois de um rollback completo, verificado e com o Rapid confirmado.

    ``error`` é qualquer falha do caminho de rollback/recarga (restauração, banco, reinício que
    falhou, serviço não ativo, reinício só enfileirado). Com erro ou divergência: journal fica e sai
    RollbackIncomplete (rc != 0); a próxima provisão/retirada retoma."""
    path = journal_path(state_dir)
    problems = [f"{type(error).__name__}: {error}"] if error is not None else []
    try:
        problems += verify(load(state_dir), check_db)
    except Exception as exc:  # noqa: BLE001 - verificação que falha também é negativa
        problems.append(f"verificação falhou: {type(exc).__name__}: {exc}")
    if problems:
        detail = "; ".join(problems) + (f"; falha original: {original}" if original is not None else "")
        raise RollbackIncomplete(
            f"rollback incompleto; journal mantido em {path} para a próxima provisão/retirada retomar: {detail}"
        ) from (error or original)
    finish(state_dir)


def resume_pending(state_dir: Path, *, reload, restore_db=None, check_db=None) -> dict | None:
    """Retoma o rollback deixado por um processo morto (ou que falhou). Sem journal, não faz nada.

    Não consolidado: restaura os arquivos (estrito), devolve o cadastro, verifica. Depois, nos dois
    casos, ``reload(entry, committed)`` religa/recarrega o Rapid e CONFIRMA (levanta se não
    conseguir). Qualquer exceção sai daqui com o journal intacto."""
    path = journal_path(state_dir)
    if not path.exists():
        return None
    entry = load(state_dir)
    committed = bool(entry.get("committed"))
    done = [] if committed else apply_rollback(entry)
    if not committed and entry.get("db") and restore_db is not None:
        restore_db(entry["db"])
        done.append(f"db:rapid_device_num={entry['db'].get('rapidDeviceNum')}")
    problems = [] if committed else verify(entry, check_db)
    if problems:  # journal fica; a operação atual não segue sobre um Rapid inconsistente
        raise RollbackIncomplete(f"retomada do rollback incompleta; journal mantido em {path}: " + "; ".join(problems))
    reload(entry, committed)
    finish(state_dir)
    report = {"resumedRollback": entry.get("operation"), "generatorId": entry.get("generatorId"),
              "pid": entry.get("pid"), "committed": committed, "files": done}
    print(json.dumps({"warning": "rollback interrompido retomado", **report}, ensure_ascii=False), file=sys.stderr)
    return report
