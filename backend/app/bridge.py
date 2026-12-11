"""Primitivas da bridge reverse TCP RC Geradores.

Este módulo contém somente transporte Modbus, sessão TCP e servidor privilegiado
compartilhados. O runtime canônico de produção é exclusivamente
``python -m app.bridge_runtime``. Executar ``app.bridge`` diretamente é
explicitamente bloqueado para impedir que o reconciliador legado volte a abrir
transportes ou resolver um Rapid Device hardcoded.

O caminho TCP usado pelo Rapid SCADA continua somente leitura (FC03/FC04).
Comandos de máquina NÃO são liberados nessa porta. Quando habilitado
explicitamente, o socket Unix local privilegiado aceita apenas START/STOP
homologados para InteliGen 200, com intertravamento e auditoria.
"""

import asyncio
import atexit
import contextlib
import contextvars
import json
import math
import os
import socket
import struct
import sys
import threading
from collections import OrderedDict, deque
from concurrent.futures import Future
import time
from pathlib import Path

from . import db, ignt_basebox, il4_amf25, icnt
from .binding_store import load_runtime_bindings
from .controller_library import command_homologation_decision, pack_for_model

PROJECT_ROOT = Path(__file__).resolve().parents[2]
REMOTE_BIND = os.environ.get("RC_RAPID_REMOTE_BIND", os.environ.get("RC_GATEWAY_BIND", "0.0.0.0"))
LOCAL_BIND = os.environ.get("RC_RAPID_LOCAL_BIND", "127.0.0.1")
LOCAL_OFFSET = int(os.environ.get("RC_RAPID_LOCAL_OFFSET", "10000"))


def _env_float(name: str, default: float, low: float, high: float) -> float:
    """FAB-0109 M16: float do ambiente sempre finito e em [low, high].

    Antes, "abc" derrubava o import da bridge e "inf"/"nan" viravam prazos inválidos (ou
    OverflowError em int(inf)). Valor inválido ou não finito volta ao padrão, com alerta.
    """
    raw = os.environ.get(name, "")
    value = float(default)
    if str(raw).strip():
        try:
            parsed = float(raw)
        except ValueError:
            parsed = math.nan
        if math.isfinite(parsed):
            value = parsed
        else:
            print(f"ALERTA {name}={raw!r} inválido ou não finito; usando {default}", file=sys.stderr, flush=True)
    return min(high, max(low, value))


TIMEOUT = _env_float("RC_RAPID_BRIDGE_TIMEOUT", 4.0, 0.5, 30.0)


def _env_int(name: str, default: int, low: int, high: int) -> int:
    try:
        value = int(os.environ.get(name, "") or default)
    except ValueError:
        value = default
    return min(high, max(low, value))


# RCG-07 Setor 4 (1): keepalive TCP + detecção de meio-aberto nas sessões do modem.
# Ocioso: sondas após KEEPALIVE_IDLE s, a cada KEEPALIVE_INTERVAL s, KEEPALIVE_COUNT falhas
# = conexão morta (padrão 30 + 10*3 = 60 s). Com dados pendentes sem ACK (modem sumiu no meio
# do envio), TCP_USER_TIMEOUT (Linux) derruba no mesmo prazo. Sem dependência nova.
KEEPALIVE_IDLE = _env_int("RC_BRIDGE_KEEPALIVE_IDLE", 30, 5, 3600)
KEEPALIVE_INTERVAL = _env_int("RC_BRIDGE_KEEPALIVE_INTERVAL", 10, 1, 600)
KEEPALIVE_COUNT = _env_int("RC_BRIDGE_KEEPALIVE_COUNT", 3, 1, 20)
keepalive_stats = {"applied": 0, "failed": 0}

# RCG-07 Setor 4 (2) / I1: todo drain tem prazo; a fila do lock da porta também.
DRAIN_TIMEOUT = float(_env_int("RC_BRIDGE_DRAIN_TIMEOUT", 5, 1, 60))
QUEUE_TIMEOUT = float(_env_int("RC_BRIDGE_QUEUE_TIMEOUT", int(max(1, TIMEOUT)), 1, 60))
drain_stats = {"timeouts": 0}
# H06 (Q01 rev.29): fila máxima por porta; o pedido além do limite não entra na fila.
QUEUE_LIMIT = _env_int("RC_BRIDGE_QUEUE_LIMIT", 8, 1, 8)
# RCG-07 Setor 4 (3) / I2: cliente Rapid local ocioso além deste prazo é desconectado.
# H07 (Q01 rev.32): o Rapid consulta a cada 0,2-5 s; 30 s ocioso é seguro e é o máximo.
LOCAL_IDLE_TIMEOUT = float(_env_int("RC_BRIDGE_LOCAL_IDLE_TIMEOUT", 30, 5, 30))
ATTEMPT_WINDOW_SECONDS = 60.0


class PersistenceQueueFull(RuntimeError):
    """Fila de prioridade (comando/auditoria) cheia: o chamador é avisado, nunca perda silenciosa."""


class PersistenceWorker:
    """RCG-07 Setor 4 (4) / N01-M04-I3 (H08): SQLite e arquivos FORA do event loop.

    Uma thread dedicada consome duas filas limitadas:
    - prioridade (comando/auditoria): FIFO, nunca descartada; cheia -> PersistenceQueueFull
      para o chamador (sem perda silenciosa); o resultado volta por Future;
    - observações (peer de modem: registro/touch/rejeição): coalescidas por chave (a mais
      recente vence); cheia -> descarte contado. A prioridade sempre passa na frente.
    O event loop só enfileira (O(1)); banco travado por 3 s ou 15 s não para as portas.
    FAB-0109: ``close(timeout)`` drena as filas e encerra a thread (chamado no atexit); depois
    dele, prioridade nova levanta PersistenceQueueFull e observação nova é descartada e contada.
    """

    def __init__(self, priority_limit: int = 1024, observation_limit: int = 2048):
        self.priority_limit = int(priority_limit)
        self.observation_limit = int(observation_limit)
        self._cond = threading.Condition()
        self._priority: deque = deque()
        self._observations: OrderedDict = OrderedDict()
        self._thread = None
        self._closed = False
        self._running_priority = False
        self.stats = {
            "processed": 0, "errors": 0, "coalesced": 0, "droppedObservations": 0,
            "priorityRejected": 0, "lastError": None, "lastErrorAt": None,
        }

    def _ensure_thread(self) -> None:
        if self._thread is None or not self._thread.is_alive():
            self._thread = threading.Thread(target=self._run, name="bridge-persistence", daemon=True)
            self._thread.start()

    def submit_priority(self, fn, *args, **kwargs) -> Future:
        future: Future = Future()
        with self._cond:
            if self._closed:
                self.stats["priorityRejected"] += 1
                raise PersistenceQueueFull("fila de persistência encerrada (close)")
            if len(self._priority) >= self.priority_limit:
                self.stats["priorityRejected"] += 1
                raise PersistenceQueueFull(
                    f"fila de persistência de comando/auditoria cheia ({self.priority_limit})"
                )
            self._priority.append((fn, args, kwargs, future, time.monotonic()))
            self._ensure_thread()
            self._cond.notify()
        return future

    def submit_observation(self, key, fn, *args, on_error=None, **kwargs) -> bool:
        with self._cond:
            if self._closed:
                self.stats["droppedObservations"] += 1
                return False
            if key in self._observations:
                self.stats["coalesced"] += 1
                self._observations[key] = (fn, args, kwargs, on_error, self._observations[key][4])
                return True
            if len(self._observations) >= self.observation_limit:
                self.stats["droppedObservations"] += 1
                return False
            self._observations[key] = (fn, args, kwargs, on_error, time.monotonic())
            self._ensure_thread()
            self._cond.notify()
        return True

    def _run(self) -> None:
        while True:
            with self._cond:
                while not self._priority and not self._observations:
                    if self._closed:
                        return  # sentinela: fila drenada depois do close
                    self._cond.wait()
                if self._priority:
                    fn, args, kwargs, future, _at = self._priority.popleft()
                    on_error = None
                    self._running_priority = True
                else:
                    _key, (fn, args, kwargs, on_error, _at) = self._observations.popitem(last=False)
                    future = None
            if future is not None and not future.set_running_or_notify_cancel():
                with self._cond:
                    self._running_priority = False
                continue
            try:
                try:
                    result = fn(*args, **kwargs)
                finally:
                    if future is not None:
                        with self._cond:
                            self._running_priority = False
            except BaseException as exc:  # noqa: BLE001 - registrado e devolvido ao chamador
                self.stats["errors"] += 1
                self.stats["lastError"] = f"{type(exc).__name__}: {exc}"
                self.stats["lastErrorAt"] = int(time.time())
                if future is not None:
                    future.set_exception(exc)
                elif on_error is not None:
                    try:
                        on_error(exc)
                    except Exception:
                        pass
                continue
            self.stats["processed"] += 1
            if future is not None:
                future.set_result(result)

    def close(self, timeout: float = 5.0) -> bool:
        """Recusa trabalho novo, drena o que já está na fila e aguarda a thread até ``timeout``.

        Devolve True se a thread terminou (ou nunca existiu). Idempotente.
        """
        with self._cond:
            self._closed = True
            thread = self._thread
            self._cond.notify_all()
        if thread is None or thread is threading.current_thread():
            return True
        thread.join(max(0.0, float(timeout)))
        return not thread.is_alive()

    def pending(self) -> dict:
        """Trabalho ainda não gravado: prioridades na fila + a em execução, observações na fila."""
        with self._cond:
            return {
                "priority": len(self._priority) + (1 if self._running_priority else 0),
                "observations": len(self._observations),
            }

    def snapshot(self) -> dict:
        with self._cond:
            oldest = [item[4] for item in self._priority] + [item[4] for item in self._observations.values()]
            return {
                **self.stats,
                "closed": self._closed,
                "priorityQueued": len(self._priority),
                "observationsQueued": len(self._observations),
                "priorityLimit": self.priority_limit,
                "observationLimit": self.observation_limit,
                "oldestQueuedMs": int((time.monotonic() - min(oldest)) * 1000) if oldest else 0,
            }


persistence = PersistenceWorker()
# FAB-0109 (Q01 rev 73): orçamento de drenagem no fim do processo. A unit tem TimeoutStopSec=30;
# antes daqui a parada usa até CONTROL_STOP_TIMEOUT (3 s) + STOP_TIMEOUT dos listeners (5 s), então
# 20 s de padrão cabem no prazo e o máximo (25 s) ainda fica abaixo do SIGKILL do systemd.
PERSIST_DRAIN_TIMEOUT = float(_env_int("RC_BRIDGE_PERSIST_DRAIN_TIMEOUT", 20, 1, 25))
PERSIST_DRAIN_FAILED_EXIT = 70  # EX_SOFTWARE: a parada não foi limpa


def _drain_persistence_at_exit(worker=None, timeout=None) -> bool:
    """Fim do processo: drena a fila dentro do orçamento; se não drenar, registra e sai != 0.

    Sem isso a thread daemon gravava durante o shutdown ("Fatal Python error") e, quando o prazo
    vencia, o processo saía com código 0 perdendo em silêncio comando/auditoria já aceitos.
    """
    worker = persistence if worker is None else worker
    budget = PERSIST_DRAIN_TIMEOUT if timeout is None else float(timeout)
    if worker.close(budget):
        return True
    left = worker.pending()
    message = (
        f"[rapid-bridge] ALERTA CRÍTICO: persistência não drenou em {budget:g}s no encerramento; "
        f"{left['priority']} gravação(ões) de comando/auditoria e {left['observations']} "
        f"observação(ões) não gravadas; saindo com código {PERSIST_DRAIN_FAILED_EXIT}"
    )
    try:
        print(message, file=sys.stderr, flush=True)
        sys.stdout.flush()
    except Exception:
        pass
    # Em atexit, SystemExit é ignorado: só os._exit garante o código != 0 para o systemd/operador.
    os._exit(PERSIST_DRAIN_FAILED_EXIT)


atexit.register(_drain_persistence_at_exit)


async def persist_priority(fn, *args, **kwargs):
    """Executa ``fn`` na thread de persistência, na fila de prioridade, e devolve o resultado."""
    return await asyncio.wrap_future(persistence.submit_priority(fn, *args, **kwargs))


def prune_attempts(attempts, now: float, window: float = ATTEMPT_WINDOW_SECONDS) -> int:
    """Expira tentativas fora da janela e remove origens sem tentativa recente (I2/M03)."""
    cutoff = now - window
    removed = 0
    for key in list(attempts):
        bucket = attempts[key]
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if not bucket:
            attempts.pop(key, None)
            removed += 1
    return removed


class DrainTimeout(ConnectionError):
    """O peer não esvaziou o buffer de envio no prazo: só esta sessão é encerrada."""


def _abort_writer(writer) -> None:
    transport = getattr(writer, "transport", None)
    try:
        if transport is not None and hasattr(transport, "abort"):
            transport.abort()
        else:
            writer.close()
    except Exception:
        pass


# RCG-07 Setor 4 (7) / I4 (H09): parada dos sockets Unix de controle sem depender dos clientes.
# Antes: server.close() + server.wait_closed(), que (Python >= 3.12.1) espera TODAS as conexões
# ativas; um cliente preso segurava o encerramento geral antes do stop das portas. Agora os
# clientes são rastreados; quem está terminando um comando tem uma folga para receber o desfecho;
# o resto é abortado e a espera final tem prazo. Total <= RC_BRIDGE_CONTROL_STOP_TIMEOUT.
CONTROL_STOP_TIMEOUT = float(_env_int("RC_BRIDGE_CONTROL_STOP_TIMEOUT", 3, 1, 10))
control_clients: dict[str, set] = {}
control_client_states: dict = {}  # writer -> estado do cliente (escrito/cancelado/respondido)
control_stop_stats: dict[str, dict] = {}
_control_client: contextvars.ContextVar = contextvars.ContextVar("rc_control_client", default=None)


class ControlShutdownAbort(PermissionError):
    """A parada cancelou o cliente ANTES da 1ª escrita: nada foi escrito no equipamento."""


def mark_control_write() -> None:
    """Q01 rev.40: chamado imediatamente antes da 1ª escrita de efeito, SEM await entre a checagem
    e a marca. Se a parada já cancelou este cliente (e respondeu "não enviado"), recusa a escrita;
    senão marca "escrito" e a parada passará a responder "indeterminate"."""
    state = _control_client.get()
    if state is None:
        return
    if state["cancelled"]:
        raise ControlShutdownAbort("bridge encerrando: comando cancelado antes da escrita; nada escrito")
    state["written"] = True


def control_reply_taken() -> bool:
    """True se a parada já respondeu a este cliente (o handler não escreve outra resposta)."""
    state = _control_client.get()
    return bool(state and state["replied"])


def tracked_control_handler(name: str, handler):
    """Envolve o handler do socket: cada cliente fica registrado enquanto a conexão existir."""
    clients = control_clients.setdefault(name, set())

    async def run(reader, writer):
        state = {"name": name, "written": False, "cancelled": False, "replied": False}
        _control_client.set(state)  # contexto da task deste cliente
        clients.add(writer)
        control_client_states[writer] = state
        try:
            await handler(reader, writer)
        finally:
            clients.discard(writer)
            control_client_states.pop(writer, None)

    return run


def _shutdown_reply(state: dict) -> dict:
    if state["written"]:
        # B3: já escrito no equipamento -> nunca "recusado"; o diário ("sent") bloqueia reenvio.
        return {
            "ok": False, "accepted": False, "state": "indeterminate", "commandState": "indeterminate",
            "written": True, "resendBlocked": True, "reason": "shutdown",  # diário comum (rev.41)
            "error": ("bridge encerrando com o comando já escrito no equipamento; resultado "
                      "indeterminado; não reenvie: aguarde a leitura de estado"),
        }
    state["cancelled"] = True  # qualquer escrita posterior deste cliente é recusada
    return {
        "ok": False, "accepted": False, "state": "rejected", "commandState": "rejected",
        "written": False, "notSent": True, "resendBlocked": False, "reason": "shutdown",
        "error": "bridge encerrando; comando não enviado ao equipamento",
    }


async def stop_control_listener(server, name: str, timeout: float | None = None) -> dict:
    """Para um listener de controle em no máximo ``timeout`` s, com ou sem clientes presos."""
    limit = CONTROL_STOP_TIMEOUT if timeout is None else float(timeout)
    loop = asyncio.get_running_loop()
    started = loop.time()
    result = {"clientsAtStop": 0, "finishedInGrace": 0, "aborted": 0, "timedOut": False, "elapsedMs": 0.0}
    if server is not None:
        server.close()  # não aceita novas conexões
        clients = control_clients.setdefault(name, set())
        result["clientsAtStop"] = len(clients)
        grace_until = started + limit / 2  # folga para quem está entregando um desfecho
        while clients and loop.time() < grace_until:
            await asyncio.sleep(0.02)
        result["finishedInGrace"] = result["clientsAtStop"] - len(clients)
        # Q01 rev.40: resposta explícita antes de fechar. Estados decididos e marcados TODOS antes
        # de qualquer await (sem corrida com mark_control_write); depois envio com prazo e abort.
        replied = []
        for writer in list(clients):
            state = control_client_states.get(writer)
            if state is None or state["replied"]:
                continue
            reply = _shutdown_reply(state)
            state["replied"] = True
            result["indeterminate" if state["written"] else "notSent"] = (
                result.get("indeterminate" if state["written"] else "notSent", 0) + 1
            )
            try:
                writer.write((json.dumps(reply, ensure_ascii=False) + "\n").encode("utf-8"))
                replied.append(writer)
            except Exception:
                pass
        if replied:
            budget = max(0.05, min(0.5, started + limit - loop.time() - 0.1))
            await asyncio.gather(
                *(drain_with_deadline(w, f"socket {name} (parada)", budget) for w in replied),
                return_exceptions=True,
            )
        for writer in list(clients):
            _abort_writer(writer)
            result["aborted"] += 1
        try:
            await asyncio.wait_for(server.wait_closed(), max(0.05, started + limit - loop.time()))
        except (asyncio.TimeoutError, TimeoutError):
            result["timedOut"] = True
        if result["aborted"] or result["timedOut"]:
            log(f"socket {name}: parada com {result['aborted']} cliente(s) abortado(s)"
                f"{'; espera final esgotou o prazo' if result['timedOut'] else ''}")
    result["elapsedMs"] = round((loop.time() - started) * 1000, 1)
    control_stop_stats[name] = result
    return result


class SocketSessionLost(ConnectionError):
    """FAB-0102: a sessão TCP morreu (ex.: keepalive -> ETIMEDOUT), não foi o prazo do wait_for.

    No Python 3.11+ ``OSError(ETIMEDOUT)`` é ``TimeoutError``, a MESMA classe que
    ``asyncio.TimeoutError``. Um ``except asyncio.TimeoutError`` engolia a morta do socket como
    "sem resposta no prazo"; e o StreamReader guarda a exceção para sempre, então cada nova
    leitura a relevantava na hora, sem ceder o loop, empilhando tracebacks (incidente 10:48:
    loop congelado e ~3 GB em 30 s). Subclasse de ConnectionError: os tratadores existentes de
    "conexão perdida" fecham a sessão.
    """


def socket_failure(reader, exc: BaseException | None = None) -> BaseException | None:
    """Erro de SOCKET (exc com errno, ou exceção já guardada no reader); None = prazo comum."""
    if exc is not None and getattr(exc, "errno", None) is not None:
        return exc
    exception = getattr(reader, "exception", None)
    if callable(exception):
        try:
            return exception()
        except Exception:  # noqa: BLE001 - reader fora do padrão: não decide por ele
            return None
    return None


async def read_with_deadline(reader, timeout: float, method, *args):
    """``wait_for(method(*args), timeout)`` que distingue prazo esgotado de socket morto.

    - reader já com exceção: SocketSessionLost ANTES de ler (nunca relevanta a mesma exceção,
      que não cede o loop e alonga o traceback guardado no reader);
    - TimeoutError com errno (ETIMEDOUT do kernel) ou reader com exceção: SocketSessionLost;
    - prazo do wait_for esgotado: TimeoutError, como antes.
    """
    failure = socket_failure(reader)
    if failure is not None:
        raise SocketSessionLost(f"sessão TCP encerrada: {type(failure).__name__}: {failure}") from None
    try:
        return await asyncio.wait_for(method(*args), timeout)
    except TimeoutError as exc:
        failure = socket_failure(reader, exc)
        if failure is not None:
            raise SocketSessionLost(f"sessão TCP encerrada: {type(failure).__name__}: {failure}") from None
        raise


async def drain_with_deadline(writer, label: str = "envio", timeout: float | None = None) -> None:
    """``writer.drain()`` com prazo (I1). Prazo esgotado: aborta o transport e levanta DrainTimeout."""
    limit = DRAIN_TIMEOUT if timeout is None else float(timeout)
    try:
        await asyncio.wait_for(writer.drain(), limit)
    except asyncio.TimeoutError:
        drain_stats["timeouts"] += 1
        _abort_writer(writer)
        log(f"{label}: drain sem progresso em {limit:g}s; sessão encerrada")
        raise DrainTimeout(f"{label}: drain excedeu {limit:g}s") from None


def configure_keepalive(writer) -> dict:
    """Liga SO_KEEPALIVE (+ idle/intervalo/contagem e TCP_USER_TIMEOUT quando existirem)."""
    sock = writer.get_extra_info("socket") if writer is not None else None
    applied: dict = {}
    if sock is None:
        return applied
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        applied["SO_KEEPALIVE"] = 1
        for name, value in (
            ("TCP_KEEPIDLE", KEEPALIVE_IDLE),
            ("TCP_KEEPINTVL", KEEPALIVE_INTERVAL),
            ("TCP_KEEPCNT", KEEPALIVE_COUNT),
            ("TCP_USER_TIMEOUT", (KEEPALIVE_IDLE + KEEPALIVE_INTERVAL * KEEPALIVE_COUNT) * 1000),
        ):
            option = getattr(socket, name, None)
            if option is None:
                continue
            try:
                sock.setsockopt(socket.IPPROTO_TCP, option, value)
                applied[name] = value
            except OSError:
                pass  # opção não suportada nesta plataforma: segue com o que foi aplicado
        keepalive_stats["applied"] += 1
    except OSError as exc:
        keepalive_stats["failed"] += 1
        log(f"keepalive não aplicado: {type(exc).__name__}: {exc}")
    return applied
RECONCILE_SECONDS = _env_float("RC_RAPID_RECONCILE_SECONDS", 5.0, 1.0, 300.0)
# Limite para fechar um listener/sessão; acima disso as conexões são abortadas (RCG-06 B01).
STOP_TIMEOUT = _env_float("RC_RAPID_BRIDGE_STOP_TIMEOUT", 5.0, 0.1, 120.0)
CONTROL_SOCKET = os.environ.get("RC_RAPID_CONTROL_SOCKET", "/run/rc-geradores/control.sock")
ENABLE_IG200_CONTROL = os.environ.get("RC_ENABLE_IG200_CONTROL", "0").strip() == "1"
ENABLE_IG4_PROD_CONTROL = os.environ.get("RC_ENABLE_IG4_PROD_CONTROL", "0").strip() == "1"
ENABLE_IGNT_BASEBOX_CONTROL = ignt_basebox.enabled()
ENABLE_IL4_AMF25_CONTROL = il4_amf25.enabled()
ENABLE_ICNT_CONTROL = icnt.enabled()

READ_FUNCTIONS = {3, 4}
IG200_RPM_ADDRESS = 1000
IG200_COMMAND_ARGUMENT_ADDRESS = 4207
IG200_COMMAND_CODE_ADDRESS = 4209
IG200_PASSWORD_ADDRESS = 4211
IG200_START_ARGUMENT = 0x01FE0000
IG200_STOP_ARGUMENT = 0x02FD0000
IG200_COMMAND_CODE = 0x0001
IG200_START_RETURN = 0x000001FF
IG200_STOP_RETURN = 0x000002FE
IG200_MAX_START_RPM = 100

IG4_RPM_ADDRESS = 1000
IG4_MODE_ADDRESS = 1320
IG4_ENGINE_ADDRESS = 1322
IG4_BREAKER_ADDRESS = 1323
IG4_LOG_BOUT_1_ADDRESS = 1387
IG4_COMMAND_ARGUMENT_ADDRESS = 4207
IG4_COMMAND_CODE_ADDRESS = 4209
IG4_START_ARGUMENT = 0x01FE0000
IG4_STOP_ARGUMENT = 0x02FD0000
IG4_COMMAND_CODE = 0x0001
IG4_START_RETURN = 0x000001FF
IG4_STOP_RETURN = 0x000002FE
IG4_MODE_MAN = 1
IG4_ENGINE_READY = 1
IG4_BREAKERS_OFF = 1
# Estados elétricos estáveis documentados nos quais o STOP em MAN pode iniciar
# a sequência normal de parada. Em estados carregados o próprio IG4 executa
# soft-unload e abre o GCB antes da parada.
IG4_STOP_BREAKER_STATES = {1, 2, 3, 4, 10, 11}
IG4_ALARM_MASK = 0x0400
IG4_RUNNING_STATES = {7, 8}

IGNT_BB_ACCESS_ADDRESS = 6338
IGNT_BB_ACCESS_REGISTERS = 8
IGNT_BB_COMMAND_ARGUMENT_ADDRESS = 6358
IGNT_BB_COMMAND_CODE_ADDRESS = 6360
IGNT_BB_COMMAND_CODE = 0x0001
IGNT_BB_START_ARGUMENT = 0x01FE0000
IGNT_BB_STOP_ARGUMENT = 0x02FD0000
IGNT_BB_START_RETURN = 0x000001FF
IGNT_BB_STOP_RETURN = 0x000002FE
IGNT_BB_RPM_ADDRESS = 314
IGNT_BB_MODE_ADDRESS = 167
IGNT_BB_ENGINE_ADDRESS = 162
IGNT_BB_BREAKER_ADDRESS = 163
IGNT_BB_MODE_MAN = 1
IGNT_BB_ENGINE_READY = 1
IGNT_BB_BREAKERS_OFF = 1
IGNT_BB_RUNNING_STATES = {7, 8}
IGNT_BB_STOP_BREAKER_STATES = {1, 2, 3, 4, 10, 11}

IL4_AMF25_COMMAND_ARGUMENT_ADDRESS = 4207
IL4_AMF25_COMMAND_CODE_ADDRESS = 4209
IL4_AMF25_COMMAND_CODE = 0x0001
IL4_AMF25_START_ARGUMENT = 0x01FE0000
IL4_AMF25_STOP_ARGUMENT = 0x02FD0000
IL4_AMF25_START_RETURN = 0x000001FF
IL4_AMF25_STOP_RETURN = 0x000002FE
IL4_AMF25_RPM_ADDRESS = 1000

ICNT_RPM_ADDRESS = 19
ICNT_MODE_ADDRESS = 89
ICNT_MODE_MAN = 1
ICNT_COMMAND_ARGUMENT_ADDRESS = 6358
ICNT_COMMAND_CODE_ADDRESS = 6360
ICNT_COMMAND_CODE = 0x0001
ICNT_START_ARGUMENT = 0x01FE0000
ICNT_STOP_ARGUMENT = 0x02FD0000
ICNT_START_RETURN = 0x000001FF
ICNT_STOP_RETURN = 0x000002FE


# RCG-07 FAB-0089 (Q01 B5 / E01 N21, H05): a bridge revalida, no socket, a homologação de comando
# declarada no próprio pack. O socket é 0660: um processo do grupo pode chamá-lo sem passar pela
# API. Regra única em controller_library.command_homologation_decision (mesma da API): operação
# normal só com field_validated; 1ª validação só no modo de validação em campo do gerador.
#
# Revisão Q01 05: a decisão do início do handler é só uma recusa antecipada. A decisão que vale é
# reavaliada por authorize_command_write_async(), chamada por cada executor DENTRO da sua exclusão e
# imediatamente antes da 1ª escrita de efeito (FC16 do argumento de comando). Uma janela de
# validação que vencer durante a espera bloqueia a escrita; o uso efetivo da janela é auditado
# nesse ponto e, sem auditoria, nada é escrito. Escrita sem escopo de autorização é recusada.
_command_authorization: contextvars.ContextVar = contextvars.ContextVar(
    "rc_command_authorization", default=None
)


# RCG-07 FAB-0089 (Q01 B3 / E01 N08): estados explícitos do comando e bloqueio de reenvio.
# Estágios: requested -> authorized -> sent -> protocol_accepted -> feedback_confirmed.
# Terminais: confirmed | rejected (nada escrito, ou o protocolo recusou) | indeterminate (pode ter
# sido escrito e o resultado é desconhecido) | expired (prazo vencido antes da escrita, ou feedback
# não observado no prazo depois de aceito). Falha de log/persistência DEPOIS da escrita nunca vira
# "falhou". A bridge nunca repete um comando automaticamente.
#
# Revisão Q01 05: guarda de reenvio, reserva da intenção, despacho e publicação do desfecho
# acontecem dentro da MESMA trava por gerador (não bloqueante: um 2º pedido concorrente é
# recusado sem escrever). A intenção é persistida ("sent") ANTES do despacho; se a bridge morrer
# depois da escrita e antes do desfecho, o registro "sent" continua bloqueando após o restart.
# Revisão Q01 09: o bloqueio só é liberado por uma leitura NOVA de RPM feita pela própria bridge
# (somente leitura, pelo caminho do executor, dentro da trava do gerador), adquirida depois de
# envio + RC_COMMAND_STATE_SETTLE_SECONDS, com valor finito e na faixa. Nunca pelo snapshot de
# telemetria (que mistura valores last-known com carimbo global novo). A leitura libera o bloqueio
# mas NÃO executa o pedido que a disparou: devolve o RPM lido e o operador decide se reenvia.
COMMAND_STATE_FILE = Path(
    os.environ.get(
        "RC_COMMAND_STATE_FILE",
        str(Path(os.environ.get("RC_DATA_DIR", "/var/lib/rc-geradores")) / "command-state.json"),
    )
)
COMMAND_STATE_SETTLE_SECONDS = int(os.environ.get("RC_COMMAND_STATE_SETTLE_SECONDS", "45"))
UNRESOLVED_COMMAND_STATES = frozenset({"sent", "indeterminate", "expired"})
COMMAND_STATE_RPM_MAX = 4000
_command_outcomes: dict[str, dict] = {}  # espelho do arquivo, relido a cada consulta
DIRECT_COMMAND_EXECUTORS = frozenset({"ignt_basebox_privileged", "il4_amf25_privileged"})
_generator_command_locks: dict[str, asyncio.Lock] = {}


class CommandResendBlocked(PermissionError):
    """Último comando do gerador sem resultado conhecido; exige leitura de estado antes."""


class CommandStateUnreadable(PermissionError):
    """Arquivo de pendências ilegível/corrompido: TODOS os comandos bloqueados (falha fechada)."""


class CommandRequestExpired(PermissionError):
    """Prazo do pedido vencido antes da 1ª escrita: nada foi escrito."""


COMMAND_STATE_ACTIONS = frozenset({"start", "stop"})
COMMAND_IDENTITY_REQUIRED = {"executor": str, "model": str, "port": int, "unit": int}
COMMAND_STATE_INIT_AUDIT_ACTION = "command_state_journal_initialized"
COMMAND_STATE_FUTURE_TOLERANCE_SECONDS = 300


def _command_state_marker() -> Path:
    return COMMAND_STATE_FILE.with_name(COMMAND_STATE_FILE.name + ".initialized")


_journal_db_marker_confirmed = False


def _journal_initialized_in_db() -> bool:
    """Registro de inicialização no audit_log (append-only; confirmado uma vez, fica em cache)."""
    global _journal_db_marker_confirmed
    if _journal_db_marker_confirmed:
        return True
    with db.connect() as conn:
        found = conn.execute(
            "SELECT 1 FROM audit_log WHERE action=? LIMIT 1", (COMMAND_STATE_INIT_AUDIT_ACTION,)
        ).fetchone() is not None
    _journal_db_marker_confirmed = found
    return found


def _write_journal_markers(*, db_marker: bool, file_marker: bool, reason: str) -> None:
    """Grava os marcadores que faltam (banco primeiro, depois sentinela). Falha propaga."""
    global _journal_db_marker_confirmed
    if not db_marker:
        db.add_audit("bridge", COMMAND_STATE_INIT_AUDIT_ACTION, "bridge", str(COMMAND_STATE_FILE), reason)
        _journal_db_marker_confirmed = True
    if not file_marker:
        COMMAND_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        _command_state_marker().write_text(
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), encoding="utf-8"
        )


def _valid_command_entry(key, value) -> bool:
    """Schema estrito (revisão Q01 13). Qualquer exceção na validação = inválido (Q01 rev.18)."""
    try:
        return _valid_command_entry_checked(key, value)
    except Exception:
        return False


def _valid_command_entry_checked(key, value) -> bool:
    """Schema estrito (revisão Q01 13): só pendências abertas, com enum fechado."""
    if not isinstance(key, str) or not key or not isinstance(value, dict):
        return False
    if set(value) != {"state", "action", "at", "identity"}:
        return False
    if not isinstance(value["state"], str) or not isinstance(value["action"], str):
        return False  # tipo antes do enum (Q01 rev.18): lista/dict não chegam ao "in frozenset"
    if value["state"] not in UNRESOLVED_COMMAND_STATES or value["action"] not in COMMAND_STATE_ACTIONS:
        return False
    at = value["at"]
    if isinstance(at, bool) or not isinstance(at, (int, float)) or not math.isfinite(at):
        return False
    if not 0 < at <= time.time() + COMMAND_STATE_FUTURE_TOLERANCE_SECONDS:
        return False
    identity = value["identity"]
    if not isinstance(identity, dict):
        return False
    allowed = set(COMMAND_IDENTITY_REQUIRED) | {"host"}
    if not set(COMMAND_IDENTITY_REQUIRED) <= set(identity) <= allowed:
        return False
    for field, kind in COMMAND_IDENTITY_REQUIRED.items():
        if isinstance(identity[field], bool) or not isinstance(identity[field], kind):
            return False
    if "host" in identity and not isinstance(identity["host"], str):
        return False
    return identity["executor"] in (
        "ig200_privileged", "comap_privileged", "icnt_privileged",
        "ignt_basebox_privileged", "il4_amf25_privileged",
    )


COMMAND_STATE_INIT_RECENT_HOURS = 72  # janela MÍNIMA fixa (revisão Q01 16): só pode aumentar
COMMAND_STATE_FORCE_AUDIT_ACTION = "command_state_journal_forced_after_loss"


def recent_command_activity(hours: float) -> int:
    """Eventos de comando nas últimas ``hours`` horas (auditoria da API e eventos da bridge).

    Sem LIKE (o "_" é curinga): prefixos comparados com substr.
    """
    since = int(time.time() - float(hours) * 3600)
    with db.connect() as conn:
        audit = conn.execute(
            "SELECT COUNT(*) FROM audit_log WHERE created_at>=? AND substr(action,1,8)='command_' "
            "AND action NOT IN (?, ?)",
            (since, COMMAND_STATE_INIT_AUDIT_ACTION, COMMAND_STATE_FORCE_AUDIT_ACTION),
        ).fetchone()[0]
        events = conn.execute(
            "SELECT COUNT(*) FROM events WHERE created_at>=? AND substr(message,1,15)='Controle remoto'",
            (since,),
        ).fetchone()[0]
    return int(audit) + int(events)


def init_command_journal(
    *,
    confirm: bool,
    force_after_loss: str | None = None,
    recent_hours: int = COMMAND_STATE_INIT_RECENT_HOURS,
    actor: str = "operador",
) -> str:
    """Ato EXPLÍCITO do operador/instalador: cria o diário vazio. Nunca chamado pela bridge.

    Recusa se o diário já existe, sem ``confirm``, ou se houve atividade de comando nas últimas
    ``recent_hours`` horas (possível perda), salvo ``force_after_loss`` com justificativa, que é
    auditada. Grava os marcadores (auditoria + sentinela) e só então o diário vazio.
    """
    if not confirm:
        raise PermissionError("inicialização do diário exige --confirm")
    if (
        isinstance(recent_hours, bool)
        or not isinstance(recent_hours, int)
        or recent_hours < COMMAND_STATE_INIT_RECENT_HOURS
    ):
        raise PermissionError(
            f"--recent-hours deve ser inteiro >= {COMMAND_STATE_INIT_RECENT_HOURS} "
            f"(recebido {recent_hours!r}); a janela de verificação não pode ser reduzida"
        )
    if COMMAND_STATE_FILE.exists():
        raise PermissionError(f"diário de pendências já existe ({COMMAND_STATE_FILE}); nada feito")
    activity = recent_command_activity(recent_hours)
    justification = str(force_after_loss or "").strip()
    if activity and not justification:
        raise PermissionError(
            f"{activity} evento(s) de comando nas últimas {recent_hours:g} h: o diário pode ter sido "
            "perdido. Confira o estado dos geradores e use --force-after-loss \"<justificativa>\""
        )
    if force_after_loss is not None and len(justification) < 10:
        raise PermissionError("--force-after-loss exige justificativa com ao menos 10 caracteres")
    if justification:
        db.add_audit(
            actor, COMMAND_STATE_FORCE_AUDIT_ACTION, "bridge", str(COMMAND_STATE_FILE),
            f"{activity} evento(s) de comando em {recent_hours:g} h; justificativa: {justification}",
        )
    _write_journal_markers(
        db_marker=False, file_marker=False,
        reason=f"diário de pendências inicializado por {actor} (ato explícito)",
    )
    COMMAND_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = COMMAND_STATE_FILE.with_name(COMMAND_STATE_FILE.name + ".tmp")
    tmp.write_text("{}", encoding="utf-8")
    os.replace(tmp, COMMAND_STATE_FILE)
    message = f"diário de pendências inicializado em {COMMAND_STATE_FILE}"
    log(message)
    return message


def _command_state_cli(argv: list[str]) -> int:
    import argparse
    import getpass

    parser = argparse.ArgumentParser(prog="python -m app.bridge command-state")
    sub = parser.add_subparsers(dest="op", required=True)
    init = sub.add_parser("init", help="cria o diário vazio (1ª instalação ou após perda conferida)")
    init.add_argument("--confirm", action="store_true")
    init.add_argument("--force-after-loss", metavar="JUSTIFICATIVA")
    init.add_argument(
        "--recent-hours", type=int, default=COMMAND_STATE_INIT_RECENT_HOURS,
        help=f"janela de verificação em horas; inteiro >= {COMMAND_STATE_INIT_RECENT_HOURS}",
    )
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:  # texto/valor inválido: argparse já explicou; exit 2
        return 2 if exc.code else 0
    try:
        db.init_db()
        print(init_command_journal(
            confirm=args.confirm, force_after_loss=args.force_after_loss,
            recent_hours=args.recent_hours, actor=f"cli:{getpass.getuser()}",
        ))
        return 0
    except PermissionError as exc:
        print(f"RECUSADO: {exc}")
        return 2


def _load_command_outcomes() -> dict[str, dict]:
    """Falha fechada total (Q01 rev.18): qualquer exceção inesperada na leitura/validação do
    diário vira CommandStateUnreadable (todos os comandos bloqueados, com alerta)."""
    try:
        return _load_command_outcomes_unchecked()
    except CommandStateUnreadable:
        raise
    except Exception as exc:
        raise CommandStateUnreadable(
            f"falha inesperada ao ler/validar o diário de pendências ({type(exc).__name__}: {exc}); "
            "todos os comandos bloqueados até intervenção"
        ) from exc


def _load_command_outcomes_unchecked() -> dict[str, dict]:
    """Relê o diário de pendências (fonte da verdade) a cada consulta. Falha FECHADA.

    - diário presente: JSON + schema/enum estritos; qualquer desvio = CommandStateUnreadable;
      válido sem marcadores (upgrade) = adotado, marcadores gravados antes de liberar;
    - diário AUSENTE: sempre CommandStateUnreadable (decisão M01, ciclo B3): a inicialização é
      ato explícito do operador/instalador (init_command_journal / CLI command-state init);
    - marcadores não confirmáveis/graváveis na adoção: CommandStateUnreadable.
    Em qualquer CommandStateUnreadable TODOS os comandos ficam bloqueados, com alerta, e o
    diário não é sobrescrito. Intervenção do operador: conferir o estado no local e corrigir o
    diário (ex.: gravar "{}" ou remover a entrada); vale sem reiniciar.
    """
    try:
        raw = COMMAND_STATE_FILE.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        # Decisão M01 (ciclo B3, Q01 rev.15): a bridge NUNCA inicializa o diário sozinha; perda
        # conjunta (diário + sentinela + registro) é indistinguível de 1ª instalação.
        raise CommandStateUnreadable(
            f"diário de pendências ausente ({COMMAND_STATE_FILE}); todos os comandos bloqueados. "
            "Inicialização é ato explícito do operador: python -m app.bridge command-state init --confirm"
        ) from exc
    except Exception as exc:
        raise CommandStateUnreadable(
            f"estado de comandos ilegível ({COMMAND_STATE_FILE}: {exc}); todos os comandos "
            "bloqueados até intervenção"
        ) from exc
    else:
        try:
            data = json.loads(raw)
        except ValueError as exc:
            raise CommandStateUnreadable(
                f"estado de comandos corrompido ({COMMAND_STATE_FILE}); todos os comandos "
                "bloqueados até intervenção"
            ) from exc
        if not isinstance(data, dict) or not all(
            _valid_command_entry(key, value) for key, value in data.items()
        ):
            raise CommandStateUnreadable(
                f"estado de comandos fora do schema/enum ({COMMAND_STATE_FILE}); todos os "
                "comandos bloqueados até intervenção"
            )
        # Revisão Q01 14 (upgrade): diário válido sem marcadores é ADOTADO; os marcadores que
        # faltam são gravados ANTES de o controle ser liberado. Falha ao gravar = bloqueio.
        try:
            file_marker = _command_state_marker().exists()
            db_marker = _journal_initialized_in_db()
            if not (file_marker and db_marker):
                _write_journal_markers(
                    db_marker=db_marker, file_marker=file_marker,
                    reason=f"diário de pendências existente adotado ({len(data)} pendência(s))",
                )
                log(f"diário de pendências adotado com {len(data)} pendência(s); marcadores gravados")
        except Exception as exc:
            raise CommandStateUnreadable(
                f"marcadores do diário de pendências não puderam ser confirmados/gravados ({exc}); "
                "todos os comandos bloqueados até intervenção"
            ) from exc
    _command_outcomes.clear()
    _command_outcomes.update(data)
    return _command_outcomes


def command_identity(executor, generator, port, unit) -> dict:
    """Identidade FÍSICA do alvo no momento do envio (revisão Q01 12): tipo + porta + Unit."""
    identity = {
        "executor": str(executor),
        "model": str(generator.get("controller_model") or "").strip().casefold(),
        "port": int(port or 0),
        "unit": int(unit or 0),
    }
    if executor in DIRECT_COMMAND_EXECUTORS:
        identity["host"] = str(generator.get("host") or "").strip()
    return identity


def _describe_identity(identity) -> str:
    if not isinstance(identity, dict):
        return "identidade não registrada"
    where = f"{identity.get('host')}:{identity.get('port')}" if identity.get("host") else f"porta {identity.get('port')}"
    return f"{identity.get('model') or '-'} {where} Unit {identity.get('unit')}"


def _save_command_outcomes() -> bool:
    try:
        COMMAND_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = COMMAND_STATE_FILE.with_name(COMMAND_STATE_FILE.name + ".tmp")
        tmp.write_text(json.dumps(_command_outcomes, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, COMMAND_STATE_FILE)
        return True
    except Exception as exc:
        log(f"falha ao persistir estado de comandos: {exc}")
        return False


def _valid_rpm(value) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or not 0 <= value <= COMMAND_STATE_RPM_MAX
    ):
        raise ValueError(f"leitura de RPM inválida: {value!r}")
    return int(value)


async def read_command_feedback_rpm(executor, generator, port_bridge, unit) -> int:
    """Leitura NOVA de RPM, somente leitura, pelo caminho do executor (nunca cache/snapshot)."""
    if executor in ("ig200_privileged", "comap_privileged", "icnt_privileged"):
        address = {
            "ig200_privileged": IG200_RPM_ADDRESS,
            "comap_privileged": IG4_RPM_ADDRESS,
            "icnt_privileged": ICNT_RPM_ADDRESS,
        }[executor]
        return _valid_rpm((await port_bridge.read_registers_privileged(unit, address, 1))[0])
    if executor not in ("il4_amf25_privileged", "ignt_basebox_privileged"):
        raise PermissionError(f"executor sem leitura de estado: {executor}")
    host = str(generator.get("host") or "").strip()
    tcp_port = int(generator.get("listen_port") or 502)
    tcp_unit = int(generator.get("modbus_unit") or 1)
    reader = writer = None
    try:
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, tcp_port), timeout=4.0)
        if executor == "il4_amf25_privileged":
            rpm, _tid = await _il4_read_rpm(reader, writer, 0x6900, tcp_unit)
            return _valid_rpm(rpm)
        # BaseBox: mesma sequência de leitura do executor (AccessCode = autenticação, sem efeito).
        tid = 0x5900
        code = _ignt_basebox_access_code(str(generator.get("id") or ""))
        auth = await _ignt_tcp_request(reader, writer, tid, tcp_unit, _ignt_access_pdu(code))
        ensure_write_ok(auth, 16)
        state, _tid = await _ignt_snapshot(reader, writer, tid, tcp_unit)
        return _valid_rpm(state.get("rpm"))
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


async def resolve_resend_block(generator_id, identity, executor, generator, port_bridge, unit) -> dict | None:
    """Chamado com a trava do gerador. None = sem bloqueio; senão {"reason", "stateRead"}.

    Pendência aberta em OUTRO cadastro com a mesma identidade física, ou deste cadastro com
    identidade diferente (remapeamento), mantém o bloqueio e exige intervenção do operador: a
    leitura automática não é feita, porque leria outro alvo. Mesma identidade: antes de envio +
    acomodação, bloqueado; depois, leitura NOVA de RPM; válida libera sem executar o pedido.
    """
    outcomes = _load_command_outcomes()  # CommandStateUnreadable propaga (falha fechada)
    for other_id, other in outcomes.items():
        if (
            other_id != str(generator_id)
            and other.get("state") in UNRESOLVED_COMMAND_STATES
            and other.get("identity") == identity
        ):
            return {
                "reason": (
                    f"reenvio bloqueado: o cadastro {other_id} tem pendência "
                    f"{other.get('state')} no mesmo controlador físico ({_describe_identity(identity)}); "
                    "intervenção do operador necessária"
                ),
                "stateRead": None,
            }
    outcome = outcomes.get(str(generator_id))
    if not outcome or outcome.get("state") not in UNRESOLVED_COMMAND_STATES:
        return None
    label = f"último {str(outcome.get('action') or '').upper()} terminou {outcome.get('state')}"
    if outcome.get("identity") != identity:
        return {
            "reason": (
                f"reenvio bloqueado: {label} em {_describe_identity(outcome.get('identity'))} e o "
                f"cadastro agora aponta para {_describe_identity(identity)} (remapeado com "
                "pendência aberta); intervenção do operador necessária"
            ),
            "stateRead": None,
        }
    release_at = int(outcome.get("at") or 0) + COMMAND_STATE_SETTLE_SECONDS
    if time.time() < release_at:
        return {
            "reason": (
                f"reenvio bloqueado: {label}; leitura de estado só depois de "
                f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(release_at))}"
            ),
            "stateRead": None,
        }
    try:
        rpm = await read_command_feedback_rpm(executor, generator, port_bridge, unit)
    except Exception as exc:
        return {
            "reason": f"reenvio bloqueado: {label}; leitura de estado falhou ({exc})",
            "stateRead": None,
        }
    acquired_at = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    outcomes = _load_command_outcomes()
    outcomes.pop(str(generator_id), None)
    _save_command_outcomes()
    return {
        "reason": (
            f"{label}; leitura de estado agora: rpm={rpm} ({acquired_at}). Bloqueio liberado; "
            "confira o estado e reenvie somente se ainda necessário"
        ),
        "stateRead": {"rpm": rpm, "acquiredAt": acquired_at},
    }


def _reserve_command_intent(generator_id: str, action: str, identity: dict) -> bool:
    """Persiste a intenção ANTES do despacho; sem persistência, nada é enviado."""
    outcomes = _load_command_outcomes()  # ilegível -> CommandStateUnreadable (nada enviado)
    previous = outcomes.get(str(generator_id))
    outcomes[str(generator_id)] = {
        "state": "sent", "action": action, "at": int(time.time()), "identity": identity,
    }
    if _save_command_outcomes():
        return True
    if previous is None:
        outcomes.pop(str(generator_id), None)
    else:
        outcomes[str(generator_id)] = previous
    return False


def _record_command_outcome(generator_id: str, action: str, state: str, written: bool, identity: dict) -> bool:
    """Publica o desfecho (dentro da trava do gerador). Devolve se o reenvio ficou bloqueado."""
    try:
        outcomes = _load_command_outcomes()
    except CommandStateUnreadable as exc:
        # Não sobrescreve o arquivo corrompido; ele já bloqueia todos os comandos.
        log(f"ALERTA: desfecho {state} de {generator_id} não registrado: {exc}")
        return True
    key = str(generator_id)
    if state in UNRESOLVED_COMMAND_STATES and written:
        outcomes[key] = {"state": state, "action": action, "at": int(time.time()), "identity": identity}
        _save_command_outcomes()
        return True
    outcomes.pop(key, None)
    if not _save_command_outcomes():
        # O "sent" reservado antes do envio continua no diário: reenvio segue bloqueado.
        log(f"ALERTA: desfecho {state} de {generator_id} não gravado no diário; reenvio bloqueado")
        return True
    return False


def require_pack_command_homologation(pack, action, generator=None, *, audit: bool = True) -> dict:
    generator = generator or {}
    decision = command_homologation_decision(pack, action, generator.get("id"))
    if not decision["allowed"]:
        raise PermissionError(f"controle bloqueado: {decision['reason']}")
    if audit and decision["mode"] == "field_validation":
        _audit_field_validation(action, generator, decision)
    return decision


def _audit_field_validation(action, generator, decision) -> None:
    """Grava o uso do modo de validação em campo; falha = PermissionError (nada escrito)."""
    expires = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(decision["expiresAt"])))
    try:
        db.add_audit(
            "bridge",
            f"command_{str(action).lower()}_field_validation_mode",
            "generator",
            str((generator or {}).get("id") or ""),
            f"{str(action).upper()} liberado pelo modo de validação em campo; janela expira {expires}",
        )
    except Exception as exc:
        raise PermissionError(
            "controle bloqueado: uso do modo de validação em campo não registrado na auditoria"
        ) from exc


@contextlib.contextmanager
def command_authorization_scope(pack, action, generator, *, deadline=None, trace=None):
    """Escopo da intenção autorizada pelo socket; os executores só escrevem dentro dele."""
    token = _command_authorization.set(
        {
            "pack": pack,
            "action": str(action or "").lower(),
            "generator": dict(generator or {}),
            "deadline": deadline,
            "trace": trace,
        }
    )
    try:
        yield
    finally:
        _command_authorization.reset(token)


def _authorize_prepare():
    scope = _command_authorization.get()
    if scope is None:
        raise PermissionError(
            "controle bloqueado: escrita de comando fora de uma intenção autorizada pelo socket"
        )
    deadline = scope.get("deadline")

    def ensure_deadline() -> None:
        if deadline is not None and time.time() > float(deadline):
            raise CommandRequestExpired(
                "pedido de comando expirou antes da escrita (espera por trava/intertravamento/"
                "auditoria); nada escrito"
            )

    ensure_deadline()
    # Revisão Q01 09: instante da decisão capturado UMA vez (UTC + monotônico); janela e prazo
    # são reavaliados DEPOIS da auditoria gravada e imediatamente antes da escrita.
    decided_utc = time.time()
    decided_mono = time.monotonic()
    decision = require_pack_command_homologation(
        scope["pack"], scope["action"], scope["generator"], audit=False
    )
    return scope, ensure_deadline, decided_utc, decided_mono, decision


def _authorize_finish(scope, ensure_deadline, decided_utc, decided_mono, decision) -> dict:
    if decision["mode"] == "field_validation":
        expires_at = float(decision["expiresAt"])
        elapsed = time.monotonic() - decided_mono
        if decided_utc + elapsed >= expires_at or time.time() >= expires_at:
            raise PermissionError(
                "controle bloqueado: janela de validação em campo venceu durante a autorização; "
                "nada escrito"
            )
    ensure_deadline()
    mark_control_write()  # Q01 rev.40: parada em curso já respondeu "não enviado" -> sem escrita
    trace = scope.get("trace")
    if trace is not None:
        # RCG-07 FAB-0089 (B3/N08): a partir daqui o controlador pode receber a escrita; qualquer
        # erro é "indeterminate", nunca "falhou".
        trace["written"] = True
    return decision


def authorize_command_write() -> dict:
    """Versão síncrona (ferramentas e testes fora do loop). Os executores usam a assíncrona."""
    prepared = _authorize_prepare()
    scope, _ensure, _utc, _mono, decision = prepared
    if decision["mode"] == "field_validation":
        _audit_field_validation(scope["action"], scope["generator"], decision)
    return _authorize_finish(*prepared)


async def authorize_command_write_async() -> dict:
    """Chamado pelo executor, dentro da exclusão, IMEDIATAMENTE antes da 1ª escrita de efeito.

    FAB-0109 M2: a auditoria do modo de validação em campo vai para a fila de prioridade da
    thread de persistência; com o SQLite travado (timeout=15 s) só este comando espera e o
    event loop da bridge segue. Janela e prazo são reavaliados depois da auditoria; entre o
    retorno e a 1ª escrita não há outro await.
    """
    prepared = _authorize_prepare()
    scope, _ensure, _utc, _mono, decision = prepared
    if decision["mode"] == "field_validation":
        try:
            await persist_priority(_audit_field_validation, scope["action"], scope["generator"], decision)
        except PersistenceQueueFull as exc:
            raise PermissionError(
                "controle bloqueado: uso do modo de validação em campo não registrado na auditoria "
                f"({exc})"
            ) from exc
    return _authorize_finish(*prepared)


def log(message):
    print(f"[rapid-bridge] {message}", flush=True)


# FAB-0106 A3: frames descartados (tid/Unit de outra requisição) chegam no ritmo que o PEER
# quiser. Uma linha por frame enchia o journal e segurava o loop (5000 linhas numa transação).
DISCARD_LOG_INTERVAL_SECONDS = 10.0
# Acima disto numa só transação MBAP não há resposta correlacionável: perda de enquadramento.
MAX_DISCARDED_FRAMES_PER_TRANSACTION = 64


class DiscardLog:
    """Log agregado de descartes: 1ª ocorrência e depois no máximo 1 linha por intervalo."""

    def __init__(self, interval: float = DISCARD_LOG_INTERVAL_SECONDS):
        self.interval = float(interval)
        self.total = 0
        self.suppressed = 0
        self.last_at = None

    def record(self, message: str) -> None:
        self.total += 1
        now = time.monotonic()
        if self.last_at is not None and now - self.last_at < self.interval:
            self.suppressed += 1
            return
        suffix = f" (total {self.total}"
        if self.suppressed:
            suffix += f"; {self.suppressed} omitidos nos últimos {now - self.last_at:.0f}s"
        self.last_at = now
        self.suppressed = 0
        log(message + suffix + ")")


async def close_writer(writer, timeout=None):
    """Fecha um StreamWriter sem esperar indefinidamente pelo peer; aborta no limite."""
    if writer is None:
        return
    try:
        writer.close()
    except Exception:
        pass
    try:
        await asyncio.wait_for(writer.wait_closed(), STOP_TIMEOUT if timeout is None else timeout)
    except Exception:
        transport = getattr(writer, "transport", None)
        if transport is not None:
            try:
                transport.abort()
            except Exception:
                pass


async def close_server(server, writers=(), label="listener"):
    """Encerra um listener com clientes conectados sem travar (RCG-06 B01).

    No Python >= 3.12.1, ``Server.wait_closed()`` só retorna depois que todas as
    conexões aceitas caem. Por isso os clientes são fechados antes da espera, e a
    espera tem limite: um listener nunca bloqueia a reconciliação nem o SIGTERM.
    """
    if server is None:
        return
    server.close()
    close_clients = getattr(server, "close_clients", None)  # Python >= 3.13
    if close_clients is not None:
        try:
            close_clients()
        except Exception:
            pass
    writers = list(writers)
    pending = [close_writer(writer) for writer in writers]
    if pending:
        await asyncio.gather(*pending, return_exceptions=True)
    try:
        await asyncio.wait_for(server.wait_closed(), STOP_TIMEOUT)
    except TimeoutError:
        abort_clients = getattr(server, "abort_clients", None)  # Python >= 3.13
        if abort_clients is not None:
            try:
                abort_clients()
            except Exception:
                pass
        # Python 3.12 não tem abort_clients: aborta manualmente os transports conhecidos.
        # Todo stream aceito está rastreado ou se fecha sozinho (flag _closing), então
        # não sobra sessão antiga viva depois do stop.
        for writer in writers:
            transport = getattr(writer, "transport", None)
            if transport is not None:
                try:
                    transport.abort()
                except Exception:
                    pass
        log(f"{label}: conexões não encerraram em {STOP_TIMEOUT:g}s; transports abortados")


def mbap(tid, unit, pdu):
    return struct.pack(">HHHB", tid, 0, len(pdu) + 1, unit) + pdu


class MbapSessionChanged(TimeoutError):
    """RCG-07 B1: o par reader/writer (geração da sessão) mudou durante a transação.

    Nada é entregue; não é timeout do Unit (sem backoff) nem erro da sessão nova.
    """


def expected_response_size(request_pdu: bytes) -> int | None:
    """Tamanho exato do PDU de resposta normal para a requisição, quando a função o define."""
    if not request_pdu:
        return None
    function = request_pdu[0]
    if function in (1, 2) and len(request_pdu) == 5:
        count = struct.unpack(">H", request_pdu[3:5])[0]
        return 2 + (count + 7) // 8
    if function in (3, 4) and len(request_pdu) == 5:
        return 2 + 2 * struct.unpack(">H", request_pdu[3:5])[0]
    if function in (5, 6) and len(request_pdu) == 5:
        return 5
    if function in (15, 16) and len(request_pdu) >= 6:
        return 5
    return None


def validate_response_shape(request_pdu: bytes, response_pdu: bytes) -> None:
    """RCG-07 B1: a resposta tem de ter a forma exata pedida (função, byte count, tamanho).

    Exceção Modbus: exatamente 2 bytes (função|0x80, código). Qualquer desvio é ValueError
    (enquadramento perdido: o chamador encerra a sessão).
    """
    if not request_pdu or not response_pdu:
        raise ValueError("PDU de requisição/resposta vazio")
    function = request_pdu[0]
    head = response_pdu[0]
    if head == (function | 0x80) & 0xFF:
        if len(response_pdu) != 2:
            raise ValueError(f"exceção FC{function:02d} com tamanho {len(response_pdu)} (esperado 2)")
        return
    if head != function:
        raise ValueError(f"função remota inesperada {head}; esperada {function}")
    size = expected_response_size(request_pdu)
    if size is None:
        return
    if len(response_pdu) != size:
        raise ValueError(
            f"resposta FC{function:02d} com {len(response_pdu)} bytes; esperado {size} para a requisição"
        )
    if function in (1, 2, 3, 4) and response_pdu[1] != size - 2:
        raise ValueError(f"byte count FC{function:02d}={response_pdu[1]}; esperado {size - 2}")
    # Q01 rev.22: eco COMPLETO. FC05/FC06 = endereço + valor; FC15/FC16 = endereço + quantidade.
    if function in (5, 6) and response_pdu != request_pdu[:5]:
        raise ValueError(f"eco FC{function:02d} diferente do pedido (endereço/valor)")
    if function in (15, 16) and response_pdu[1:5] != request_pdu[1:5]:
        raise ValueError(f"eco FC{function:02d} diferente do pedido (endereço/quantidade)")


def exception_pdu(function, code):
    return bytes([(function | 0x80) & 0xFF, code & 0xFF])


def read_holding_pdu(address, count=1):
    return struct.pack(">BHH", 3, int(address), int(count))


def write_single_pdu(address, value):
    return struct.pack(">BHH", 6, int(address), int(value) & 0xFFFF)


def write_multiple_u32_pdu(address, value):
    value = int(value) & 0xFFFFFFFF
    return struct.pack(">BHHBHH", 16, int(address), 2, 4, (value >> 16) & 0xFFFF, value & 0xFFFF)


def parse_registers(pdu, expected_count):
    if not pdu:
        raise ValueError("resposta Modbus vazia")
    if pdu[0] & 0x80:
        code = pdu[1] if len(pdu) > 1 else -1
        raise ValueError(f"exceção Modbus {code}")
    if pdu[0] != 3 or len(pdu) < 2:
        raise ValueError(f"resposta FC03 inválida: {pdu.hex()}")
    byte_count = pdu[1]
    if byte_count != expected_count * 2 or len(pdu) != 2 + byte_count:
        raise ValueError(f"tamanho FC03 inválido: {pdu.hex()}")
    return [struct.unpack_from(">H", pdu, 2 + i * 2)[0] for i in range(expected_count)]


def ensure_write_ok(pdu, expected_function):
    if not pdu:
        raise ValueError("resposta de escrita vazia")
    if pdu[0] & 0x80:
        code = pdu[1] if len(pdu) > 1 else -1
        raise ValueError(f"exceção Modbus {code} na FC{expected_function:02d}")
    if pdu[0] != expected_function:
        raise ValueError(f"função de resposta inesperada {pdu[0]} na FC{expected_function:02d}")


def load_bindings():
    """Carrega exclusivamente o binding store canônico e falha em corrupção.

    O caminho privilegiado de comando não pode cair silenciosamente para um
    arquivo alternativo nem converter estado inválido em lista vazia.
    """
    return load_runtime_bindings()


def resolve_ig200(device_num):
    """Fail-closed: bridge_runtime injeta o resolver baseado em binding/cadastro."""
    raise RuntimeError(
        f"resolver canônico não instalado para Rapid Device {int(device_num or 0)}; "
        "execute app.bridge_runtime"
    )


def resolve_ig4_prod(generator_id, device_num):
    """Fail-closed: bridge_runtime injeta o resolver IG4 de produção."""
    raise RuntimeError(
        f"resolver IG4 de produção não instalado para Rapid Device {int(device_num or 0)}; "
        "execute app.bridge_runtime"
    )


def resolve_icnt_control(generator_id, device_num):
    generator = db.get_generator(str(generator_id or ""))
    if not generator:
        raise ValueError("gerador InteliCompact NT não encontrado")
    if not generator.get("enabled"):
        raise PermissionError("gerador InteliCompact NT desabilitado")
    if not icnt.is_target(generator):
        raise PermissionError("InteliCompact NT fora da allowlist de controle")
    if int(generator.get("rapid_device_num") or 0) != int(device_num or 0):
        raise PermissionError("Rapid Device InteliCompact NT não confere com o cadastro")

    binding = next(
        (
            item
            for item in load_bindings()
            if str(item.get("generator_id") or "") == str(generator.get("id") or "")
        ),
        None,
    )
    if not binding:
        raise PermissionError("binding Rapid InteliCompact NT ausente")

    for key in ("controller_model", "transport", "listen_port", "modbus_unit", "rapid_device_num"):
        expected = generator.get(key)
        actual = binding.get(key)
        if key in {"listen_port", "modbus_unit", "rapid_device_num"}:
            expected = int(expected or 0)
            actual = int(actual or 0)
        else:
            expected = str(expected or "").strip().casefold()
            actual = str(actual or "").strip().casefold()
        if expected != actual:
            raise PermissionError(f"binding InteliCompact NT diverge em {key}")
    return generator


def _ignt_basebox_access_code(generator_id: str) -> str:
    key = "RC_IBCOM_ACCESS_CODE_" + "".join(
        char if char.isalnum() else "_" for char in str(generator_id or "")
    ).upper()
    code = str(os.environ.get(key) or "")
    if not code:
        raise PermissionError("AccessCode IB-COM não configurado para BaseBox")
    if len(code) > 15 or not code.isascii():
        raise ValueError("AccessCode IB-COM inválido")
    return code


def resolve_ignt_basebox_control(generator_id, device_num):
    generator = db.get_generator(str(generator_id or ""))
    if not generator:
        raise ValueError("gerador BaseBox não encontrado")
    if not generator.get("enabled"):
        raise PermissionError("gerador BaseBox desabilitado")
    if not ignt_basebox.is_target(generator):
        raise PermissionError("BaseBox fora da allowlist de controle")
    if int(generator.get("rapid_device_num") or 0) != int(device_num or 0):
        raise PermissionError("Rapid Device BaseBox não confere com o cadastro")

    binding = next(
        (
            item
            for item in load_bindings()
            if str(item.get("generator_id") or "") == str(generator.get("id") or "")
        ),
        None,
    )
    if not binding:
        raise PermissionError("binding Rapid BaseBox ausente")
    for key in ("controller_model", "transport", "host", "listen_port", "modbus_unit", "rapid_device_num"):
        expected = generator.get(key)
        actual = binding.get(key)
        if key in {"listen_port", "modbus_unit", "rapid_device_num"}:
            expected = int(expected or 0)
            actual = int(actual or 0)
        else:
            expected = str(expected or "").strip().casefold()
            actual = str(actual or "").strip().casefold()
        if expected != actual:
            raise PermissionError(f"binding BaseBox diverge em {key}")
    _ignt_basebox_access_code(str(generator["id"]))
    return generator


def resolve_il4_amf25_control(generator_id, device_num):
    generator = db.get_generator(str(generator_id or ""))
    if not generator:
        raise ValueError("gerador InteliLite 4 AMF25 não encontrado")
    if not generator.get("enabled"):
        raise PermissionError("gerador InteliLite 4 AMF25 desabilitado")
    if not il4_amf25.is_target(generator):
        raise PermissionError("InteliLite 4 AMF25 fora da allowlist de controle")
    if int(generator.get("rapid_device_num") or 0) != int(device_num or 0):
        raise PermissionError("Rapid Device InteliLite 4 AMF25 não confere com o cadastro")

    binding = next(
        (
            item
            for item in load_bindings()
            if str(item.get("generator_id") or "") == str(generator.get("id") or "")
        ),
        None,
    )
    if not binding:
        raise PermissionError("binding Rapid InteliLite 4 AMF25 ausente")
    for key in ("controller_model", "transport", "host", "listen_port", "modbus_unit", "rapid_device_num"):
        expected = generator.get(key)
        actual = binding.get(key)
        if key in {"listen_port", "modbus_unit", "rapid_device_num"}:
            expected = int(expected or 0)
            actual = int(actual or 0)
        else:
            expected = str(expected or "").strip().casefold()
            actual = str(actual or "").strip().casefold()
        if expected != actual:
            raise PermissionError(f"binding InteliLite 4 AMF25 diverge em {key}")
    return generator


async def _il4_read_rpm(reader, writer, tid: int, unit: int) -> tuple[int, int]:
    tid += 1
    pdu = await _ignt_tcp_request(
        reader, writer, tid, unit, read_holding_pdu(IL4_AMF25_RPM_ADDRESS, 1)
    )
    raw = parse_registers(pdu, 1)[0]
    rpm = raw if raw < 0x8000 else raw - 0x10000
    if rpm < 0 or rpm > 4000:
        raise ValueError(f"RPM InteliLite 4 fora da faixa: {rpm}")
    return rpm, tid


# RCG-06 A03: BaseBox e InteliLite 4 falam direto com a controladora (fora do
# BridgePort), então não passavam pela trava por Unit de execute_privileged_command.
# Dois comandos simultâneos liam o mesmo RPM e escreviam o comando duas vezes.
_direct_command_locks: dict[str, asyncio.Lock] = {}


async def run_exclusive_direct_command(generator: dict, command, action: str) -> dict:
    """Executa um comando direto com no máximo um comando em curso por gerador."""
    key = str(generator.get("id") or generator.get("tag") or "")
    if not key:
        raise PermissionError("gerador sem identidade para trava de comando")
    lock = _direct_command_locks.setdefault(key, asyncio.Lock())
    if lock.locked():
        raise PermissionError("comando já em andamento para esta controladora")
    async with lock:
        return await command(generator, action)


async def il4_amf25_command(generator: dict, action: str) -> dict:
    if action not in il4_amf25.ACTIONS:
        raise ValueError("ação InteliLite 4 AMF25 inválida")

    host = str(generator.get("host") or "").strip()
    port = int(generator.get("listen_port") or 502)
    unit = int(generator.get("modbus_unit") or 1)
    if not host or port != 502 or unit != 1:
        raise PermissionError("identidade TCP do G-1000 diverge do contrato homologado")

    argument = IL4_AMF25_START_ARGUMENT if action == "start" else IL4_AMF25_STOP_ARGUMENT
    expected_return = IL4_AMF25_START_RETURN if action == "start" else IL4_AMF25_STOP_RETURN
    reader = writer = None
    tid = 0x6100

    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=4.0
        )

        rpm_before, tid = await _il4_read_rpm(reader, writer, tid, unit)
        if action == "start" and rpm_before != 0:
            raise PermissionError(
                f"START InteliLite 4 recusado: rpm={rpm_before} (esperado 0)"
            )
        if action == "stop" and rpm_before <= 100:
            raise PermissionError(
                f"STOP InteliLite 4 recusado: rpm={rpm_before} (motor já parado)"
            )

        await asyncio.sleep(0.15)
        rpm_immediate, tid = await _il4_read_rpm(reader, writer, tid, unit)
        if action == "start" and rpm_immediate != 0:
            raise PermissionError(
                f"START InteliLite 4 recusado: RPM mudou antes do comando ({rpm_immediate})"
            )
        if action == "stop" and rpm_immediate <= 100:
            raise PermissionError(
                f"STOP InteliLite 4 recusado: RPM caiu antes do comando ({rpm_immediate})"
            )

        await authorize_command_write_async()
        tid += 1
        arg_resp = await _ignt_tcp_request(
            reader, writer, tid, unit,
            write_multiple_u32_pdu(IL4_AMF25_COMMAND_ARGUMENT_ADDRESS, argument),
        )
        ensure_write_ok(arg_resp, 16)
        if len(arg_resp) != 5:
            raise ValueError(f"eco FC16 InteliLite 4 inválido: {arg_resp.hex()}")
        _, arg_address, arg_count = struct.unpack(">BHH", arg_resp)
        if arg_address != IL4_AMF25_COMMAND_ARGUMENT_ADDRESS or arg_count != 2:
            raise ValueError(
                f"eco argumento InteliLite 4 inválido address={arg_address} count={arg_count}"
            )

        await asyncio.sleep(0.10)
        tid += 1
        cmd_resp = await _ignt_tcp_request(
            reader, writer, tid, unit,
            write_single_pdu(IL4_AMF25_COMMAND_CODE_ADDRESS, IL4_AMF25_COMMAND_CODE),
        )
        ensure_write_ok(cmd_resp, 6)
        if len(cmd_resp) != 5:
            raise ValueError(f"eco FC06 InteliLite 4 inválido: {cmd_resp.hex()}")
        _, cmd_address, cmd_value = struct.unpack(">BHH", cmd_resp)
        if cmd_address != IL4_AMF25_COMMAND_CODE_ADDRESS or cmd_value != IL4_AMF25_COMMAND_CODE:
            raise ValueError(
                f"eco comando InteliLite 4 inválido address={cmd_address} value={cmd_value}"
            )

        await asyncio.sleep(0.25)
        tid += 1
        ret_pdu = await _ignt_tcp_request(
            reader, writer, tid, unit,
            read_holding_pdu(IL4_AMF25_COMMAND_ARGUMENT_ADDRESS, 2),
        )
        regs = parse_registers(ret_pdu, 2)
        return_value = (regs[0] << 16) | regs[1]
        if return_value != expected_return:
            reason = (
                "controlador recusou: argumento inválido"
                if return_value == 1
                else "controlador recusou o comando (modo, acesso ou intertravamento)"
                if return_value == 2
                else f"retorno inesperado 0x{return_value:08X}"
            )
            return {
                "ok": False,
                "accepted": False,
                "action": action,
                "reason": reason,
                "return_value": f"0x{return_value:08X}",
                "state_before": {"rpm": rpm_before},
                "feedback_confirmed": False,
            }

        feedback_confirmed = False
        rpm_after = None
        deadline = asyncio.get_running_loop().time() + (15.0 if action == "start" else 30.0)
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.5)
            try:
                rpm_after, tid = await _il4_read_rpm(reader, writer, tid, unit)
            except ConnectionError:
                break  # fluxo MBAP perdido: feedback não pode mais ser lido nesta sessão
            except Exception:
                tid += 1  # RCG-06 M02: nunca reusar o tid de uma leitura que expirou
                continue
            if action == "start":
                feedback_confirmed = rpm_after > 100
            else:
                feedback_confirmed = rpm_after <= 100
            if feedback_confirmed:
                break

        return {
            "ok": bool(feedback_confirmed),
            "accepted": True,
            "action": action,
            "reason": (
                f"{action.upper()} aceito e feedback por RPM confirmado"
                if feedback_confirmed
                else f"{action.upper()} aceito, mas feedback por RPM não confirmou no prazo"
            ),
            "return_value": f"0x{return_value:08X}",
            "state_before": {"rpm": rpm_before},
            "state_after": {"rpm": rpm_after} if rpm_after is not None else None,
            "feedback_confirmed": bool(feedback_confirmed),
        }
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


def _ignt_access_pdu(code: str) -> bytes:
    payload = code.encode("ascii") + bytes([0])
    payload = payload.ljust(16, bytes([0]))[:16]
    return struct.pack(
        ">BHHB", 16, IGNT_BB_ACCESS_ADDRESS, IGNT_BB_ACCESS_REGISTERS, len(payload)
    ) + payload


async def _ignt_tcp_response(reader, expected_tid: int, expected_unit: int, timeout: float = 4.0) -> bytes:
    """Lê a resposta MBAP do tid esperado consumindo sempre o frame inteiro (RCG-06 M02).

    Resposta atrasada de uma requisição anterior (outro tid/unit) é lida até o fim e
    descartada, mantendo o fluxo alinhado. Frame com cabeçalho impossível ou cortado
    no meio não tem como ser realinhado: vira ConnectionError (sessão deve ser refeita).
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise asyncio.TimeoutError()
        header = await read_with_deadline(reader, remaining, reader.readexactly, 7)
        tid, proto, length, unit = struct.unpack(">HHHB", header)
        if proto != 0 or length < 2 or length > 260:
            raise ConnectionError(
                f"MBAP BaseBox fora de sincronia proto={proto} length={length}; sessão descartada"
            )
        try:
            pdu = await asyncio.wait_for(
                reader.readexactly(length - 1), timeout=max(0.5, deadline - loop.time())
            )
        except (asyncio.TimeoutError, asyncio.IncompleteReadError) as exc:
            raise ConnectionError("MBAP BaseBox cortado no meio do frame; sessão descartada") from exc
        if tid == expected_tid and unit == expected_unit:
            return pdu
        log(f"MBAP BaseBox: resposta atrasada descartada tid={tid} unit={unit} (esperado tid={expected_tid})")


async def _ignt_tcp_request(reader, writer, tid: int, unit: int, pdu: bytes) -> bytes:
    response = await _ignt_tcp_request_raw(reader, writer, tid, unit, pdu)
    validate_response_shape(pdu, response)  # RCG-07 B1: forma exata da resposta
    return response


async def _ignt_tcp_request_raw(reader, writer, tid: int, unit: int, pdu: bytes) -> bytes:
    writer.write(mbap(tid, unit, pdu))
    await drain_with_deadline(writer, "TCP direto")
    return await _ignt_tcp_response(reader, tid, unit)


async def _ignt_snapshot(reader, writer, tid: int, unit: int) -> tuple[dict, int]:
    values = {}
    for name, address in (
        ("rpm", IGNT_BB_RPM_ADDRESS),
        ("mode", IGNT_BB_MODE_ADDRESS),
        ("engine", IGNT_BB_ENGINE_ADDRESS),
        ("breaker", IGNT_BB_BREAKER_ADDRESS),
    ):
        tid += 1
        pdu = await _ignt_tcp_request(reader, writer, tid, unit, read_holding_pdu(address, 1))
        raw = parse_registers(pdu, 1)[0]
        if name == "rpm" and raw >= 0x8000:
            raw -= 0x10000
        values[name] = raw
    return values, tid


def _require_ignt_state(action: str, state: dict) -> None:
    failures = []
    if state.get("mode") != IGNT_BB_MODE_MAN:
        failures.append(f"modo={state.get('mode')} (esperado MAN=1)")
    if action == "start":
        if state.get("rpm") != 0:
            failures.append(f"rpm={state.get('rpm')} (esperado 0)")
        if state.get("engine") != IGNT_BB_ENGINE_READY:
            failures.append(f"engine={state.get('engine')} (esperado Ready=1)")
        if state.get("breaker") != IGNT_BB_BREAKERS_OFF:
            failures.append(f"breaker={state.get('breaker')} (esperado BrksOff=1)")
    elif action == "stop":
        if state.get("rpm", 0) <= 100:
            failures.append(f"rpm={state.get('rpm')} (motor já parado/abaixo de 100 rpm)")
        if state.get("breaker") not in IGNT_BB_STOP_BREAKER_STATES:
            failures.append(f"breaker={state.get('breaker')} (estado não liberado para STOP)")
    else:
        failures.append(f"ação inválida {action}")
    if failures:
        raise PermissionError(
            f"{action.upper()} BaseBox recusado: " + "; ".join(failures)
        )


async def ignt_basebox_command(generator: dict, action: str) -> dict:
    if action not in ignt_basebox.ACTIONS:
        raise ValueError("ação BaseBox inválida")

    host = str(generator.get("host") or "").strip()
    port = int(generator.get("listen_port") or 502)
    unit = int(generator.get("modbus_unit") or 1)
    code = _ignt_basebox_access_code(str(generator.get("id") or ""))
    argument = IGNT_BB_START_ARGUMENT if action == "start" else IGNT_BB_STOP_ARGUMENT
    expected_return = IGNT_BB_START_RETURN if action == "start" else IGNT_BB_STOP_RETURN

    reader = writer = None
    tid = 0x5100
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=4.0
        )

        tid += 1
        auth = await _ignt_tcp_request(reader, writer, tid, unit, _ignt_access_pdu(code))
        ensure_write_ok(auth, 16)
        if len(auth) != 5:
            raise ValueError(f"eco AccessCode inválido: {auth.hex()}")
        _, auth_address, auth_count = struct.unpack(">BHH", auth)
        if auth_address != IGNT_BB_ACCESS_ADDRESS or auth_count != IGNT_BB_ACCESS_REGISTERS:
            raise ValueError(
                f"eco AccessCode inválido address={auth_address} count={auth_count}"
            )

        before, tid = await _ignt_snapshot(reader, writer, tid, unit)
        _require_ignt_state(action, before)
        await asyncio.sleep(0.15)
        immediate, tid = await _ignt_snapshot(reader, writer, tid, unit)
        _require_ignt_state(action, immediate)

        critical = ("mode", "rpm", "engine", "breaker") if action == "start" else ("mode", "breaker")
        if any(before[key] != immediate[key] for key in critical):
            raise PermissionError(
                f"{action.upper()} BaseBox recusado: estado crítico mudou entre validações"
            )

        await authorize_command_write_async()
        tid += 1
        arg_resp = await _ignt_tcp_request(
            reader, writer, tid, unit,
            write_multiple_u32_pdu(IGNT_BB_COMMAND_ARGUMENT_ADDRESS, argument),
        )
        ensure_write_ok(arg_resp, 16)
        if len(arg_resp) != 5:
            raise ValueError(f"eco FC16 BaseBox inválido: {arg_resp.hex()}")
        _, arg_address, arg_count = struct.unpack(">BHH", arg_resp)
        if arg_address != IGNT_BB_COMMAND_ARGUMENT_ADDRESS or arg_count != 2:
            raise ValueError(
                f"eco argumento BaseBox inválido address={arg_address} count={arg_count}"
            )

        await asyncio.sleep(0.10)
        tid += 1
        cmd_resp = await _ignt_tcp_request(
            reader, writer, tid, unit,
            write_single_pdu(IGNT_BB_COMMAND_CODE_ADDRESS, IGNT_BB_COMMAND_CODE),
        )
        ensure_write_ok(cmd_resp, 6)
        if len(cmd_resp) != 5:
            raise ValueError(f"eco FC06 BaseBox inválido: {cmd_resp.hex()}")
        _, cmd_address, cmd_value = struct.unpack(">BHH", cmd_resp)
        if cmd_address != IGNT_BB_COMMAND_CODE_ADDRESS or cmd_value != IGNT_BB_COMMAND_CODE:
            raise ValueError(
                f"eco comando BaseBox inválido address={cmd_address} value={cmd_value}"
            )

        await asyncio.sleep(0.25)
        tid += 1
        ret_pdu = await _ignt_tcp_request(
            reader, writer, tid, unit,
            read_holding_pdu(IGNT_BB_COMMAND_ARGUMENT_ADDRESS, 2),
        )
        regs = parse_registers(ret_pdu, 2)
        return_value = (regs[0] << 16) | regs[1]

        if return_value != expected_return:
            reason = (
                "controlador recusou: argumento inválido"
                if return_value == 1
                else "controlador recusou o comando (modo, acesso ou intertravamento)"
                if return_value == 2
                else f"retorno inesperado 0x{return_value:08X}"
            )
            return {
                "ok": False,
                "accepted": False,
                "action": action,
                "reason": reason,
                "return_value": f"0x{return_value:08X}",
                "state_before": before,
                "feedback_confirmed": False,
            }

        feedback_confirmed = False
        last_state = None
        deadline = asyncio.get_running_loop().time() + (15.0 if action == "start" else 30.0)
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.5)
            try:
                last_state, tid = await _ignt_snapshot(reader, writer, tid, unit)
            except ConnectionError:
                break  # fluxo MBAP perdido: feedback não pode mais ser lido nesta sessão
            except Exception:
                tid += 4  # RCG-06 M02: pula os tids que o snapshot pode ter consumido
                continue
            if action == "start":
                feedback_confirmed = bool(
                    last_state["rpm"] > 100
                    and last_state["engine"] in IGNT_BB_RUNNING_STATES
                )
            else:
                feedback_confirmed = bool(last_state["rpm"] <= 100)
            if feedback_confirmed:
                break

        return {
            "ok": bool(feedback_confirmed),
            "accepted": True,
            "action": action,
            "reason": (
                f"{action.upper()} aceito e feedback por RPM confirmado"
                if feedback_confirmed
                else f"{action.upper()} aceito, mas feedback por RPM não confirmou no prazo"
            ),
            "return_value": f"0x{return_value:08X}",
            "state_before": before,
            "state_after": last_state,
            "feedback_confirmed": bool(feedback_confirmed),
        }
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


class BridgePort:
    _closing = False

    def __init__(self, remote_port):
        self.remote_port = int(remote_port)
        self.local_port = self.remote_port + LOCAL_OFFSET
        if not 1 <= self.remote_port <= 65535:
            raise ValueError(f"porta reverse TCP inválida: {self.remote_port}")
        if LOCAL_OFFSET <= 0 or not 1 <= self.local_port <= 65535:
            raise ValueError(
                "RC_RAPID_LOCAL_OFFSET/porta reverse TCP geram porta local inválida: "
                f"remote={self.remote_port} offset={LOCAL_OFFSET} local={self.local_port}"
            )
        self.remote_server = None
        self.local_server = None
        self.local_writers = set()
        # RCG-06 (Q01 #273): ligado antes do primeiro await do stop(); stream entregue
        # a um handler depois disso é fechado na entrada, sem registrar sessão.
        self._closing = False
        self.remote_reader = None
        self.remote_writer = None
        self.remote_peer = None
        self.remote_lock = asyncio.Lock()
        self.command_locks = {}
        self.next_tid = 1
        self.session_generation = 0  # RCG-07 B1: muda a cada sessão aceita ou encerrada
        self.connected_at = None
        self.last_rx_at = None
        self.last_tx_at = None
        self.bytes_rx = 0
        self.bytes_tx = 0
        self.connection_count = 0
        self.timeouts = 0
        self.errors = 0
        # RCG-07 N03: bytes não solicitados (heartbeat/registro do modem) entre transações.
        self.unsolicited_bytes = 0
        self.unsolicited_events = 0
        self.framing_losses = 0
        self.discarded_frames = 0
        self._discard_log = DiscardLog()

    async def _discard_unsolicited(self, reader) -> None:
        """Descarta, sem derrubar a sessão, o que chegou antes do envio (nada foi pedido)."""
        pending = len(getattr(reader, "_buffer", b"") or b"")
        if not pending:
            return
        data = await reader.read(pending)  # já está no buffer: não bloqueia
        if not data:
            return
        self.unsolicited_bytes += len(data)
        self.unsolicited_events += 1
        if self.unsolicited_events == 1 or self.unsolicited_events % 100 == 0:
            log(
                f"porta {self.remote_port}: {len(data)} bytes não solicitados descartados antes do "
                f"envio (total {self.unsolicited_events} ocorrências / {self.unsolicited_bytes} bytes)"
            )

    def alloc_tid(self):
        tid = self.next_tid
        self.next_tid = 1 if tid >= 65535 else tid + 1
        return tid

    def snapshot(self):
        peer_ip = None
        peer_port = None
        if isinstance(self.remote_peer, (tuple, list)) and self.remote_peer:
            peer_ip = str(self.remote_peer[0])
            if len(self.remote_peer) > 1:
                try:
                    peer_port = int(self.remote_peer[1])
                except (TypeError, ValueError):
                    peer_port = None
        connected = bool(self.remote_writer is not None and not self.remote_writer.is_closing())
        return {
            "remotePort": self.remote_port,
            "localPort": self.local_port,
            "connected": connected,
            "remoteIp": peer_ip,
            "remotePeerPort": peer_port,
            "connectedAt": self.connected_at if connected else None,
            "lastRxAt": self.last_rx_at,
            "lastTxAt": self.last_tx_at,
            "bytesRx": self.bytes_rx,
            "bytesTx": self.bytes_tx,
            "connections": self.connection_count,
            "reconnections": max(0, self.connection_count - 1),
            "timeouts": self.timeouts,
            "errors": self.errors,
            "unsolicitedBytes": self.unsolicited_bytes,
            "unsolicitedEvents": self.unsolicited_events,
            "framingLosses": self.framing_losses,
        }

    async def start(self):
        # RCG-06 (Q01 #273): os dois binds acontecem SEM aceitar conexões
        # (start_serving=False não chama listen()); só depois de ambos darem certo
        # os listeners passam a servir. Falha no segundo bind não deixa modem pendurado.
        self._closing = False
        remote_server = await asyncio.start_server(
            self.accept_remote, REMOTE_BIND, self.remote_port, start_serving=False
        )
        try:
            local_server = await asyncio.start_server(
                self.accept_local, LOCAL_BIND, self.local_port, start_serving=False
            )
        except Exception:
            await close_server(remote_server, (), f"porta {self.remote_port} (rollback)")
            raise
        self.remote_server = remote_server
        self.local_server = local_server
        try:
            await remote_server.start_serving()
            await local_server.start_serving()
        except Exception:
            await self.stop()
            raise
        log(f"porta {self.remote_port}: modem em {REMOTE_BIND}:{self.remote_port}; Rapid SCADA em {LOCAL_BIND}:{self.local_port}")

    async def stop(self):
        # RCG-06 B01: parar de aceitar, derrubar modem e sessões Rapid e só então
        # esperar os listeners (com limite). A ordem antiga esperava wait_closed()
        # com o modem conectado e congelava a reconciliação inteira.
        self._closing = True  # antes de qualquer await
        remote_server, self.remote_server = self.remote_server, None
        local_server, self.local_server = self.local_server, None
        for server in (remote_server, local_server):
            if server is not None:
                server.close()
        await self.clear_remote()
        local_writers = list(self.local_writers)
        self.local_writers.clear()
        label = f"porta {self.remote_port}"
        await close_server(remote_server, (), label)
        await close_server(local_server, local_writers, f"porta local {self.local_port}")

    def _forget_session(self, reader) -> None:
        """Gancho: a sessão deste reader acabou; subclasses soltam referências a ele (Q01 rev.25)."""

    async def clear_remote(self, only_writer=None):
        writer = self.remote_writer
        if only_writer is not None and writer is not only_writer:
            return
        self._forget_session(self.remote_reader)
        self.remote_reader = None
        self.remote_writer = None
        self.remote_peer = None
        self.connected_at = None
        self.session_generation += 1
        if writer:
            await close_writer(writer)

    async def accept_remote(self, reader, writer):
        if self._closing:
            await close_writer(writer)
            return
        peer = writer.get_extra_info("peername")
        configure_keepalive(writer)
        old = self.remote_writer
        if self.remote_reader is not None and self.remote_reader is not reader:
            self._forget_session(self.remote_reader)
        self.remote_reader = reader
        self.remote_writer = writer
        self.remote_peer = peer
        self.session_generation += 1
        self.connected_at = int(time.time())
        self.connection_count += 1
        if old and old is not writer:
            await close_writer(old)
        log(f"porta {self.remote_port}: modem conectado de {peer}")
        try:
            await writer.wait_closed()
        except Exception:
            pass
        finally:
            if self.remote_writer is writer:
                self._forget_session(reader)
                self.remote_reader = None
                self.remote_writer = None
                self.remote_peer = None
                self.connected_at = None
                self.session_generation += 1
                log(f"porta {self.remote_port}: modem desconectado")

    def _require_session(self, reader, writer, generation) -> None:
        if (
            self.session_generation != generation
            or self.remote_reader is not reader
            or self.remote_writer is not writer
        ):
            raise MbapSessionChanged("sessão do modem mudou durante a transação; nada entregue")

    async def read_remote_response(
        self, expected_tid, expected_unit, expected_function, *,
        reader=None, writer=None, generation=None, request_pdu=None,
    ):
        """Lê a resposta do PAR capturado no envio (RCG-07 B1); nunca relê o reader corrente."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + TIMEOUT
        if reader is None:  # compatibilidade: chamada direta sem par capturado
            reader, writer, generation = self.remote_reader, self.remote_writer, self.session_generation
            if reader is None:
                raise ConnectionError("modem desconectado")
        discarded = 0
        while True:
            self._require_session(reader, writer, generation)
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError()
            header = await read_with_deadline(reader, remaining, reader.readexactly, 7)
            self.bytes_rx += len(header)
            self.last_rx_at = int(time.time())
            tid, proto, length, unit = struct.unpack(">HHHB", header)
            if proto != 0 or length < 2 or length > 254:
                # Bytes de formato desconhecido no meio da transação: enquadramento perdido;
                # só esta sessão é invalidada (o chamador a encerra).
                self.framing_losses += 1
                raise ValueError(f"MBAP remoto inválido: tid={tid} proto={proto} length={length} unit={unit}")
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError()
            pdu = await read_with_deadline(reader, remaining, reader.readexactly, length - 1)
            self.bytes_rx += len(pdu)
            self.last_rx_at = int(time.time())
            if tid != expected_tid or unit != expected_unit:
                self.discarded_frames += 1
                discarded += 1
                self._discard_log.record(
                    f"porta {self.remote_port}: descartado frame atrasado tid={tid} unit={unit}; "
                    f"esperado tid={expected_tid} unit={expected_unit}"
                )
                if discarded >= MAX_DISCARDED_FRAMES_PER_TRANSACTION:
                    self.framing_losses += 1
                    raise ValueError(
                        f"MBAP remoto: {discarded} frames de outra requisição numa só transação; "
                        "enquadramento perdido"
                    )
                continue
            if request_pdu is not None:
                validate_response_shape(request_pdu, pdu)
            else:
                response_function = pdu[0]
                if response_function not in (expected_function, expected_function | 0x80):
                    raise ValueError(f"função remota inesperada {response_function}; esperada {expected_function}")
            return pdu

    async def request_locked(self, unit, pdu):
        if not pdu:
            raise ValueError("PDU vazio")
        function = pdu[0]
        reader = self.remote_reader
        writer = self.remote_writer
        if reader is None or writer is None or writer.is_closing():
            raise ConnectionError("modem desconectado")
        # RCG-07 B1: envio e leitura presos ao MESMO par e geração da sessão, do início ao fim.
        generation = self.session_generation
        remote_tid = self.alloc_tid()
        frame = mbap(remote_tid, unit, pdu)
        try:
            await self._discard_unsolicited(reader)
            self._require_session(reader, writer, generation)
            writer.write(frame)
            await drain_with_deadline(writer, f"porta {self.remote_port} modem")
            self.bytes_tx += len(frame)
            self.last_tx_at = int(time.time())
            self._require_session(reader, writer, generation)  # troca durante o drain
            return await self.read_remote_response(
                remote_tid, unit, function,
                reader=reader, writer=writer, generation=generation, request_pdu=pdu,
            )
        except MbapSessionChanged:
            raise
        except Exception as exc:
            if self.session_generation != generation:
                # Erro de I/O do par ANTIGO: não pode fechar a sessão nova nem gerar backoff.
                raise MbapSessionChanged(
                    f"sessão mudou durante a transação ({type(exc).__name__} no par antigo)"
                ) from exc
            raise

    async def transact(self, local_tid, unit, pdu):
        if not pdu:
            return exception_pdu(0, 3)
        function = pdu[0]
        if function not in READ_FUNCTIONS:
            return exception_pdu(function, 1)
        async with self.remote_lock:
            writer = self.remote_writer
            try:
                return await self.request_locked(unit, pdu)
            except MbapSessionChanged as exc:
                log(f"porta {self.remote_port}: Unit {unit} FC{function:02d} abortada: {exc}")
                return exception_pdu(function, 11)
            except asyncio.TimeoutError:
                self.timeouts += 1
                log(f"porta {self.remote_port}: timeout Unit {unit} FC{function:02d}; mantendo conexão compartilhada")
                return exception_pdu(function, 11)
            except (ConnectionError, asyncio.IncompleteReadError) as exc:
                self.errors += 1
                log(f"porta {self.remote_port}: conexão perdida Unit {unit} FC{function:02d}: {type(exc).__name__}")
                await self.clear_remote(only_writer=writer)
                return exception_pdu(function, 11)
            except Exception as exc:
                self.errors += 1
                log(f"porta {self.remote_port}: erro remoto Unit {unit} FC{function:02d}: {exc}")
                await self.clear_remote(only_writer=writer)
                return exception_pdu(function, 11)

    async def read_registers_privileged(self, unit, address, count):
        async with self.remote_lock:
            pdu = await self.request_locked(unit, read_holding_pdu(address, count))
            return parse_registers(pdu, count)

    async def _icnt_request_locked(self, unit, pdu):
        privileged = getattr(self, "_icnt_privileged_request_locked", None)
        if privileged is not None:
            return await privileged(unit, pdu)
        return await self.request_locked(unit, pdu)

    async def _icnt_snapshot_locked(self, unit):
        async def reg(address):
            pdu = await self._icnt_request_locked(unit, read_holding_pdu(address, 1))
            return parse_registers(pdu, 1)[0]
        return {
            "mode": await reg(ICNT_MODE_ADDRESS),
            "rpm": await reg(ICNT_RPM_ADDRESS),
        }

    @staticmethod
    def _require_icnt_state(action, state):
        failures = []
        if state.get("mode") != ICNT_MODE_MAN:
            failures.append(f"mode={state.get('mode')} (esperado MAN=1)")
        rpm = int(state.get("rpm") or 0)
        if action == "start":
            if rpm != 0:
                failures.append(f"rpm={rpm} (esperado 0)")
        elif action == "stop":
            if rpm <= 100:
                failures.append(f"rpm={rpm} (motor já parado/abaixo de 100 rpm)")
        else:
            failures.append(f"ação inválida {action}")
        if failures:
            raise PermissionError(
                f"{action.upper()} InteliCompact NT recusado: " + "; ".join(failures)
            )

    async def icnt_command(self, unit, action):
        if action not in ("start", "stop"):
            raise ValueError("ação InteliCompact NT inválida")

        argument = ICNT_START_ARGUMENT if action == "start" else ICNT_STOP_ARGUMENT
        expected_return = ICNT_START_RETURN if action == "start" else ICNT_STOP_RETURN

        async with self.remote_lock:
            before = await self._icnt_snapshot_locked(unit)
            self._require_icnt_state(action, before)
            await asyncio.sleep(0.15)
            immediate = await self._icnt_snapshot_locked(unit)
            self._require_icnt_state(action, immediate)

            if before["mode"] != immediate["mode"]:
                raise PermissionError(
                    f"{action.upper()} InteliCompact NT recusado: modo mudou entre validações"
                )
            if action == "start" and before["rpm"] != immediate["rpm"]:
                raise PermissionError(
                    f"{action.upper()} InteliCompact NT recusado: RPM mudou antes do comando"
                )

            await authorize_command_write_async()
            arg_resp = await self._icnt_request_locked(
                unit,
                write_multiple_u32_pdu(ICNT_COMMAND_ARGUMENT_ADDRESS, argument),
            )
            ensure_write_ok(arg_resp, 16)
            if len(arg_resp) != 5:
                raise ValueError(f"eco FC16 InteliCompact NT inválido: {arg_resp.hex()}")
            _, arg_address, arg_count = struct.unpack(">BHH", arg_resp)
            if arg_address != ICNT_COMMAND_ARGUMENT_ADDRESS or arg_count != 2:
                raise ValueError(
                    f"eco argumento InteliCompact NT inválido address={arg_address} count={arg_count}"
                )

            await asyncio.sleep(0.10)
            cmd_resp = await self._icnt_request_locked(
                unit,
                write_single_pdu(ICNT_COMMAND_CODE_ADDRESS, ICNT_COMMAND_CODE),
            )
            ensure_write_ok(cmd_resp, 6)
            if len(cmd_resp) != 5:
                raise ValueError(f"eco FC06 InteliCompact NT inválido: {cmd_resp.hex()}")
            _, cmd_address, cmd_value = struct.unpack(">BHH", cmd_resp)
            if cmd_address != ICNT_COMMAND_CODE_ADDRESS or cmd_value != ICNT_COMMAND_CODE:
                raise ValueError(
                    f"eco comando InteliCompact NT inválido address={cmd_address} value={cmd_value}"
                )

            await asyncio.sleep(0.25)
            ret_pdu = await self._icnt_request_locked(
                unit, read_holding_pdu(ICNT_COMMAND_ARGUMENT_ADDRESS, 2)
            )
            regs = parse_registers(ret_pdu, 2)
            return_value = (regs[0] << 16) | regs[1]

        if return_value != expected_return:
            if return_value == 0x00000001:
                reason = "controlador recusou: argumento inválido"
            elif return_value == 0x00000002:
                reason = (
                    "controlador recusou o comando "
                    "(modo, senha/acesso, Access Lock, alarme ou intertravamento)"
                )
            else:
                reason = f"retorno inesperado 0x{return_value:08X}"
            return {
                "ok": False,
                "accepted": False,
                "action": action,
                "reason": reason,
                "return_value": f"0x{return_value:08X}",
                "state_before": before,
                "feedback_confirmed": False,
            }

        feedback_confirmed = False
        rpm_after = None
        deadline = asyncio.get_running_loop().time() + (15.0 if action == "start" else 30.0)
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.5)
            try:
                rpm_after = (
                    await self.read_registers_privileged(unit, ICNT_RPM_ADDRESS, 1)
                )[0]
            except Exception:
                continue
            feedback_confirmed = (
                rpm_after > 100 if action == "start" else rpm_after <= 100
            )
            if feedback_confirmed:
                break

        return {
            "ok": bool(feedback_confirmed),
            "accepted": True,
            "action": action,
            "reason": (
                f"{action.upper()} aceito e feedback por RPM confirmado"
                if feedback_confirmed
                else f"{action.upper()} aceito, mas feedback por RPM não confirmou no prazo"
            ),
            "return_value": f"0x{return_value:08X}",
            "state_before": before,
            "state_after": {"rpm": rpm_after} if rpm_after is not None else None,
            "feedback_confirmed": bool(feedback_confirmed),
        }

    async def execute_privileged_command(self, executor, unit, action, password=None):
        # Hold the per-device operation gate until physical feedback finishes.
        # The short Modbus transport lock alone allows duplicate writes while
        # another command is awaiting RPM. Other Units may continue polling.
        lock = self.command_locks.setdefault(int(unit), asyncio.Lock())
        if lock.locked():
            raise PermissionError("comando já em andamento para esta controladora")
        async with lock:
            if executor == "ig200_privileged":
                return await self.ig200_command(unit, action, password=password)
            if executor == "comap_privileged":
                return await self.ig4_command(unit, action)
            if executor == "icnt_privileged":
                return await self.icnt_command(unit, action)
            raise PermissionError("executor privilegiado desconhecido")

    async def ig200_command(self, unit, action, password=None):
        if action not in ("start", "stop"):
            raise ValueError("ação inválida")
        argument = IG200_START_ARGUMENT if action == "start" else IG200_STOP_ARGUMENT
        expected_return = IG200_START_RETURN if action == "start" else IG200_STOP_RETURN
        async with self.remote_lock:
            rpm_pdu = await self.request_locked(unit, read_holding_pdu(IG200_RPM_ADDRESS, 1))
            rpm_before = parse_registers(rpm_pdu, 1)[0]
            if action == "start" and rpm_before > IG200_MAX_START_RPM:
                return {"ok": False, "accepted": False, "reason": f"partida bloqueada: motor já apresenta {rpm_before} rpm", "rpm_before": rpm_before}
            # Revisão Q01 09: a senha FC06 é a 1ª escrita do IG200; o checkpoint vem antes dela.
            await authorize_command_write_async()
            if password is not None:
                pw = int(password)
                if pw < 0 or pw > 65535:
                    raise ValueError("senha Modbus deve caber em uint16")
                pw_resp = await self.request_locked(unit, write_single_pdu(IG200_PASSWORD_ADDRESS, pw))
                ensure_write_ok(pw_resp, 6)
            arg_resp = await self.request_locked(unit, write_multiple_u32_pdu(IG200_COMMAND_ARGUMENT_ADDRESS, argument))
            ensure_write_ok(arg_resp, 16)
            cmd_resp = await self.request_locked(unit, write_single_pdu(IG200_COMMAND_CODE_ADDRESS, IG200_COMMAND_CODE))
            ensure_write_ok(cmd_resp, 6)
            await asyncio.sleep(0.2)
            ret_pdu = await self.request_locked(unit, read_holding_pdu(IG200_COMMAND_ARGUMENT_ADDRESS, 2))
            regs = parse_registers(ret_pdu, 2)
            return_value = (regs[0] << 16) | regs[1]
        if return_value == expected_return:
            accepted = True
            reason = "comando aceito pelo controlador"
        elif return_value == 0x00000001:
            accepted = False
            reason = "controlador recusou: argumento inválido"
        elif return_value == 0x00000002:
            accepted = False
            reason = "controlador recusou o comando (modo, acesso ou intertravamento)"
        else:
            accepted = False
            reason = f"retorno inesperado 0x{return_value:08X}"
        rpm_after = None
        feedback_confirmed = False
        if accepted:
            # Homologated IG200 contract: START >100 rpm/15s; STOP <=100 rpm/30s.
            deadline = asyncio.get_running_loop().time() + (15.0 if action == "start" else 30.0)
            while asyncio.get_running_loop().time() < deadline:
                await asyncio.sleep(0.5)
                try:
                    remaining = deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        break
                    rpm_after = (await asyncio.wait_for(
                        self.read_registers_privileged(unit, IG200_RPM_ADDRESS, 1),
                        timeout=remaining,
                    ))[0]
                except Exception:
                    continue
                feedback_confirmed = rpm_after > 100 if action == "start" else rpm_after <= 100
                if feedback_confirmed:
                    break
            reason = (
                f"{action.upper()} aceito e feedback por RPM confirmado"
                if feedback_confirmed
                else f"{action.upper()} aceito, mas feedback por RPM não confirmou no prazo"
            )
        return {
            "ok": feedback_confirmed,
            "accepted": accepted,
            "feedback_confirmed": feedback_confirmed,
            "action": action,
            "reason": reason,
            "return_value": f"0x{return_value:08X}",
            "rpm_before": rpm_before,
            "rpm_after": rpm_after,
        }

    async def _ig4_snapshot_locked(self, unit):
        async def reg(address):
            pdu = await self.request_locked(unit, read_holding_pdu(address, 1))
            return parse_registers(pdu, 1)[0]

        return {
            "mode": await reg(IG4_MODE_ADDRESS),
            "engine": await reg(IG4_ENGINE_ADDRESS),
            "breaker": await reg(IG4_BREAKER_ADDRESS),
            "rpm": await reg(IG4_RPM_ADDRESS),
            "log_bout_1": await reg(IG4_LOG_BOUT_1_ADDRESS),
        }

    @staticmethod
    def _require_ig4_state(action, state):
        failures = []
        if state["mode"] != IG4_MODE_MAN:
            failures.append(f"mode={state['mode']} (esperado MAN=1)")
        if action == "start":
            if state["breaker"] != IG4_BREAKERS_OFF:
                failures.append(f"breaker={state['breaker']} (esperado BrksOff=1)")
            if state["engine"] != IG4_ENGINE_READY:
                failures.append(f"engine={state['engine']} (esperado Ready=1)")
            if state["rpm"] != 0:
                failures.append(f"rpm={state['rpm']} (esperado 0)")
            if state["log_bout_1"] & IG4_ALARM_MASK:
                failures.append(
                    f"LogBout1=0x{state['log_bout_1']:04X} indica alarme impeditivo"
                )
        elif action == "stop":
            if state["breaker"] not in IG4_STOP_BREAKER_STATES:
                failures.append(
                    f"breaker={state['breaker']} (estado elétrico não estável para STOP remoto)"
                )
            if state["engine"] not in IG4_RUNNING_STATES:
                failures.append(
                    f"engine={state['engine']} (esperado Running/Loaded)"
                )
            if state["rpm"] <= 100:
                failures.append(f"rpm={state['rpm']} (motor já parado/abaixo de 100 rpm)")
        else:
            failures.append(f"ação inválida {action}")
        if failures:
            raise PermissionError(
                f"{action.upper()} IG4 recusado: " + "; ".join(failures)
            )

    async def ig4_command(self, unit, action):
        if action not in ("start", "stop"):
            raise ValueError("ação IG4 inválida")
        argument = IG4_START_ARGUMENT if action == "start" else IG4_STOP_ARGUMENT
        expected_return = IG4_START_RETURN if action == "start" else IG4_STOP_RETURN

        async with self.remote_lock:
            before = await self._ig4_snapshot_locked(unit)
            self._require_ig4_state(action, before)
            await asyncio.sleep(0.15)
            immediate = await self._ig4_snapshot_locked(unit)
            self._require_ig4_state(action, immediate)

            # RPM varia naturalmente alguns rpm entre leituras com o motor em
            # funcionamento. Para STOP ele é revalidado por faixa (>100), não por
            # igualdade exata. START permanece estrito em rpm=0.
            critical = ("mode", "breaker")
            if action == "start":
                critical = critical + ("engine", "log_bout_1", "rpm")
            if any(before[key] != immediate[key] for key in critical):
                raise PermissionError(
                    f"{action.upper()} IG4 recusado: estado crítico mudou entre validações"
                )

            await authorize_command_write_async()
            arg_resp = await self.request_locked(
                unit,
                write_multiple_u32_pdu(IG4_COMMAND_ARGUMENT_ADDRESS, argument),
            )
            ensure_write_ok(arg_resp, 16)
            if len(arg_resp) != 5:
                raise ValueError(f"eco FC16 inválido: {arg_resp.hex()}")
            _, arg_address, arg_count = struct.unpack(">BHH", arg_resp)
            if arg_address != IG4_COMMAND_ARGUMENT_ADDRESS or arg_count != 2:
                raise ValueError(
                    f"eco FC16 inválido: address={arg_address} count={arg_count}"
                )

            await asyncio.sleep(0.10)
            cmd_resp = await self.request_locked(
                unit,
                write_single_pdu(IG4_COMMAND_CODE_ADDRESS, IG4_COMMAND_CODE),
            )
            ensure_write_ok(cmd_resp, 6)
            if len(cmd_resp) != 5:
                raise ValueError(f"eco FC06 inválido: {cmd_resp.hex()}")
            _, cmd_address, cmd_value = struct.unpack(">BHH", cmd_resp)
            if cmd_address != IG4_COMMAND_CODE_ADDRESS or cmd_value != IG4_COMMAND_CODE:
                raise ValueError(
                    f"eco FC06 inválido: address={cmd_address} value=0x{cmd_value:04X}"
                )

            await asyncio.sleep(0.35)
            ret_pdu = await self.request_locked(
                unit, read_holding_pdu(IG4_COMMAND_ARGUMENT_ADDRESS, 2)
            )
            regs = parse_registers(ret_pdu, 2)
            return_value = (regs[0] << 16) | regs[1]

        if return_value != expected_return:
            if return_value == 0x00000001:
                reason = "controlador recusou: argumento inválido"
            elif return_value == 0x00000002:
                reason = "controlador recusou o comando (modo, acesso ou intertravamento)"
            else:
                reason = f"retorno inesperado 0x{return_value:08X}"
            return {
                "ok": False,
                "accepted": False,
                "action": action,
                "reason": reason,
                "return_value": f"0x{return_value:08X}",
                "state_before": before,
                "feedback_confirmed": False,
            }

        feedback_confirmed = False
        last_state = None
        timeout = 15.0 if action == "start" else 30.0
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.5)
            try:
                async with self.remote_lock:
                    last_state = await self._ig4_snapshot_locked(unit)
            except Exception:
                continue
            if action == "start":
                feedback_confirmed = bool(
                    last_state["rpm"] > 100
                    and last_state["engine"] in IG4_RUNNING_STATES
                )
            else:
                feedback_confirmed = bool(last_state["rpm"] <= 100)
            if feedback_confirmed:
                break

        return {
            "ok": bool(feedback_confirmed),
            "accepted": True,
            "action": action,
            "reason": (
                f"{action.upper()} aceito e feedback por RPM confirmado"
                if feedback_confirmed
                else f"{action.upper()} aceito, mas feedback por RPM não confirmou no prazo"
            ),
            "return_value": f"0x{return_value:08X}",
            "state_before": before,
            "state_after": last_state,
            "feedback_confirmed": bool(feedback_confirmed),
        }

    async def accept_local(self, reader, writer):
        if self._closing:
            await close_writer(writer)
            return
        peer = writer.get_extra_info("peername")
        log(f"porta local {self.local_port}: Rapid SCADA conectado de {peer}")
        self.local_writers.add(writer)
        try:
            while not reader.at_eof():
                try:
                    header = await asyncio.wait_for(reader.readexactly(7), LOCAL_IDLE_TIMEOUT)
                except asyncio.TimeoutError:
                    log(f"porta local {self.local_port}: cliente ocioso por {LOCAL_IDLE_TIMEOUT:g}s; desconectado")
                    break
                local_tid, proto, length, unit = struct.unpack(">HHHB", header)
                if proto != 0 or length < 2 or length > 260:
                    raise ValueError(f"MBAP local inválido: proto={proto} length={length} unit={unit}")
                pdu = await asyncio.wait_for(reader.readexactly(length - 1), LOCAL_IDLE_TIMEOUT)
                response_pdu = await self.transact(local_tid, unit, pdu)
                writer.write(mbap(local_tid, unit, response_pdu))
                await drain_with_deadline(writer, f"porta local {self.local_port} Rapid")
        except (asyncio.IncompleteReadError, ConnectionResetError):
            pass
        except Exception as exc:
            log(f"porta local {self.local_port}: sessão encerrada por erro: {exc}")
        finally:
            self.local_writers.discard(writer)
            await close_writer(writer)
            log(f"porta local {self.local_port}: Rapid SCADA desconectado")


bridges = {}
control_server = None


async def _dispatch_command_locked(req, generator, pack, executor, port_bridge, port, unit, action, stages):
    """Executada com a trava do gerador: guarda, reserva, despacho e publicação do desfecho."""
    generator_id = str(generator["id"])
    identity = command_identity(executor, generator, port, unit)
    block = await resolve_resend_block(generator_id, identity, executor, generator, port_bridge, unit)
    if block is not None:
        # Nada escrito: bloqueado, ou leitura de estado feita agora (o pedido não é executado).
        return {
            "device": int(req.get("device") or 0), "generator": generator.get("tag"), "port": port,
            "unit": unit, "executor": executor, "action": action, "ok": False, "accepted": False,
            "state": "rejected", "stages": stages, "written": False,
            "resendBlocked": block["stateRead"] is None, "stateRead": block["stateRead"],
            "error": block["reason"],
        }
    stages.append("authorized")
    deadline = req.get("deadline")
    deadline = float(deadline) if deadline is not None else None
    base = {"device": int(req.get("device") or 0), "generator": generator.get("tag"), "port": port,
            "unit": unit, "executor": executor, "action": action}
    if deadline is not None and time.time() > deadline:
        log(f"controle {action}: pedido expirado antes do envio gerador={generator.get('tag')}")
        return {**base, "ok": False, "accepted": False, "state": "expired", "stages": stages,
                "written": False, "resendBlocked": False,
                "error": "pedido de comando expirou antes do envio; nada foi escrito"}
    if not _reserve_command_intent(generator_id, action, identity):
        raise PermissionError("intenção do comando não pôde ser persistida; nada foi enviado")

    trace = {"written": False}
    stages.append("sent")
    controller_label = executor
    try:
        with command_authorization_scope(pack, action, generator, deadline=deadline, trace=trace):
            if executor == "ig200_privileged":
                result = await port_bridge.execute_privileged_command(
                    executor, unit, action, password=req.get("password")
                )
                controller_label = "IG200"
            elif executor == "comap_privileged":
                result = await port_bridge.execute_privileged_command(executor, unit, action)
                controller_label = "IG4"
            elif executor == "ignt_basebox_privileged":
                result = await run_exclusive_direct_command(generator, ignt_basebox_command, action)
                controller_label = "IG-NT BaseBox"
            elif executor == "il4_amf25_privileged":
                result = await run_exclusive_direct_command(generator, il4_amf25_command, action)
                controller_label = "InteliLite 4 AMF25"
            else:
                result = await port_bridge.execute_privileged_command(executor, unit, action)
                controller_label = "InteliCompact NT"
    except Exception as exc:
        written = bool(trace["written"])
        if written:
            state = "indeterminate"
            error = (f"resultado indeterminado após a escrita ({exc}); não reenvie: "
                     "aguarde a leitura de estado")
        else:
            state = "expired" if isinstance(exc, CommandRequestExpired) else "rejected"
            error = str(exc)
        blocked = _record_command_outcome(generator_id, action, state, written, identity)
        try:  # Setor 4.4: fora do loop, fila de prioridade; falha só é informada (B3)
            await persist_priority(
                db.add_event, generator_id, "ERROR", f"Controle remoto {action.upper()} [{state}]: {error}"
            )
        except Exception as persist_exc:  # nome próprio: não apagar o "exc" externo
            log(f"ALERTA: controle {action}: estado {state} mantido; evento não gravado: {persist_exc}")
        log(f"controle privilegiado {state}: {exc}")
        return {**base, "ok": False, "accepted": False, "error": error, "state": state,
                "stages": stages, "written": written, "resendBlocked": blocked}

    written = bool(trace["written"])
    if result.get("accepted") is True:
        stages.append("protocol_accepted")
        if result.get("feedback_confirmed") is True:
            stages.append("feedback_confirmed")
            state = "confirmed"
        else:
            state = "expired"  # aceito, mas o feedback não veio no prazo do contrato
    else:
        state = "rejected"
    response = {**result, **base, "state": state, "stages": stages, "written": written}
    response["ok"] = state == "confirmed"
    # Daqui em diante NADA muda o estado: falhas de persistência só são informadas.
    response["resendBlocked"] = _record_command_outcome(generator_id, action, state, written, identity)
    try:
        # Setor 4.4: fora do loop, na fila de prioridade. Fila cheia ou banco falhando DEPOIS do
        # envio nunca trocam o desfecho (B3): só eventPersisted=false + ALERTA.
        await persist_priority(
            db.add_event,
            generator_id,
            "INFO" if state == "confirmed" else "ERROR",
            f"Controle remoto {controller_label} {action.upper()} [{state}]: "
            f"{result.get('reason', '')}; retorno={result.get('return_value', '-')}",
        )
        response["eventPersisted"] = True
    except Exception as exc:
        response["eventPersisted"] = False
        log(f"ALERTA: controle {action}: estado {state} mantido; falha ao gravar evento: {exc}")
    log(
        f"controle {controller_label} {action}: gerador={generator.get('tag')} "
        f"unit={unit} estado={state} retorno={result.get('return_value')}"
    )
    return response


async def handle_control(reader, writer):
    response = {"ok": False, "error": "requisição inválida", "state": "rejected"}
    generator = None
    action = ""
    stages = ["requested"]
    try:
        raw = await asyncio.wait_for(reader.readline(), 5)
        if not raw or len(raw) > 4096:
            raise ValueError("requisição vazia ou grande demais")
        req = json.loads(raw.decode("utf-8"))
        if req.get("confirm") != "REMOTE_CONTROL_CONFIRMED":
            raise PermissionError("confirmação explícita ausente")
        action = str(req.get("action", "")).strip().lower()
        if action not in ("start", "stop"):
            raise ValueError("somente start e stop são permitidos")
        executor = str(req.get("executor") or "ig200_privileged").strip()

        if executor == "ig200_privileged":
            if not ENABLE_IG200_CONTROL:
                raise PermissionError("controle IG200 desabilitado")
            generator, port, unit = await asyncio.to_thread(resolve_ig200, int(req.get("device") or 0))
        elif executor == "comap_privileged":
            if not ENABLE_IG4_PROD_CONTROL:
                raise PermissionError("controle IG4 de produção desabilitado")
            generator, port, unit = await asyncio.to_thread(
                resolve_ig4_prod,
                req.get("generator_id"),
                int(req.get("device") or 0),
            )
        elif executor == "ignt_basebox_privileged":
            if not ENABLE_IGNT_BASEBOX_CONTROL:
                raise PermissionError("controle InteliGen NT BaseBox desabilitado")
            generator = await asyncio.to_thread(
                resolve_ignt_basebox_control,
                req.get("generator_id"),
                int(req.get("device") or 0),
            )
            port = int(generator.get("listen_port") or 502)
            unit = int(generator.get("modbus_unit") or 1)
        elif executor == "il4_amf25_privileged":
            if not ENABLE_IL4_AMF25_CONTROL:
                raise PermissionError("controle InteliLite 4 AMF25 desabilitado")
            generator = await asyncio.to_thread(
                resolve_il4_amf25_control,
                req.get("generator_id"),
                int(req.get("device") or 0),
            )
            port = int(generator.get("listen_port") or 502)
            unit = int(generator.get("modbus_unit") or 1)
        elif executor == "icnt_privileged":
            if not ENABLE_ICNT_CONTROL:
                raise PermissionError("controle InteliCompact NT desabilitado")
            generator = await asyncio.to_thread(
                resolve_icnt_control,
                req.get("generator_id"),
                int(req.get("device") or 0),
            )
            port = int(generator.get("listen_port") or 0)
            unit = int(generator.get("modbus_unit") or 0)
        else:
            raise PermissionError(f"executor não permitido no socket: {executor or 'N/D'}")

        pack = pack_for_model(generator.get("controller_model") or "")
        require_pack_command_homologation(pack, action, generator, audit=False)

        port_bridge = None
        if executor not in {"ignt_basebox_privileged", "il4_amf25_privileged"}:
            port_bridge = bridges.get(port)
            if port_bridge is None:
                raise ConnectionError(f"ponte da porta {port} não está ativa")
            if port_bridge.remote_writer is None:
                raise ConnectionError(f"modem da porta {port} está desconectado")

        generator_key = str(generator["id"])
        lock = _generator_command_locks.setdefault(generator_key, asyncio.Lock())
        if lock.locked():
            raise PermissionError("comando já em andamento para este gerador")
        async with lock:
            response = await _dispatch_command_locked(
                req, generator, pack, executor, port_bridge, port, unit, action, stages
            )
    except Exception as exc:
        # Só falhas ANTES da trava/reserva chegam aqui: nada foi escrito.
        response = {
            "ok": False, "accepted": False, "error": str(exc), "action": action,
            "state": "rejected", "stages": stages, "written": False,
            "resendBlocked": isinstance(exc, (CommandResendBlocked, CommandStateUnreadable)),
        }
        if isinstance(exc, CommandStateUnreadable):
            log(f"ALERTA: {exc}")
        if generator:
            try:
                await persist_priority(
                    db.add_event, generator["id"], "ERROR",
                    f"Controle remoto {action.upper()} [rejected]: {exc}",
                )
            except Exception:
                pass
        log(f"controle privilegiado recusado: {exc}")
    finally:
        try:
            if not control_reply_taken():  # a parada já respondeu explicitamente (rev.40)
                writer.write((json.dumps(response, ensure_ascii=False) + "\n").encode("utf-8"))
                await drain_with_deadline(writer, "socket de controle")
        except Exception:
            pass
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


async def start_control_server():
    global control_server
    socket_path = Path(CONTROL_SOCKET)
    socket_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        socket_path.unlink(missing_ok=True)
    except Exception:
        pass
    control_server = await asyncio.start_unix_server(
        tracked_control_handler("controle", handle_control), path=str(socket_path)
    )
    os.chmod(socket_path, 0o660)
    modes = []
    if ENABLE_IG200_CONTROL:
        modes.append("IG200 start/stop")
    if ENABLE_IG4_PROD_CONTROL:
        modes.append("IG4 allowlist start/stop")
    if ENABLE_IGNT_BASEBOX_CONTROL:
        modes.append("IG-NT BaseBox allowlist start/stop")
    if ENABLE_IL4_AMF25_CONTROL:
        modes.append("InteliLite 4 AMF25 allowlist start/stop")
    if ENABLE_ICNT_CONTROL:
        modes.append("InteliCompact NT allowlist start/stop")
    mode = "ATIVO: " + ", ".join(modes) if modes else "DESABILITADO"
    log(f"socket de controle local {socket_path} ({mode})")


async def stop_control_server():
    global control_server
    if control_server:
        server, control_server = control_server, None
        await stop_control_listener(server, "controle")  # I4: com prazo, sem depender dos clientes
    try:
        Path(CONTROL_SOCKET).unlink(missing_ok=True)
    except Exception:
        pass


if __name__ == "__main__":
    import sys

    if len(sys.argv) > 1 and sys.argv[1] == "command-state":
        raise SystemExit(_command_state_cli(sys.argv[2:]))
    raise SystemExit("runtime legado desativado; execute: python -m app.bridge_runtime")
