from __future__ import annotations

import inspect
import os
import threading
import time

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel, Field

from . import db, industrial_store
from .auth import require_admin, require_create, require_edit, require_operate, require_view
from .rapid import overlay_generators

router = APIRouter()


def actor(user: dict) -> str:
    return user.get("email") or user.get("name") or user.get("id") or "unknown"


class AlarmAckPayload(BaseModel):
    alarmKey: str = Field(min_length=1, max_length=240)


class MaintenancePlanCreate(BaseModel):
    generatorId: str | None = None
    assetId: str | None = None
    name: str = Field(min_length=1, max_length=160)
    kind: str = Field(default="preventiva", max_length=80)
    intervalHours: float | None = Field(default=None, gt=0)
    intervalDays: int | None = Field(default=None, gt=0)
    warningHours: float = Field(default=25, ge=0)
    warningDays: int = Field(default=7, ge=0)
    lastServiceHours: float | None = Field(default=None, ge=0)
    lastServiceAt: int | None = None
    notes: str = Field(default="", max_length=2000)

    def to_db(self) -> dict:
        return {
            "generator_id": self.generatorId,
            "asset_id": self.assetId,
            "name": self.name,
            "kind": self.kind,
            "interval_hours": self.intervalHours,
            "interval_days": self.intervalDays,
            "warning_hours": self.warningHours,
            "warning_days": self.warningDays,
            "last_service_hours": self.lastServiceHours,
            "last_service_at": self.lastServiceAt,
            "notes": self.notes,
        }


class MaintenancePlanUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=160)
    kind: str | None = Field(default=None, max_length=80)
    intervalHours: float | None = Field(default=None, gt=0)
    intervalDays: int | None = Field(default=None, gt=0)
    warningHours: float | None = Field(default=None, ge=0)
    warningDays: int | None = Field(default=None, ge=0)
    notes: str | None = Field(default=None, max_length=2000)
    enabled: bool | None = None

    def to_db(self) -> dict:
        raw = self.model_dump(exclude_unset=True)
        mapping = {
            "intervalHours": "interval_hours",
            "intervalDays": "interval_days",
            "warningHours": "warning_hours",
            "warningDays": "warning_days",
        }
        return {mapping.get(key, key): value for key, value in raw.items()}


class MaintenanceComplete(BaseModel):
    servicedHours: float | None = Field(default=None, ge=0)
    notes: str = Field(default="", max_length=2000)


class EscalationCreate(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    severity: str = "alarm"
    afterSeconds: int = Field(default=300, ge=0, le=31536000)
    channel: str = "panel"
    destination: str = Field(default="", max_length=500)
    repeatSeconds: int = Field(default=0, ge=0, le=31536000)
    maxRepeats: int = Field(default=1, ge=1, le=100)

    def to_db(self) -> dict:
        return {
            "name": self.name,
            "severity": self.severity,
            "after_seconds": self.afterSeconds,
            "channel": self.channel,
            "destination": self.destination,
            "repeat_seconds": self.repeatSeconds,
            "max_repeats": self.maxRepeats,
        }


class EscalationUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=160)
    severity: str | None = None
    afterSeconds: int | None = Field(default=None, ge=0, le=31536000)
    channel: str | None = None
    destination: str | None = Field(default=None, max_length=500)
    repeatSeconds: int | None = Field(default=None, ge=0, le=31536000)
    maxRepeats: int | None = Field(default=None, ge=1, le=100)
    enabled: bool | None = None

    def to_db(self) -> dict:
        raw = self.model_dump(exclude_unset=True)
        mapping = {
            "afterSeconds": "after_seconds",
            "repeatSeconds": "repeat_seconds",
            "maxRepeats": "max_repeats",
        }
        return {mapping.get(key, key): value for key, value in raw.items()}


# Incidente FAB-0071: o GET de alarmes não compõe overlay nem grava no SQLite. Os alarmes
# observados são atualizados por um worker de fundo criado no startup da app, com período
# fixo (trabalho + espera = RC_ALARMS_REFRESH_SECONDS, máx. 10 s), independente de tráfego.
#
# Barreira atômica (PR de banco #300): cada worker recebe uma geração de
# industrial_store.claim_alarm_writer(); refresh_observed_alarms(writer_generation=G) faz um
# UPDATE condicional da linha de geração DENTRO da mesma transação SQLite. A invalidação também
# é escrita SQLite: um worker invalidado nunca confirma gravação.
#
# Escalonamento (R5): roda neste worker logo DEPOIS do COMMIT guardado, com
# industrial_store.escalate_active_alarms(), que não escreve alarmes. O worker.py operacional
# não grava mais alarmes: toda escrita de alarmes passa pela barreira.
#
# Prazo de 30 s (ALARMS_DEADLINE_SECONDS): o watchdog (1 s) olha o heartbeat, que só avança
# depois de um COMMIT de alarmes BEM-SUCEDIDO (ciclo com erro, recusado ou pulado não conta). Acima de deadline - período - watchdog (19 s), o worker é travado: nova
# geração e novo worker na hora. Threads travadas ainda vivas são limitadas a
# ALARMS_MAX_ABANDONED; com o teto atingido entra em MODO SEGURO explícito (sem novos workers,
# log na transição, /api/health com "degraded") até alguma thread abandonada terminar.
# Geradores com telemetria pendente são preservados; os demais são aplicados no ciclo.
ALARMS_DEADLINE_SECONDS = 30.0
ALARMS_REFRESH_SECONDS = min(10.0, max(1.0, float(os.environ.get("RC_ALARMS_REFRESH_SECONDS", "10"))))
ALARMS_WATCHDOG_SECONDS = 1.0
ALARMS_MAX_ABANDONED = 3
_alarms_lock = threading.Lock()
_alarms_stop = threading.Event()
_alarms_state = {
    "generation": 0, "started": False, "running": False, "heartbeat": 0.0, "lastRunAt": 0.0,
    "lastCycleSeconds": 0.0, "maxCycleSeconds": 0.0, "runs": 0, "commits": 0, "errors": 0,
    "restarts": 0, "stuck": 0, "overruns": 0, "preservedPending": 0,
    "staleRejected": 0, "abandonedAlive": 0, "mode": "stopped", "fence": False, "lastError": "",
    "lastCommitAt": 0.0, "escalationsQueued": 0, "escalationErrors": 0, "skippedNoFence": 0,
    "commitMono": 0.0,
}
_alarms_threads: dict[str, threading.Thread | None] = {"worker": None, "watchdog": None}
_abandoned: list[threading.Thread] = []
_local_generation = {"value": 0}


def _stuck_after() -> float:
    """Idade máxima do heartbeat antes de declarar o worker travado."""
    return max(ALARMS_REFRESH_SECONDS, ALARMS_DEADLINE_SECONDS - ALARMS_REFRESH_SECONDS - ALARMS_WATCHDOG_SECONDS)


def _store_supports_fence() -> bool:
    params = inspect.signature(industrial_store.refresh_observed_alarms).parameters
    return (
        "preserve_generator_ids" in params
        and "writer_generation" in params
        and callable(getattr(industrial_store, "claim_alarm_writer", None))
        and callable(getattr(industrial_store, "escalate_active_alarms", None))
    )


def _claim_generation() -> int:
    """Nova geração: no SQLite quando o store tem barreira (pode esperar a transação em curso)."""
    if _store_supports_fence():
        return int(industrial_store.claim_alarm_writer())
    _local_generation["value"] += 1
    return _local_generation["value"]


def _current_token(token: int) -> bool:
    with _alarms_lock:
        return _alarms_state["started"] and _alarms_state["generation"] == token


def _set_mode_locked(mode: str, detail: str = "") -> None:
    if _alarms_state["mode"] != mode:
        _alarms_state["mode"] = mode
        print(f"[alarms] worker de alarmes em modo {mode}{': ' + detail if detail else ''}", flush=True)


def _escalate_after_commit(token: int) -> None:
    """Escala os alarmes já confirmados; só lê alarmes (escreve escalation_runs/notificações)."""
    escalate = getattr(industrial_store, "escalate_active_alarms", None)
    if escalate is None or not _current_token(token):
        return
    try:
        queued = int(escalate() or 0)
        with _alarms_lock:
            _alarms_state["escalationsQueued"] += queued
    except Exception as exc:  # noqa: BLE001 - falha de escalonamento não desfaz o commit
        with _alarms_lock:
            _alarms_state["escalationErrors"] += 1
            _alarms_state["lastError"] = f"escalonamento: {type(exc).__name__}: {exc}"
        print(f"[alarms] falha no escalonamento: {exc}", flush=True)


def _refresh_alarms_once(token: int) -> bool:
    """Um ciclo. Devolve True só quando a gravação de alarmes foi CONFIRMADA (COMMIT)."""
    committed = False
    with _alarms_lock:
        _alarms_state["running"] = True
    try:
        generators = overlay_generators(db.list_generators())
        pending = sorted(str(g.get("id")) for g in generators if g.get("telemetryPending"))
        if _store_supports_fence():
            if pending:
                with _alarms_lock:
                    _alarms_state["preservedPending"] += 1
            industrial_store.refresh_observed_alarms(
                generators, preserve_generator_ids=pending, writer_generation=token
            )
        else:
            # Store sem barreira de geração/escalonamento (PR de banco não aplicado): NENHUMA
            # escrita de alarmes fora da barreira (Q01 R5). Modo seguro explícito e degradado.
            with _alarms_lock:
                _alarms_state["skippedNoFence"] += 1
                _set_mode_locked("seguro", "store sem barreira de geração: alarmes não são gravados")
            return False
        committed = True
        with _alarms_lock:
            if _alarms_state["generation"] == token:
                _alarms_state["commits"] += 1
                _alarms_state["lastCommitAt"] = time.time()
                _alarms_state["commitMono"] = time.monotonic()
    except Exception as exc:  # noqa: BLE001 - um ciclo com erro não derruba o worker
        rejected = type(exc).__name__ == "AlarmCommitRejected"
        with _alarms_lock:
            if rejected:
                _alarms_state["staleRejected"] += 1
            else:
                _alarms_state["errors"] += 1
                _alarms_state["lastError"] = f"{type(exc).__name__}: {exc}"
        if rejected:
            print("[alarms] gravação de worker invalidado recusada pela barreira de geração", flush=True)
        else:
            print(f"[alarms] falha ao atualizar alarmes observados: {exc}", flush=True)
    finally:
        with _alarms_lock:
            if _alarms_state["generation"] == token:
                _alarms_state["running"] = False
                _alarms_state["lastRunAt"] = time.time()
                _alarms_state["runs"] += 1
    if committed:
        _escalate_after_commit(token)
    return committed


def _alarms_worker(token: int) -> None:
    next_start = time.monotonic()
    min_rest = min(1.0, ALARMS_REFRESH_SECONDS / 2)
    while not _alarms_stop.is_set() and _current_token(token):
        started = time.monotonic()
        committed = _refresh_alarms_once(token)
        finished = time.monotonic()
        elapsed = finished - started
        with _alarms_lock:
            if _alarms_state["generation"] != token:
                return
            if committed:  # heartbeat = último COMMIT bem-sucedido, não fim de ciclo
                _alarms_state["heartbeat"] = finished
            _alarms_state["lastCycleSeconds"] = round(elapsed, 3)
            _alarms_state["maxCycleSeconds"] = max(_alarms_state["maxCycleSeconds"], round(elapsed, 3))
            if elapsed > ALARMS_REFRESH_SECONDS:
                _alarms_state["overruns"] += 1
        # Período fixo (trabalho + espera); estouro não acumula, mas sempre há descanso mínimo.
        next_start = max(next_start + ALARMS_REFRESH_SECONDS, finished + (min_rest if elapsed > ALARMS_REFRESH_SECONDS else 0.0))
        _alarms_stop.wait(max(0.0, next_start - time.monotonic()))


def _spawn_worker(reason: str) -> bool:
    """Cria worker com geração nova. O claim (escrita SQLite) roda FORA do lock de estado."""
    try:
        token = _claim_generation()
    except Exception as exc:  # noqa: BLE001 - SQLite ocupado: tenta no próximo tick
        with _alarms_lock:
            _alarms_state["errors"] += 1
            _alarms_state["lastError"] = f"claim: {type(exc).__name__}: {exc}"
        print(f"[alarms] não foi possível obter nova geração do escritor: {exc}", flush=True)
        return False
    with _alarms_lock:
        if not _alarms_state["started"] or _alarms_stop.is_set():
            return False
        _alarms_state["generation"] = token
        _alarms_state["running"] = False
        _alarms_state["heartbeat"] = time.monotonic()
        _alarms_state["fence"] = fence = _store_supports_fence()
        if reason != "startup":
            _alarms_state["restarts"] += 1
            print(f"[alarms] worker de alarmes recriado pelo watchdog: {reason}", flush=True)
        thread = threading.Thread(
            target=_alarms_worker, args=(token,), name=f"rc-alarms-refresh-{token}", daemon=True
        )
        _alarms_threads["worker"] = thread
        _set_mode_locked("normal" if fence else "seguro", "" if fence else "store sem barreira de geração")
        thread.start()
    return True


def _check_worker() -> None:
    """Watchdog: recria worker morto ou travado (heartbeat velho), com geração nova."""
    reason = ""
    with _alarms_lock:
        if not _alarms_state["started"] or _alarms_stop.is_set():
            return
        _abandoned[:] = [t for t in _abandoned if t.is_alive()]
        _alarms_state["abandonedAlive"] = len(_abandoned)
        worker = _alarms_threads["worker"]
        age = time.monotonic() - _alarms_state["heartbeat"]
        if worker is None or not worker.is_alive():
            reason = "thread parada"
        elif age > _stuck_after():
            _alarms_state["stuck"] += 1
            if not _store_supports_fence():
                # Sem barreira atômica no store, substituir thread viva permitiria gravação
                # concorrente: modo seguro explícito.
                _set_mode_locked("seguro", f"worker travado há {age:.0f}s e store sem barreira de geração")
                return
            if len(_abandoned) >= ALARMS_MAX_ABANDONED:
                _set_mode_locked(
                    "seguro",
                    f"worker travado há {age:.0f}s e {len(_abandoned)} threads abandonadas vivas; "
                    "sem novo worker até uma terminar (kill -USR1 para a pilha)",
                )
                return
            _abandoned.append(worker)  # a geração muda no spawn: o antigo nunca confirma
            _alarms_state["abandonedAlive"] = len(_abandoned)
            reason = f"ciclo travado há {age:.0f}s"
        else:
            if _alarms_state["mode"] == "seguro" and _alarms_state["fence"]:
                _set_mode_locked("normal", "heartbeat (COMMIT) voltou a avançar")
            return
    _spawn_worker(reason)


def _alarms_watchdog() -> None:
    while not _alarms_stop.wait(ALARMS_WATCHDOG_SECONDS):
        try:
            _check_worker()
        except Exception as exc:  # noqa: BLE001
            print(f"[alarms] watchdog: {exc}", flush=True)


def start_alarms_worker() -> None:
    """Chamado no startup da app (lifespan). Idempotente."""
    with _alarms_lock:
        if _alarms_state["started"]:
            return
        _alarms_stop.clear()
        _alarms_state["started"] = True
        _alarms_state["commitMono"] = time.monotonic()  # prazo do 1º COMMIT conta do startup
    _spawn_worker("startup")
    with _alarms_lock:
        watchdog = threading.Thread(target=_alarms_watchdog, name="rc-alarms-watchdog", daemon=True)
        _alarms_threads["watchdog"] = watchdog
        watchdog.start()


def stop_alarms_worker() -> None:
    with _alarms_lock:
        _alarms_state["started"] = False
        _alarms_state["generation"] = -1  # nenhum worker local segue no laço
        _alarms_stop.set()
        _set_mode_locked("stopped")
        threads = [t for t in _alarms_threads.values() if t is not None]
    try:
        # Invalida no SQLite: espera uma gravação admitida terminar; depois dela nenhuma confirma.
        _claim_generation()
    except Exception as exc:  # noqa: BLE001
        print(f"[alarms] invalidação da geração no shutdown falhou: {exc}", flush=True)
    for thread in threads:
        thread.join(timeout=2.0)


def alarms_worker_status() -> dict:
    with _alarms_lock:
        status = dict(_alarms_state)
    status["heartbeatAgeSeconds"] = (
        round(time.monotonic() - status["heartbeat"], 1) if status["heartbeat"] else None
    )
    # Saúde: idade do último COMMIT de alarmes bem-sucedido (desde o startup se ainda não houve).
    # A troca de worker pelo watchdog NÃO zera esta idade (só zera o prazo do novo worker).
    status["lastCommitAgeSeconds"] = (
        round(time.monotonic() - status["commitMono"], 1) if status["commitMono"] else None
    )
    status["degraded"] = status["mode"] == "seguro" or (
        status["started"] and status["lastCommitAgeSeconds"] is not None
        and status["lastCommitAgeSeconds"] > ALARMS_DEADLINE_SECONDS
    )
    status.pop("commitMono", None)
    return status


@router.get("/api/industrial/alarms")
def alarms(activeOnly: bool = True, user: dict = Depends(require_view)):
    # Só lê. O refresh e o watchdog rodam em fundo, independentes de tráfego.
    return industrial_store.list_alarms(activeOnly)


@router.post("/api/industrial/alarms/ack")
def alarm_ack(payload: AlarmAckPayload, user: dict = Depends(require_operate)):
    item = industrial_store.acknowledge_alarm(payload.alarmKey, actor(user))
    if not item:
        raise HTTPException(status_code=404, detail="Alarme industrial não encontrado")
    return item


@router.get("/api/industrial/process-events")
def process_events(limit: int = 500, generatorId: str | None = None, severity: str | None = None, user: dict = Depends(require_view)):
    return industrial_store.list_process_events(limit, generatorId, severity)


@router.get("/api/industrial/maintenance")
def maintenance(user: dict = Depends(require_view)):
    generators = overlay_generators(db.list_generators())
    return industrial_store.maintenance_status(generators)


@router.post("/api/industrial/maintenance", status_code=status.HTTP_201_CREATED)
def maintenance_create(payload: MaintenancePlanCreate, user: dict = Depends(require_create)):
    try:
        return industrial_store.create_maintenance_plan(payload.to_db(), actor(user))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.patch("/api/industrial/maintenance/{item_id}")
def maintenance_update(item_id: str, payload: MaintenancePlanUpdate, user: dict = Depends(require_edit)):
    try:
        item = industrial_store.update_maintenance_plan(item_id, payload.to_db(), actor(user))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not item:
        raise HTTPException(status_code=404, detail="Plano de manutenção não encontrado")
    return item


@router.post("/api/industrial/maintenance/{item_id}/complete")
def maintenance_complete(item_id: str, payload: MaintenanceComplete, user: dict = Depends(require_edit)):
    item = industrial_store.complete_maintenance(item_id, actor(user), payload.servicedHours, payload.notes)
    if not item:
        raise HTTPException(status_code=404, detail="Plano de manutenção não encontrado")
    return item


@router.get("/api/industrial/maintenance-history")
def maintenance_history(planId: str | None = None, limit: int = 500, user: dict = Depends(require_view)):
    return industrial_store.list_maintenance_history(planId, max(1, min(limit, 2000)))


@router.get("/api/industrial/escalations")
def escalations(user: dict = Depends(require_view)):
    return industrial_store.list_escalation_policies()


@router.post("/api/industrial/escalations", status_code=status.HTTP_201_CREATED)
def escalation_create(payload: EscalationCreate, user: dict = Depends(require_admin)):
    try:
        return industrial_store.create_escalation_policy(payload.to_db(), actor(user))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.patch("/api/industrial/escalations/{item_id}")
def escalation_update(item_id: str, payload: EscalationUpdate, user: dict = Depends(require_admin)):
    try:
        item = industrial_store.update_escalation_policy(item_id, payload.to_db(), actor(user))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not item:
        raise HTTPException(status_code=404, detail="Política de escalonamento não encontrada")
    return item


@router.delete("/api/industrial/escalations/{item_id}", status_code=status.HTTP_204_NO_CONTENT)
def escalation_delete(item_id: str, user: dict = Depends(require_admin)):
    if not industrial_store.delete_escalation_policy(item_id, actor(user)):
        raise HTTPException(status_code=404, detail="Política de escalonamento não encontrada")
    return Response(status_code=status.HTTP_204_NO_CONTENT)
