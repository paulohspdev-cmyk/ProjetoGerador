from __future__ import annotations

import os
import signal
import subprocess
import sys
import time

COMM_SERVICE = "scadacomm6.service"
SERVER_SERVICE = "scadaserver6.service"
SERVICES = (COMM_SERVICE, SERVER_SERVICE)


def _env_seconds(name: str, default: float, low: float, high: float) -> float:
    try:
        value = float(os.environ.get(name, "") or default)
    except ValueError:
        return default
    if value != value or value in (float("inf"), float("-inf")):
        return default
    return min(high, max(low, value))


# FAB-0115 (3): o scadacomm6 registra "Communicator is stopped" ~10 s após o SIGTERM, mas o
# processo não sai e o systemd espera o TimeoutStopSec (90 s) até o SIGKILL: cada provisão levava
# ~99 s e estourava o prazo do serviço privilegiado. A unit é do instalador do Rapid (fora do
# repositório); aqui o stop/restart do Comm tem prazo próprio: passado RC_RAPID_COMM_STOP_GRACE
# (padrão 30 s = 3x o observado) e AINDA em "deactivating", o SIGKILL que o systemd mandaria em
# 90 s é mandado agora (systemctl kill). Partida lenta ("activating") nunca é morta.
COMM_STOP_GRACE = _env_seconds("RC_RAPID_COMM_STOP_GRACE", 30.0, 5.0, 120.0)
COMM_START_ALLOWANCE = 30.0
COMM_FINISH_TIMEOUT = 60.0


class TerminatedBySignal(RuntimeError):
    """FAB-0109 M7 / FAB-0115 (2): SIGTERM/SIGHUP/SIGINT viram exceção para o rollback rodar."""


_HANDLED_SIGNALS = tuple(
    getattr(signal, name) for name in ("SIGTERM", "SIGHUP", "SIGINT") if hasattr(signal, name)
)


def install_signal_handlers(label: str) -> None:
    """O provision_service manda SIGTERM ao grupo no prazo e SIGKILL 5 s depois.

    Com o tratamento padrão o processo morria sem except/finally: BaseDAT/XML meio alterados.
    Foi o que deixou a Line 120/Device 226 órfã do G-114 (provisão cortada às 23:52:53).
    """

    def _raise_on_signal(signum, _frame):
        # A limpeza (rollback + religar o Rapid) não pode ser interrompida por um 2º sinal.
        for sig in _HANDLED_SIGNALS:
            signal.signal(sig, signal.SIG_IGN)
        raise TerminatedBySignal(f"{label} interrompida pelo sinal {signum}")

    for sig in _HANDLED_SIGNALS:
        signal.signal(sig, _raise_on_signal)


def _active_state(service: str) -> str:
    result = subprocess.run(["systemctl", "is-active", service], check=False, capture_output=True, text=True)
    return (result.stdout or "").strip()


def run_comm_bounded(action: str) -> subprocess.CompletedProcess:
    """stop/restart/try-restart do scadacomm6 sem ficar preso no TimeoutStopSec de 90 s."""
    timeout = COMM_STOP_GRACE + (0.0 if action == "stop" else COMM_START_ALLOWANCE)
    cmd = ["systemctl", action, COMM_SERVICE]
    try:
        return subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        state = _active_state(COMM_SERVICE)
        if state != "deactivating":
            print(f"[rapid] {COMM_SERVICE}: {action} passou de {timeout:.0f}s em '{state}'; aguardando o systemd",
                  file=sys.stderr)
        else:
            print(f"[rapid] {COMM_SERVICE}: ainda parando após {timeout:.0f}s; SIGKILL controlado",
                  file=sys.stderr)
            subprocess.run(["systemctl", "kill", COMM_SERVICE, "--signal=SIGKILL"], check=False,
                           capture_output=True, text=True)
        finish = ["systemctl", "stop" if action == "stop" else "start", COMM_SERVICE]
        return subprocess.run(finish, check=True, capture_output=True, text=True, timeout=COMM_FINISH_TIMEOUT)


def _run(
    action: str, service: str, *, check: bool = True, no_block: bool = False
) -> subprocess.CompletedProcess:
    # no_block: só enfileira o job no systemd e volta (o job segue mesmo se o processo morrer).
    return subprocess.run(
        ["systemctl", "--no-block", action, service] if no_block else ["systemctl", action, service],
        check=check,
        capture_output=True,
        text=True,
    )


def _is_active(service: str) -> bool:
    result = _run("is-active", service, check=False)
    return result.returncode == 0 and result.stdout.strip() == "active"


def ensure_stopped_for_mutation() -> None:
    active = [service for service in SERVICES if _is_active(service)]
    if active:
        raise RuntimeError(
            "Mutação Rapid com --no-restart recusada porque há serviço ativo: "
            + ", ".join(active)
        )


def restore_after_mutation(state: dict[str, bool], *, no_block: bool = False) -> None:
    """Restaura somente os serviços que estavam ativos antes da mutação.

    FAB-0109 M7: ``no_block=True`` (interrupção por sinal) só enfileira os jobs no systemd, sem
    esperar: o provision_service manda SIGKILL poucos segundos depois do SIGTERM, e um job já
    enfileirado é concluído pelo systemd mesmo com o processo morto.
    """
    errors: list[str] = []
    if state.get(SERVER_SERVICE):
        try:
            _run("start", SERVER_SERVICE, check=True, no_block=no_block)
            if not no_block:
                time.sleep(2)
        except subprocess.CalledProcessError as exc:
            errors.append(f"{SERVER_SERVICE}: {exc.stderr.strip() or exc}")
    if state.get(COMM_SERVICE):
        try:
            # restart também cobre o raro caso em que uma dependência o reativou.
            if no_block:
                _run("restart", COMM_SERVICE, check=True, no_block=True)
            else:
                run_comm_bounded("restart")
        except subprocess.CalledProcessError as exc:
            errors.append(f"{COMM_SERVICE}: {exc.stderr.strip() or exc}")
    if errors:
        raise RuntimeError("Falha ao restaurar serviços Rapid SCADA: " + "; ".join(errors))


def stop_for_mutation() -> dict[str, bool]:
    """Para apenas serviços ativos e nunca deixa parada parcial silenciosa.

    Se qualquer stop falhar, tenta restaurar imediatamente o estado anterior antes
    de propagar a falha. Assim o chamador só recebe um state quando a janela de
    mutação foi realmente estabelecida com ambos os serviços parados.
    """
    state = {service: _is_active(service) for service in SERVICES}
    try:
        for service in SERVICES:
            if state[service]:
                if service == COMM_SERVICE:
                    run_comm_bounded("stop")
                else:
                    _run("stop", service, check=True)
        ensure_stopped_for_mutation()
        return state
    except Exception as stop_exc:
        try:
            restore_after_mutation(state)
        except Exception as restore_exc:
            raise RuntimeError(
                "Falha ao estabelecer janela segura de mutação do Rapid e também ao "
                f"restaurar o estado anterior: {restore_exc}"
            ) from stop_exc
        raise
