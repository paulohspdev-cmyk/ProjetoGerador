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
# Prazo de 30 s (ALARMS_DEADLINE_SECONDS): o watchdog checa a cada ALARMS_WATCHDOG_SECONDS o
# heartbeat (fim do último ciclo CONCLUÍDO). Se passar de deadline - período - watchdog, o
# worker é considerado travado: é marcado, recebe-se um token novo e um novo worker é criado
# na hora. O antigo nunca grava: o token é conferido DENTRO da transação, antes do commit
# (commit_guard). Threads abandonadas ainda vivas são limitadas (ALARMS_MAX_ABANDONED).
# Geradores com telemetria pendente são preservados no ciclo; os demais são aplicados.
ALARMS_DEADLINE_SECONDS = 30.0
ALARMS_REFRESH_SECONDS = min(10.0, max(1.0, float(os.environ.get("RC_ALARMS_REFRESH_SECONDS", "10"))))
ALARMS_WATCHDOG_SECONDS = 1.0
ALARMS_MAX_ABANDONED = 3
_alarms_lock = threading.Lock()
_alarms_stop = threading.Event()
_alarms_state = {
    "generation": 0, "started": False, "running": False, "heartbeat": 0.0, "lastRunAt": 0.0,
    "lastCycleSeconds": 0.0, "maxCycleSeconds": 0.0, "runs": 0, "commits": 0, "errors": 0,
    "restarts": 0, "stuck": 0, "overruns": 0, "preservedPending": 0, "skippedPending": 0,
    "staleRejected": 0, "abandonedAlive": 0, "lastError": "",
}
_alarms_threads: dict[str, threading.Thread | None] = {"worker": None, "watchdog": None}
_abandoned: list[threading.Thread] = []


def _stuck_after() -> float:
    """Idade máxima do heartbeat antes de declarar o worker travado."""
    return max(ALARMS_REFRESH_SECONDS, ALARMS_DEADLINE_SECONDS - ALARMS_REFRESH_SECONDS - ALARMS_WATCHDOG_SECONDS)


def _store_supports_fence() -> bool:
    params = inspect.signature(industrial_store.refresh_observed_alarms).parameters
    return "preserve_generator_ids" in params and "commit_guard" in params


def _current_token(token: int) -> bool:
    with _alarms_lock:
        return _alarms_state["started"] and _alarms_state["generation"] == token


class _StaleWorker(RuntimeError):
    """Worker com token antigo (modo sem commit_guard)."""


def _refresh_alarms_once(token: int) -> None:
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
                generators,
                preserve_generator_ids=pending,
                commit_guard=lambda: _current_token(token),
            )
        else:
            # Store sem suporte (PR de banco ainda não aplicado): modo seguro anterior.
            if pending:
                with _alarms_lock:
                    _alarms_state["skippedPending"] += 1
                return
            if not _current_token(token):
                raise _StaleWorker("worker de alarmes invalidado")
            industrial_store.refresh_observed_alarms(generators)
        with _alarms_lock:
            _alarms_state["commits"] += 1
    except Exception as exc:  # noqa: BLE001 - um ciclo com erro não derruba o worker
        rejected = type(exc).__name__ in {"AlarmCommitRejected", "_StaleWorker"}
        with _alarms_lock:
            if rejected:
                _alarms_state["staleRejected"] += 1
            else:
                _alarms_state["errors"] += 1
                _alarms_state["lastError"] = f"{type(exc).__name__}: {exc}"
        if rejected:
            print("[alarms] gravação de worker invalidado recusada (token mudou)", flush=True)
        else:
            print(f"[alarms] falha ao atualizar alarmes observados: {exc}", flush=True)
    finally:
        with _alarms_lock:
            if _alarms_state["generation"] == token:
                _alarms_state["running"] = False
                _alarms_state["lastRunAt"] = time.time()
                _alarms_state["runs"] += 1


def _alarms_worker(token: int) -> None:
    next_start = time.monotonic()
    min_rest = min(1.0, ALARMS_REFRESH_SECONDS / 2)
    while not _alarms_stop.is_set() and _current_token(token):
        started = time.monotonic()
        _refresh_alarms_once(token)
        finished = time.monotonic()
        elapsed = finished - started
        with _alarms_lock:
            if _alarms_state["generation"] != token:
                return
            _alarms_state["heartbeat"] = finished
            _alarms_state["lastCycleSeconds"] = round(elapsed, 3)
            _alarms_state["maxCycleSeconds"] = max(_alarms_state["maxCycleSeconds"], round(elapsed, 3))
            if elapsed > ALARMS_REFRESH_SECONDS:
                _alarms_state["overruns"] += 1
        # Período fixo (trabalho + espera); estouro não acumula, mas sempre há um descanso
        # mínimo para trabalho lento repetido não virar laço sem pausa.
        next_start = max(next_start + ALARMS_REFRESH_SECONDS, finished + (min_rest if elapsed > ALARMS_REFRESH_SECONDS else 0.0))
        _alarms_stop.wait(max(0.0, next_start - time.monotonic()))


def _spawn_worker_locked(reason: str) -> None:
    _alarms_state["generation"] += 1
    _alarms_state["running"] = False
    _alarms_state["heartbeat"] = time.monotonic()
    if reason != "startup":
        _alarms_state["restarts"] += 1
        print(f"[alarms] worker de alarmes recriado pelo watchdog: {reason}", flush=True)
    thread = threading.Thread(
        target=_alarms_worker, args=(_alarms_state["generation"],),
        name=f"rc-alarms-refresh-{_alarms_state['generation']}", daemon=True,
    )
    _alarms_threads["worker"] = thread
    thread.start()


def _check_worker() -> None:
    """Watchdog: recria worker morto ou travado (heartbeat velho), com token novo."""
    with _alarms_lock:
        if not _alarms_state["started"] or _alarms_stop.is_set():
            return
        _abandoned[:] = [t for t in _abandoned if t.is_alive()]
        _alarms_state["abandonedAlive"] = len(_abandoned)
        worker = _alarms_threads["worker"]
        if worker is None or not worker.is_alive():
            _spawn_worker_locked("thread parada")
            return
        age = time.monotonic() - _alarms_state["heartbeat"]
        if age <= _stuck_after():
            return
        if not _store_supports_fence():
            # Sem commit_guard no store, substituir uma thread viva permitiria gravação
            # concorrente: só sinaliza (o PR de banco habilita a substituição).
            if _alarms_state["stuck"] % 30 == 0:
                print(f"[alarms] worker travado há {age:.0f}s (store sem commit_guard)", flush=True)
            _alarms_state["stuck"] += 1
            return
        if len(_abandoned) >= ALARMS_MAX_ABANDONED:
            if _alarms_state["stuck"] % 30 == 0:
                print(f"[alarms] worker travado há {age:.0f}s e {len(_abandoned)} threads abandonadas "
                      "ainda vivas; sem novo worker (use kill -USR1 para a pilha)", flush=True)
            _alarms_state["stuck"] += 1
            return
        _alarms_state["stuck"] += 1
        _abandoned.append(worker)  # o token muda em _spawn_worker_locked: o antigo nunca grava
        _alarms_state["abandonedAlive"] = len(_abandoned)
        _spawn_worker_locked(f"ciclo travado há {age:.0f}s")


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
        _spawn_worker_locked("startup")
        watchdog = threading.Thread(target=_alarms_watchdog, name="rc-alarms-watchdog", daemon=True)
        _alarms_threads["watchdog"] = watchdog
        watchdog.start()


def stop_alarms_worker() -> None:
    with _alarms_lock:
        _alarms_state["started"] = False
        _alarms_state["generation"] += 1  # invalida o token: commit_guard recusa o resto
        _alarms_stop.set()
        threads = [t for t in _alarms_threads.values() if t is not None]
    for thread in threads:
        thread.join(timeout=2.0)


def alarms_worker_status() -> dict:
    with _alarms_lock:
        return dict(_alarms_state)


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
