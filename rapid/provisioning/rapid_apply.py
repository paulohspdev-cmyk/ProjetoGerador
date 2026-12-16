"""Aplicação de mutações no Rapid SCADA com parada mínima (FAB-0097 R1).

Antes, provisionar ou reconciliar UM gerador parava Server e Comm do parque inteiro ANTES de
escrever qualquer arquivo e só religava no fim (FAB-0096 A4, E02 B3). Agora:

1. os arquivos são escritos com os serviços rodando, cada um de forma atômica
   (temporário + fsync + os.replace + fsync do diretório). Server e Comm leem a configuração na
   partida; a escrita atômica garante que qualquer leitor veja o arquivo antigo OU o novo inteiro;
2. o escopo do reinício sai da comparação dos arquivos com o backup:
   - nada mudou                         -> nenhum serviço é tocado;
   - só ScadaCommConfig.xml/template    -> só o Comm reinicia (o Server segue servindo);
   - BaseDAT (commline/device/cnl.dat)  -> Server e depois Comm (o Server carrega a base na
     partida; reinício sem parada da base não foi verificado no Rapid 6 e não é presumido);
3. o reinício usa ``systemctl try-restart``: serviço parado pelo operador continua parado;
4. durante o reinício o provisionador publica uma janela de mutação anunciada e com prazo
   (RC_RAPID_MUTATION_FILE). O overlay usa a janela para não transformar a parada planejada em
   falha do parque: os demais geradores seguem pelas amostras já coletadas, com a regra normal
   de idade (nada velho aparece como atual);
5. falha ao reiniciar: os arquivos voltam do backup (atomicamente) e o mesmo escopo é reiniciado
   de novo para recarregar a configuração anterior.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import xml.etree.ElementTree as ET
from pathlib import Path

from rapid_dat import _atomic_replace
from service_guard import COMM_SERVICE, SERVER_SERVICE, TerminatedBySignal, _active_state, run_comm_bounded

SCOPE_NONE = "none"
SCOPE_COMM = "comm"
SCOPE_SERVER_COMM = "server+comm"
_SCOPE_SERVICES = {
    SCOPE_NONE: (),
    SCOPE_COMM: (COMM_SERVICE,),
    SCOPE_SERVER_COMM: (SERVER_SERVICE, COMM_SERVICE),
}

MUTATION_FILE = Path(
    os.environ.get("RC_RAPID_MUTATION_FILE", "/run/rc-geradores/rapid-mutation.json")
)
# Teto da janela anunciada; o overlay ignora janela vencida ou maior que isto.
MUTATION_MAX_SECONDS = 120
MUTATION_FILE_MODE = 0o640  # dono root (provision), grupo rcgeradores (API e worker leem)
SERVER_SETTLE_SECONDS = float(os.environ.get("RC_RAPID_SERVER_SETTLE_SECONDS", "2"))


def _canonical_xml(data: bytes) -> str:
    return ET.canonicalize(xml_data=data.decode("utf-8-sig"), strip_text=True)


def xml_bytes(tree) -> bytes:
    ET.indent(tree, space="  ")
    data = ET.tostring(tree.getroot(), encoding="utf-8", xml_declaration=True)
    ET.fromstring(data)  # valida antes de qualquer substituição
    return data


def write_xml_if_changed(tree, path: Path) -> bool:
    """Grava o XML atomicamente só se o conteúdo (canônico) mudou. Devolve se gravou."""
    data = xml_bytes(tree)
    try:
        current = Path(path).read_bytes()
    except FileNotFoundError:
        current = None
    if current is not None:
        try:
            if _canonical_xml(current) == _canonical_xml(data):
                return False
        except ET.ParseError:
            pass  # arquivo atual ilegível: substitui pelo válido
    _atomic_replace(str(path), data)
    ET.parse(path)
    return True


def copy_if_changed(src: Path, dst: Path) -> bool:
    data = Path(src).read_bytes()
    try:
        if Path(dst).read_bytes() == data:
            return False
    except FileNotFoundError:
        pass
    # O backup roda com o grupo dos bindings. Config pode pertencer a root:root.
    bindings = Path(os.environ.get("RC_RAPID_BINDINGS", "/var/lib/rc-geradores/rapid-bindings.json"))
    gid = bindings.parent.stat().st_gid if not Path(dst).exists() else None
    _atomic_replace(str(dst), data, new_file_mode=0o640, new_file_gid=gid)
    return True


def restore_file(backup_file: Path, target: Path) -> None:
    _atomic_replace(str(target), Path(backup_file).read_bytes())


def _same_bytes(path: Path, backup_file: Path) -> bool:
    exists, backed = Path(path).exists(), Path(backup_file).exists()
    if exists != backed:
        return False
    if not exists:
        return True
    return Path(path).read_bytes() == Path(backup_file).read_bytes()


def restart_scope(backup: Path, dat_files: list[Path], comm_files: list[Path]) -> str:
    """Escopo mínimo pelo que realmente mudou em disco em relação ao backup."""
    if any(not _same_bytes(path, backup / path.name) for path in dat_files):
        return SCOPE_SERVER_COMM
    if any(not _same_bytes(path, backup / path.name) for path in comm_files):
        return SCOPE_COMM
    return SCOPE_NONE


def _systemctl(action: str, service: str) -> None:
    subprocess.run(["systemctl", action, service], check=True, capture_output=True, text=True)


def restart_services(scope: str, *, no_block: bool = False) -> list[str]:
    """Reinicia só os serviços do escopo, e só se já estavam rodando (try-restart).

    FAB-0115: o Comm usa prazo próprio (service_guard.run_comm_bounded); ``no_block`` (limpeza
    após sinal) só enfileira os jobs, sem esperar: o processo recebe SIGKILL logo depois.
    """
    services = _SCOPE_SERVICES[scope]
    done: list[str] = []
    for service in services:
        if no_block:
            subprocess.run(["systemctl", "--no-block", "try-restart", service], check=False,
                           capture_output=True, text=True)
            done.append(service)
            continue
        if service == COMM_SERVICE:
            run_comm_bounded("try-restart")
        else:
            _systemctl("try-restart", service)
        done.append(service)
        if service == SERVER_SERVICE and len(services) > 1:
            time.sleep(SERVER_SETTLE_SECONDS)
    return done


def active_services(scope: str) -> dict[str, bool]:
    return {service: _active_state(service) == "active" for service in _SCOPE_SERVICES[scope]}


def reload_previous(scope: str, pre_active: dict, *, no_block: bool = False) -> bool:
    """Rollback (FAB-0115, Q01 rev 90): recarrega a configuração anterior nos serviços do escopo que
    estavam ativos antes da mutação e CONFIRMA que voltaram ativos.

    ``restart`` (não try-restart): um serviço que caiu com a configuração nova também volta.
    Falha de reinício ou serviço não ativo depois -> exceção. ``no_block`` (limpeza após sinal) só
    enfileira e devolve False: recarga NÃO confirmada (o journal fica e a retomada confirma)."""
    services = [service for service in _SCOPE_SERVICES[scope] if pre_active.get(service)]
    for service in services:
        if no_block:
            subprocess.run(["systemctl", "--no-block", "restart", service], check=False,
                           capture_output=True, text=True)
            continue
        if service == COMM_SERVICE:
            run_comm_bounded("restart")
        else:
            _systemctl("restart", service)
        if service == SERVER_SERVICE and len(services) > 1:
            time.sleep(SERVER_SETTLE_SECONDS)
    if no_block:
        return False
    down = [service for service in services if _active_state(service) != "active"]
    if down:
        raise RuntimeError(f"configuração anterior recarregada, mas serviço não ativo: {', '.join(down)}")
    return True


class mutation_window:
    """Janela de mutação anunciada ao overlay (arquivo JSON, gravação atômica, com prazo)."""

    def __init__(self, generator_id: str, operation: str, scope: str, seconds: float = 60.0):
        self.payload = {
            "generatorId": str(generator_id),
            "operation": operation,
            "scope": scope,
            "services": list(_SCOPE_SERVICES[scope]),
        }
        self.seconds = max(1.0, min(float(seconds), float(MUTATION_MAX_SECONDS)))

    def __enter__(self):
        now = time.time()
        payload = {**self.payload, "startedAt": now, "deadline": now + self.seconds}
        # FAB-0106 A7: lida pela API/worker (rcgeradores); 0640 + grupo do /run/rc-geradores.
        _atomic_replace(
            str(MUTATION_FILE), json.dumps(payload).encode("utf-8"), new_file_mode=MUTATION_FILE_MODE
        )
        return self

    def __exit__(self, *_exc):
        try:
            MUTATION_FILE.unlink()
        except FileNotFoundError:
            pass
        return False


def apply_with_minimal_restart(
    *,
    generator_id: str,
    operation: str,
    backup: Path,
    dat_files: list[Path],
    comm_files: list[Path],
    restore,
    on_restart=None,
) -> dict:
    """Reinicia o mínimo para aplicar o que mudou. ``restore()`` repõe os arquivos do backup.

    Falha no reinício: repõe os arquivos, reinicia o mesmo escopo para recarregar a configuração
    anterior (melhor esforço) e propaga a falha original.

    ``on_restart(scope, pre_active)`` (FAB-0115, modo journal): chamado ANTES do reinício com o escopo
    e quem estava ativo. Nesse modo, uma falha NÃO restaura nem reinicia aqui: propaga com
    ``rapid_scope`` e o chamador faz o rollback verificado e a recarga confirmada.
    """
    scope = restart_scope(backup, dat_files, comm_files)
    if scope == SCOPE_NONE:
        return {"scope": scope, "restarted": []}
    if on_restart is not None:
        on_restart(scope, active_services(scope))
        with mutation_window(generator_id, operation, scope):
            try:
                restarted = restart_services(scope)
            except TerminatedBySignal as exc:
                exc.rapid_scope = scope
                raise
            except Exception as exc:
                failure = RuntimeError(f"Falha ao reiniciar {scope}: {exc}")
                failure.rapid_scope = scope
                raise failure from exc
        return {"scope": scope, "restarted": restarted}
    with mutation_window(generator_id, operation, scope):
        try:
            restarted = restart_services(scope)
        except TerminatedBySignal:
            # FAB-0115 (2): sinal no meio do reinício: arquivos de volta já e só enfileira o
            # reinício com a configuração anterior (sem esperar; SIGKILL vem em 5 s).
            restore()
            restart_services(scope, no_block=True)
            raise
        except Exception as exc:
            restore()
            try:
                restart_services(scope)
            except Exception as again:  # noqa: BLE001 - registra e propaga a falha original
                raise RuntimeError(
                    f"Falha ao reiniciar {scope} ({exc}); arquivos restaurados do backup, "
                    f"mas o reinício com a configuração anterior também falhou: {again}"
                ) from exc
            raise RuntimeError(
                f"Falha ao reiniciar {scope}: {exc}; arquivos restaurados do backup e "
                "configuração anterior recarregada"
            ) from exc
    return {"scope": scope, "restarted": restarted}
