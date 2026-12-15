from contextlib import asynccontextmanager
import gzip
import logging
import re
import sqlite3
import uuid
from fastapi import Depends, FastAPI, HTTPException, Request, Response, status
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from . import db, domain_store, ibcom_web, ops_store, platform_store, transport_store
from .local_time import format_local
from .auth import (
    authenticate,
    can,
    create_login_session,
    current_user,
    destroy_login_session,
    hash_password,
    public_user,
    VALID_ROLES,
    require,
    require_admin,
    require_audit,
    require_create,
    require_edit,
    require_manage_users,
    require_operate,
    require_remove,
    require_view,
)
from .automation_engine import set_rule_enabled
from .backup_manager import create_full_backup
from .config import (
    ADMIN_EMAIL,
    ADMIN_NAME,
    ADMIN_PASSWORD,
    API_DOCS_ENABLED,
    CORS_ORIGINS,
    LOGIN_LOCK_SECONDS,
    LOGIN_MAX_FAILURES,
    RAPID_BINDINGS_FILE,
    RAPID_COMM_CONFIG,
    RAPID_READER_DLL,
)
from .command_outcome import command_dispatch_failure, finalize_command
from .control import COMMAND_ACTIONS, send_homologated_command
from .diagnostics import system_diagnostics
from .domain_routes import connection_refusal, queue_provision_on_create
from .domain_routes import router as domain_router
from .extra_routes import router as extra_router
from .ops_schemas import (
    AgendaCreate,
    AlarmAckRequest,
    ClientCreate,
    ReportCreate,
    RuleCreate,
    RuleUpdate,
    SettingUpdate,
    SiteCreate,
    WebhookCreate,
    WebhookUpdate,
    WorkOrderCreate,
    WorkOrderUpdate,
)
from .rapid import (
    available_metrics,
    dashboard,
    load_bindings,
    overlay_generators,
    start_ibcom_snapshot_pump,
    stop_ibcom_snapshot_pump,
    trend_for_generator,
)
from .production_guard import validate_production_runtime
from .reporting import generate_report, safe_report_artifact_path
from .schemas import CustomerLogin, CommandRequest, GeneratorCreate, GeneratorUpdate, LoginRequest, UserCreate, UserUpdate
from .security_service import begin_login, finish_login, totp_required, verify_user_totp


@asynccontextmanager
async def lifespan(app: FastAPI):
    validate_production_runtime()
    db.init_db()
    ops_store.init_ops_db()
    platform_store.init_platform_db()
    transport_store.init_transport_db()
    domain_store.init_domain_db()
    try:
        domain_store.sync_legacy_generators()
    except Exception as exc:  # RCG-06 A08: o espelho v3 nunca impede a API de subir
        print(f"[api] sync do domínio v3 falhou no boot; API segue sem espelho atualizado: {exc}", flush=True)
    if ADMIN_PASSWORD:
        try:
            _, created = db.bootstrap_admin(ADMIN_NAME, ADMIN_EMAIL, hash_password(ADMIN_PASSWORD))
            if created:
                print(f"[api] administrador inicial criado: {ADMIN_EMAIL}", flush=True)
        except Exception as exc:
            print(f"[api] falha ao criar administrador inicial: {exc}", flush=True)
    elif db.count_users() == 0:
        print("[api] AVISO: nenhum usuário cadastrado e RC_ADMIN_PASSWORD não foi definido", flush=True)
    ibcom_web.start_background(db.list_generators)
    # FAB-0099: o snapshot IB-COM é gravado pelo processo do coletor (esta API) a cada poucos
    # segundos, sem depender de GET; o worker (RC_IBCOM_WEB_MODE=snapshot) só o lê.
    start_ibcom_snapshot_pump(db.list_generators)
    try:
        yield
    finally:
        stop_ibcom_snapshot_pump()
        ibcom_web.stop_background()


app = FastAPI(
    title="RC Geradores API",
    version="3.0.0",
    description="Backend RC Geradores. Rapid SCADA é a fonte industrial de telemetria e histórico.",
    docs_url="/api/docs" if API_DOCS_ENABLED else None,
    redoc_url="/api/redoc" if API_DOCS_ENABLED else None,
    openapi_url="/api/openapi.json" if API_DOCS_ENABLED else None,
    lifespan=lifespan,
)

_api_log = logging.getLogger("rc-geradores.api")


class JsonGetGZipMiddleware:
    """RCG-08 F10-01: comprime só JSON de GET 200 >= 1 KiB, para cliente com Accept-Encoding gzip.

    O painel consulta /api/generators a cada 15 s; com 100 geradores são ~165 KB por consulta sem
    compressão. Implementação própria, sem depender do comportamento de cada versão do Starlette.
    Nunca comprime:
    - método diferente de GET: POST pode trazer segredo de uso único (token de API, segredo 2FA),
      o que evita BREACH;
    - requisição com Range, ou status diferente de 200 (206 inclusive);
    - Content-Type diferente de application/json (gzip, zip, octet-stream, arquivos);
    - resposta que já tem Content-Encoding;
    - rotas de backup e download/artefato;
    - corpo em vários pedaços (streaming/arquivo) ou menor que 1 KiB.
    """

    MINIMUM_SIZE = 1024
    _EXCLUDED_PATH_PREFIXES = ("/api/backups",)
    _EXCLUDED_PATH_SUFFIXES = ("/download", "/artifact")

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    def _eligible_request(self, scope: Scope) -> bool:
        if scope["type"] != "http" or scope.get("method") != "GET":
            return False
        path = scope.get("path") or ""
        trimmed = path.rstrip("/")
        if any(trimmed == p or trimmed.startswith(p + "/") for p in self._EXCLUDED_PATH_PREFIXES):
            return False
        if trimmed.endswith(self._EXCLUDED_PATH_SUFFIXES):
            return False
        headers = {k.lower(): v for k, v in scope.get("headers") or []}
        if b"range" in headers:
            return False
        accept = headers.get(b"accept-encoding", b"").decode("latin-1").lower()
        # gzip com q=0 (q=0, q=0.0, q=0.000) é recusa explícita do cliente (RFC 9110, 12.4.2).
        return any(p.split(";", 1)[0].strip() == "gzip" and not re.search(r";\s*q=0(?:\.0{0,3})?\s*$", p) for p in accept.split(","))

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if not self._eligible_request(scope):
            await self.app(scope, receive, send)
            return
        start: dict | None = None
        passthrough = False

        async def wrapped_send(message: dict) -> None:
            nonlocal start, passthrough
            if message["type"] == "http.response.start":
                start = message
                return
            if message["type"] != "http.response.body" or start is None:
                await send(message)
                return
            if passthrough:
                await send(message)
                return
            body = message.get("body", b"")
            headers = [(k.lower(), v) for k, v in start.get("headers") or []]
            content_type = next((v for k, v in headers if k == b"content-type"), b"").decode("latin-1").lower()
            compress = (
                start.get("status") == 200
                and content_type.split(";", 1)[0].strip() == "application/json"
                and not any(k == b"content-encoding" for k, _ in headers)
                and not message.get("more_body", False)
                and len(body) >= self.MINIMUM_SIZE
            )
            if not compress:
                passthrough = True
                await send(start)
                await send(message)
                return
            payload = gzip.compress(body, compresslevel=5)
            kept = [(k, v) for k, v in headers if k not in (b"content-length", b"vary")]
            vary = next((v for k, v in headers if k == b"vary"), b"")
            vary = (vary + b", Accept-Encoding") if vary else b"Accept-Encoding"
            start = {**start, "headers": kept + [(b"content-encoding", b"gzip"), (b"content-length", str(len(payload)).encode()), (b"vary", vary)]}
            passthrough = True
            await send(start)
            await send({"type": "http.response.body", "body": payload, "more_body": False})

        await self.app(scope, receive, wrapped_send)


# Registrado ANTES do middleware de observabilidade (fica por dentro dele): o BaseHTTPMiddleware
# reenvia o corpo em pedaços; por dentro dele, a resposta JSON chega inteira em uma mensagem.
app.add_middleware(JsonGetGZipMiddleware)


@app.middleware("http")
async def request_observability(request: Request, call_next):
    request_id = uuid.uuid4().hex
    request.state.request_id = request_id
    try:
        response = await call_next(request)
    except Exception:
        _api_log.exception(
            "unhandled request failure request_id=%s method=%s path=%s",
            request_id,
            request.method,
            request.url.path,
        )
        return JSONResponse(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            content={
                "detail": "Erro interno do servidor",
                "requestId": request_id,
            },
            headers={"X-Request-ID": request_id},
        )
    response.headers["X-Request-ID"] = request_id
    return response


app.add_middleware(
    CORSMiddleware,
    allow_origins=CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
    expose_headers=["X-Request-ID"],
)


def live_generators():
    return overlay_generators(db.list_generators())


def actor(user: dict) -> str:
    return user.get("email") or user.get("name") or user.get("id") or "unknown"


def _generator_integrity_detail(exc: sqlite3.IntegrityError) -> str:
    if isinstance(exc, db.GeneratorFramingConflictError):  # RCG-09 CR-03: motivo já é para o usuário
        return str(exc)
    detail = str(exc).lower()
    if (
        "idx_generators_reverse_identity_unique" in detail
        or "domain controller_connections reverse identity conflict" in detail
        or ("generators.listen_port" in detail and "generators.modbus_unit" in detail)
    ):
        return "Porta TCP reversa e Modbus Unit já estão em uso por outro gerador/controladora"
    if (
        "idx_generators_rapid_device_unique" in detail
        or "generators.rapid_device_num" in detail
        or "domain controller_connections rapid_device_num conflict" in detail
    ):
        return "Rapid Device já está associado a outro gerador/controladora"
    if "generators.tag" in detail:
        return "Tag de gerador já cadastrada"
    return "Conflito de integridade no cadastro do gerador"


def _agenda_public(item: dict) -> dict:
    return {**item, "when": item.get("when_text") or "", "generatorId": item.get("generator_id")}


def _rule_public(item: dict) -> dict:
    return {
        **item,
        "trigger": item.get("trigger_text") or "",
        "action": item.get("action_text") or "",
        "safetyState": item.get("safety_state") or "draft",
    }


def _site_public(item: dict) -> dict:
    return {
        **item,
        "clientId": item.get("client_id"),
        "clientName": item.get("client_name") or "",
        "lat": item.get("latitude"),
        "lng": item.get("longitude"),
    }


def _backup_public(item: dict) -> dict:
    created = int(item.get("created_at") or 0)
    size = int(item.get("size_bytes") or 0)
    return {
        **item,
        "when": format_local(created) or "—",  # FAB-0126 (13): fuso da operação
        "size": f"{size / (1024 * 1024):.1f} MB" if size else "0 MB",
        "type": item.get("type") or "Manual",
        "result": item.get("result") or "—",
    }


def _visible_settings(user: dict, settings: dict) -> dict:
    if can(user, "admin"):
        return settings
    # Only boolean UI preferences are shared; arbitrary config keys are private.
    return {key: value for key, value in settings.items() if key.startswith("switch.") and isinstance(value, bool)}


def _ops_payload(user: dict) -> dict:
    raw = ops_store.bootstrap_payload()
    if not can(user, "admin"):
        raw["backups"] = []
        raw["webhooks"] = []
    raw["settings"] = _visible_settings(user, raw["settings"])
    return {
        **raw,
        "sites": [_site_public(x) for x in raw["sites"]],
        "agenda": [_agenda_public(x) for x in raw["agenda"]],
        "rules": [_rule_public(x) for x in raw["rules"]],
        "backups": [_backup_public(x) for x in raw["backups"]],
        "fieldDevices": platform_store.list_field_devices(),
        "notifications": platform_store.list_notifications(100),
        "scheduler": platform_store.list_scheduler_jobs(),
    }


# ---------------------------------------------------------------------------
# Saúde e autenticação
# ---------------------------------------------------------------------------
@app.get("/api/health")
def health():
    return {"ok": True, "service": "rc-geradores-api", "version": app.version, "bootstrapRequired": db.count_users() == 0}


@app.get("/api/system/health")
def system_health(user: dict = Depends(require_view)):
    return system_diagnostics()


@app.post("/api/auth/login")
def auth_login(payload: LoginRequest, request: Request, response: Response):
    return _login(payload, request, response, payload.email, False)


@app.post("/api/auth/login/customer")
def customer_login(payload: CustomerLogin, request: Request, response: Response):
    return _login(payload, request, response, db.customer_login_email(payload.tag), True)


def _login(payload, request, response, identifier, customer):
    login, allowed, retry = begin_login(identifier or "cliente:" + payload.tag.strip().lower(), request, LOGIN_MAX_FAILURES, LOGIN_LOCK_SECONDS)
    if not allowed:
        raise HTTPException(status_code=429, detail="Muitas tentativas. Tente novamente mais tarde.", headers={"Retry-After": str(retry)})

    user = authenticate(identifier, payload.password) if identifier else None
    if not user or (user["role"] == "cliente") != customer:
        finish_login(login, ok=False)
        db.add_audit((identifier or "cliente").strip().lower(), "login_failed", "session", "-", "credenciais inválidas")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Gerador ou senha inválidos" if customer else "E-mail ou senha inválidos")

    if totp_required(user) and not verify_user_totp(user, payload.otp):
        finish_login(login, ok=False)
        db.add_audit(user["email"], "login_2fa_failed", "session", user["id"], "TOTP inválido/ausente")
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Código 2FA obrigatório ou inválido")

    finish_login(login, ok=True)
    result = create_login_session(user, request, response)
    db.add_audit(user["email"], "login", "session", user["id"], "login efetuado")
    return {**result, "twoFactorEnabled": totp_required(user)}


@app.post("/api/auth/logout", status_code=status.HTTP_204_NO_CONTENT)
def auth_logout(request: Request, response: Response):
    token_user = None
    try:
        token_user = current_user(request)
    except HTTPException:
        pass
    destroy_login_session(request, response)
    if token_user:
        db.add_audit(actor(token_user), "logout", "session", token_user["id"], "logout efetuado")
    return Response(status_code=status.HTTP_204_NO_CONTENT, headers=response.headers)


@app.get("/api/auth/me")
def auth_me(user: dict = Depends(current_user)):
    return {**public_user(user), "twoFactorEnabled": totp_required(user)}


# ---------------------------------------------------------------------------
# Usuários
# ---------------------------------------------------------------------------
@app.get("/api/users")
def users_list(user: dict = Depends(require_manage_users)):
    return [public_user(item, include_rentals=True) for item in db.list_users()]


@app.post("/api/users", status_code=status.HTTP_201_CREATED)
def users_create(payload: UserCreate, user: dict = Depends(require_manage_users)):
    if payload.role not in VALID_ROLES:
        raise HTTPException(status_code=422, detail="Perfil inválido")
    email = payload.email.strip()
    if payload.role == "cliente":
        if not payload.rentals:
            raise HTTPException(status_code=422, detail="Selecione ao menos um gerador")
        email = f"cliente-{uuid.uuid4().hex}@portal.invalid"
    elif len(email) < 3:
        raise HTTPException(status_code=422, detail="Informe o e-mail")
    try:
        created = db.create_user({"name": payload.name, "email": email, "password_hash": hash_password(payload.password), "role": payload.role, "rentals": payload.rentals, "active": True}, actor=actor(user))
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail="Já existe um usuário com este e-mail") from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return public_user(created, include_rentals=True)


@app.patch("/api/users/{user_id}")
def users_update(user_id: str, payload: UserUpdate, user: dict = Depends(require_manage_users)):
    target = db.get_user(user_id)
    if not target:
        raise HTTPException(status_code=404, detail="Usuário não encontrado")
    patch = payload.model_dump(exclude_unset=True)
    new_role = patch.get("role", target["role"])
    new_active = patch.get("active", target["active"])
    if (target["role"] == "cliente") != (new_role == "cliente"):
        raise HTTPException(status_code=422, detail="Crie uma conta separada para o acesso de cliente")
    if new_role not in VALID_ROLES:
        raise HTTPException(status_code=422, detail="Perfil inválido")
    if target["role"] == "administrador" and db.count_active_admins() <= 1 and (new_role != "administrador" or new_active is False):
        raise HTTPException(status_code=409, detail="Não é possível desativar ou rebaixar o último administrador")
    db_patch = {key: value for key, value in patch.items() if key != "password"}
    if patch.get("password"):
        db_patch["password_hash"] = hash_password(patch["password"])
    try:
        updated = db.update_user(user_id, db_patch, actor=actor(user))
    except db.LastAdminError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return public_user(updated, include_rentals=True)


@app.delete("/api/users/{user_id}", status_code=status.HTTP_204_NO_CONTENT)
def users_delete(user_id: str, user: dict = Depends(require_manage_users)):
    target = db.get_user(user_id)
    if not target:
        raise HTTPException(status_code=404, detail="Usuário não encontrado")
    if target["id"] == user["id"]:
        raise HTTPException(status_code=409, detail="Você não pode excluir o próprio usuário")
    if target["role"] == "administrador" and target["active"] and db.count_active_admins() <= 1:
        raise HTTPException(status_code=409, detail="Não é possível excluir o último administrador")
    try:
        db.delete_user(user_id, actor=actor(user))
    except db.LastAdminError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return Response(status_code=status.HTTP_204_NO_CONTENT)


# ---------------------------------------------------------------------------
# Geradores e dados industriais
# ---------------------------------------------------------------------------

def _approved_modem_for_reverse_port(remote_port: int) -> dict | None:
    port = int(remote_port or 0)
    matches = []
    for item in platform_store.list_field_devices("modem"):
        if not item.get("active"):
            continue
        if str(item.get("status") or "").strip().lower() not in {
            "approved_unlinked",
            "approved_linked",
        }:
            continue
        metadata = item.get("metadata") or {}
        try:
            admission_port = int(metadata.get("admissionPort") or 0)
        except (TypeError, ValueError):
            continue
        if admission_port == port:
            matches.append(item)
    if len(matches) > 1:
        raise ValueError(
            f"Mais de um modem aprovado está associado à porta TCP {port}; "
            "corrija o inventário antes de cadastrar o gerador"
        )
    return matches[0] if matches else None

_CARD_METRICS = frozenset("""
    rpm oil_pressure coolant_temperature fuel_level fuel_rate battery_voltage alternator_voltage
    maintenance_hours run_hours frequency mains_frequency power_kw mains_power_kw power_factor
    engine_load current_l1 current_l2 current_l3 voltage_l1 voltage_l2 voltage_l3 voltage_l1_l2
    mains_voltage_l1 mains_voltage_l2 mains_voltage_l3 mains_voltage_l1_l2
    power_factor_l1 power_factor_l2 power_factor_l3 mcb_closed gcb_closed controller_mode_raw
    controller_status_flags_raw nominal_power_kw nominal_power fuel_capacity_l fuel_capacity
    oil_warning_bar oil_shutdown_bar coolant_warning_c fuel_warning_l fuel_shutdown_l
""".split())


_RENTAL_LAST_KNOWN = frozenset({"fuel_level", "maintenance_hours", "run_hours"})


def _rental_card(item, fresh, stale):
    # Leitura atual e apenas as três últimas medições persistentes do equipamento
    # autorizado. O número substitui o ID interno; nunca expõe séries históricas.
    values = item.get("metrics") or {}
    defined = set(item.get("definedMetrics", values)) - stale
    metrics = {k: v for k, v in values.items()
               if fresh and k in _CARD_METRICS and k in defined and v is not None}
    states = item.get("metricStates") or {}
    last_known = {
        k: values[k] for k in _RENTAL_LAST_KNOWN
        if k in values and values[k] is not None
        and (states.get(k, {}).get("lastKnown") is True or k in stale)
        and k not in metrics
    }
    fields = ("tag", "controller", "controllerType", "enabled", "status", "communication",
              "communicating", "telemetryStale", "powerTopology", "powerTopologySource",
              "nominalPower", "nominalPowerSource", "fuelCapacityLiters", "fuelCapacitySource")
    card = {key: item[key] for key in fields if key in item}
    card.update(id=item["tag"], metrics={**metrics, **last_known}, definedMetrics=list(metrics),
                staleMetrics=sorted(last_known),
                alarmState=item.get("alarmState") if fresh else None)
    for name in ("metricUnits", "metricLimits"):
        card[name] = {k: v for k, v in (item.get(name) or {}).items() if k in _CARD_METRICS}
    for name, key in (("mode", "controller_mode_raw"), ("gcb", "gcb_closed"), ("mcb", "mcb_closed")):
        if key in metrics:
            card[name] = item.get(name)
    for name, prefix in (("gen", "voltage_"), ("mains", "mains_voltage_")):
        card[name] = {phase: metrics.get(prefix + phase) for phase in ("l1", "l2", "l3")}
    return card


@app.get("/api/customer/generators")
def customer_generators(response: Response, user: dict = Depends(require("view_rentals"))):
    import time

    response.headers["Cache-Control"] = "private, no-store"
    today = format_local(time.time(), "%Y-%m-%d")
    rentals = db.rentals_for(user["id"])
    allowed = {gid for gid, end in rentals.items() if today and end >= today}
    if not allowed:
        return []
    # Nunca enviar inventário, rede, dados de outros clientes ou histórico anterior.
    result = []
    for item in live_generators():
        if item["id"] not in allowed:
            continue
        stale = set(item.get("staleMetrics") or [])
        metrics = item.get("metrics") or {}
        keys = ("fuel_level", "run_hours", "frequency", "power_kw", "rpm",
                "voltage_l1", "voltage_l2", "voltage_l3", "current_l1", "current_l2", "current_l3")
        fresh = item.get("communicating") and not item.get("telemetryStale")
        result.append({
            "tag": item["tag"],
            "endDate": rentals[item["id"]],
            "card": _rental_card(item, fresh, stale),
            "fuelUnit": (item.get("metricUnits") or {}).get("fuel_level"),
            "communication": item.get("communication"),
            "alarms": item.get("alarms") if fresh and not stale.intersection({"alarm_count", "alarm_active"}) else None,
            "metrics": {k: metrics.get(k) if fresh and k not in stale else None for k in keys},
        })
    return result


@app.get("/api/generators")
def generators_list(user: dict = Depends(require_view)):
    return live_generators()


@app.get("/api/generators/{generator_id}")
def generator_get(generator_id: str, user: dict = Depends(require_view)):
    item = next((g for g in live_generators() if g["id"] == generator_id or g["tag"].lower() == generator_id.lower()), None)
    if not item:
        raise HTTPException(status_code=404, detail="Gerador não encontrado")
    return item


@app.post("/api/generators", status_code=status.HTTP_201_CREATED)
def generator_create(payload: GeneratorCreate, user: dict = Depends(require_create)):
    record = payload.to_db()
    actor_name = actor(user)
    refusal = connection_refusal({**record, "enabled": record.get("enabled", 1)})
    if refusal:  # RCG-09 CR-03: antes do INSERT; nada fica gravado
        raise HTTPException(status_code=refusal[0], detail=refusal[1])
    approved_modem = None
    if record.get("transport") == "reverse_tcp":
        try:
            if payload.modemId:
                approved_modem = platform_store.require_approved_inventory_modem(payload.modemId)
                metadata = approved_modem.get("metadata") or {}
                admission_port = int(
                    metadata.get("admissionPort") or approved_modem.get("listen_port") or 0
                )
                if admission_port != int(record.get("listen_port") or 0):
                    raise ValueError("Modem aprovado não pertence à porta reverse TCP informada")
            else:
                approved_modem = _approved_modem_for_reverse_port(record.get("listen_port") or 0)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if not approved_modem:
            raise HTTPException(
                status_code=409,
                detail=(
                    "Cadastre e aprove primeiro o modem que chegou ao servidor. "
                    f"Nenhum modem aprovado está associado à porta TCP {record.get('listen_port')}."
                ),
            )
    elif record.get("transport") == "rtu_over_tcp" or (
        record.get("transport") == "modbus_tcp_direct" and payload.modemId
    ):
        # RCG-09 Fase 2: "POR IP" (modbus_tcp_direct) usa só host/porta no provisionador, sem
        # modem nem bridge; o modem é opcional e, se informado, validado e vinculado. O gateway
        # Ethernet (rtu_over_tcp) mantém a exigência.
        try:
            approved_modem = platform_store.require_approved_inventory_modem(payload.modemId)
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    try:
        created = db.create_generator(record, actor=actor_name)
        if approved_modem:
            platform_store.link_modem_to_generator(approved_modem["id"], created["id"], actor_name)
    except db.GeneratorTagConflictError as exc:  # RCG-06 B02: checada na transação do INSERT
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail=_generator_integrity_detail(exc)) from exc
    except ValueError as exc:
        if "created" in locals() and created:
            db.delete_generator(created["id"], actor=actor_name)
            domain_store.remove_legacy_generator(created["id"])
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    domain_store.sync_legacy_generators()
    provision = queue_provision_on_create(created, user)
    return {**overlay_generators([created])[0], **provision}


def _require_modem_link_allowed(modem_id: str, generator: dict) -> None:
    """FAB-0109 M9: as regras de platform_store.link_modem_to_generator, sem gravar nada.

    Validado ANTES do update: antes o update comitava e o vínculo recusado só dava 422 depois.
    """
    transport = str(generator.get("transport") or "")
    if transport == "reverse_tcp":
        port = int(generator.get("listen_port") or 0)
        try:
            platform_store.require_approved_modem(modem_id, port)
        except ValueError:
            modem = platform_store.require_approved_inventory_modem(modem_id)
            metadata = dict(modem.get("metadata") or {})
            admission_port = int(metadata.get("admissionPort") or modem.get("listen_port") or 0)
            if admission_port != port:
                raise ValueError("Modem aprovado não pertence à porta reverse TCP do gerador")
    elif transport in {"modbus_tcp_direct", "rtu_over_tcp"}:
        platform_store.require_approved_inventory_modem(modem_id)
    else:
        raise ValueError("Este transporte não utiliza modem de campo")


def _revert_generator_patch(generator_id: str, before: dict, written: dict, keys, actor_name: str) -> list:
    """FAB-0109 M9: desfaz o PATCH quando o vínculo do modem é recusado DEPOIS do update.

    A validação prévia fecha as recusas estáticas; esta compensação fecha a corrida (o modem muda
    de estado entre a validação e o vínculo). Q01 rev 74: a reversão é compare-and-swap por campo
    numa transação (db.revert_generator_fields): só volta o campo que ainda tem o valor gravado
    por este PATCH; edição concorrente, mesmo no meio da reversão, nunca é sobrescrita.
    Devolve os campos restaurados.
    """
    changed = [key for key in keys if key in before and written.get(key) != before.get(key)]
    return db.revert_generator_fields(
        generator_id,
        {key: written.get(key) for key in changed},
        {key: before.get(key) for key in changed},
        actor=f"{actor_name} (desfeito: vínculo do modem recusado)",
    )


def _resync_mirror_after_revert(generator_id: str) -> str | None:
    """Ressincroniza o espelho v3 a partir do banco (após desfazer o PATCH). Devolve o erro, se houver.

    Q01 rev 78: ``require_generator_id`` faz o sincronizador levantar se justamente este gerador
    foi pulado (ele engole a falha por gerador e só a registra em LAST_SYNC_SKIPPED).
    """
    try:
        domain_store.sync_legacy_generators(require_generator_id=generator_id)
    except Exception as exc:  # noqa: BLE001 - relatado ao chamador
        return f"{type(exc).__name__}: {exc}"
    return None


@app.patch("/api/generators/{generator_id}")
def generator_update(generator_id: str, payload: GeneratorUpdate, user: dict = Depends(require_edit)):
    if payload.enabled is not None:
        raise HTTPException(
            status_code=409,
            detail="Ativação e desativação exigem o fluxo administrativo de reconfiguração industrial.",
        )
    actor_name = actor(user)
    current = None
    changes = payload.to_db()
    if {"transport", "listen_port", "controller_model"} & changes.keys():
        current = db.get_generator(generator_id)
        if not current:
            raise HTTPException(status_code=404, detail="Gerador não encontrado")
        refusal = connection_refusal({**current, **changes}, exclude_id=current["id"])
        if refusal:  # RCG-09 CR-03: antes do UPDATE; nada fica gravado
            raise HTTPException(status_code=refusal[0], detail=refusal[1])
    if payload.modemId:
        current = db.get_generator(generator_id)
        if not current:
            raise HTTPException(status_code=404, detail="Gerador não encontrado")
        try:
            # Valida contra o estado APÓS o PATCH (transporte/porta podem mudar junto).
            _require_modem_link_allowed(payload.modemId, {**current, **payload.to_db()})
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    try:
        updated = db.update_generator(generator_id, payload.to_db(), actor=actor_name)
        if updated and payload.modemId:
            try:
                platform_store.link_modem_to_generator(payload.modemId, updated["id"], actor_name)
            except ValueError as exc:
                # Corrida: o modem mudou entre a validação e o vínculo. Nada fica gravado.
                try:
                    _revert_generator_patch(generator_id, current, updated, payload.to_db().keys(), actor_name)
                except Exception as revert_exc:  # nunca 422 silencioso com o PATCH gravado
                    _resync_mirror_after_revert(generator_id)
                    raise HTTPException(
                        status_code=500,
                        detail=(
                            f"Vínculo do modem recusado ({exc}) e a reversão do PATCH falhou "
                            f"({type(revert_exc).__name__}: {revert_exc}); confira o gerador"
                        ),
                    ) from exc
                # Q01 rev 77: um sync concorrente pode ter levado o estado temporário (porta/nome
                # do PATCH) ao espelho v3; o espelho volta a refletir o banco restaurado.
                mirror_error = _resync_mirror_after_revert(generator_id)
                if mirror_error:
                    raise HTTPException(
                        status_code=500,
                        detail=(
                            f"Vínculo do modem recusado ({exc}); PATCH desfeito no banco, mas o espelho v3 "
                            f"não foi ressincronizado ({mirror_error})"
                        ),
                    ) from exc
                raise
    except db.GeneratorTagConflictError as exc:  # RCG-06 B02: checada na transação do UPDATE
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail=_generator_integrity_detail(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not updated:
        raise HTTPException(status_code=404, detail="Gerador não encontrado")
    domain_store.sync_legacy_generators()
    return overlay_generators([updated])[0]


@app.delete("/api/generators/{generator_id}", status_code=status.HTTP_204_NO_CONTENT)
def generator_delete(generator_id: str, user: dict = Depends(require_remove)):
    current = db.get_generator(generator_id)
    if not current:
        raise HTTPException(status_code=404, detail="Gerador não encontrado")
    if any(
        str(item.get("generator_id") or "") == current["id"]
        for item in load_bindings()
    ):
        raise HTTPException(
            status_code=409,
            detail="Equipamento possui integração industrial ativa. Use a retirada segura.",
        )
    if not db.delete_generator(generator_id, actor=actor(user)):
        raise HTTPException(status_code=404, detail="Gerador não encontrado")
    domain_store.remove_legacy_generator(current["id"])
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@app.post("/api/generators/{generator_id}/commands/{action}")
async def generator_command(generator_id: str, action: str, payload: CommandRequest, user: dict = Depends(require_operate)):
    action = action.strip().lower()
    if action not in COMMAND_ACTIONS:
        raise HTTPException(status_code=422, detail="Ação industrial desconhecida")
    if payload.confirmation.strip().upper() != action.upper():
        raise HTTPException(status_code=422, detail=f"Confirmação deve ser {action.upper()}")
    generator = db.get_generator(generator_id)
    if not generator:
        raise HTTPException(status_code=404, detail="Gerador não encontrado")
    if not generator.get("enabled"):
        raise HTTPException(status_code=409, detail="Gerador desabilitado")
    try:
        result = await send_homologated_command(generator, action)
    except Exception as exc:
        # 409 só para recusa pré-envio; qualquer outra falha do despacho = indeterminado (200).
        return command_dispatch_failure(
            exc, actor=actor(user), action=action, generator_id=generator["id"]
        )
    # RCG-07 FAB-0089 (B3/N08): depois do envio, auditoria não muda o estado; só "rejected" é 409.
    return finalize_command(result, actor=actor(user), action=action, generator_id=generator["id"])


@app.get("/api/generators/{generator_id}/metrics")
def generator_metrics(generator_id: str, user: dict = Depends(require_view)):
    generator = db.get_generator(generator_id)
    if not generator:
        raise HTTPException(status_code=404, detail="Gerador não encontrado")
    return available_metrics(generator)


@app.get("/api/generators/{generator_id}/trends/{metric}")
def generator_trend(generator_id: str, metric: str, hours: int = 24, archiveBit: int = 1, user: dict = Depends(require_view)):
    generator = db.get_generator(generator_id)
    if not generator:
        raise HTTPException(status_code=404, detail="Gerador não encontrado")
    try:
        return trend_for_generator(generator, metric, hours=hours, archive_bit=archiveBit)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except TimeoutError as exc:
        raise HTTPException(status_code=504, detail=str(exc)) from exc
    except ConnectionError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get("/api/dashboard")
def dashboard_get(user: dict = Depends(require_view)):
    return dashboard(live_generators())


@app.get("/api/events")
def events_get(
    limit: int = 200,
    generator_id: str | None = None,
    user: dict = Depends(require_view),
):
    return db.list_events(limit, generator_id=generator_id)


@app.get("/api/audit")
def audit_get(limit: int = 200, user: dict = Depends(require_audit)):
    return db.list_audit(limit)


@app.get("/api/controller-bindings")
def controller_bindings(user: dict = Depends(require_view)):
    from .rapid import load_bindings
    return load_bindings()


# ---------------------------------------------------------------------------
# Gestão, manutenção, agenda, automação e integrações
# ---------------------------------------------------------------------------
@app.get("/api/ops/bootstrap")
def ops_bootstrap(user: dict = Depends(require_view)):
    return _ops_payload(user)


@app.get("/api/clients")
def clients_list(user: dict = Depends(require_view)):
    return ops_store.list_clients()


@app.post("/api/clients", status_code=status.HTTP_201_CREATED)
def clients_create(payload: ClientCreate, user: dict = Depends(require_create)):
    try:
        return ops_store.create_client(payload.model_dump(), actor(user))
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail="Cliente já cadastrado") from exc


@app.get("/api/sites")
def sites_list(user: dict = Depends(require_view)):
    return [_site_public(x) for x in ops_store.list_sites()]


@app.post("/api/sites", status_code=status.HTTP_201_CREATED)
def sites_create(payload: SiteCreate, user: dict = Depends(require_create)):
    try:
        return _site_public(ops_store.create_site(payload.to_db(), actor(user)))
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail="Unidade/site já cadastrado ou cliente inválido") from exc


@app.get("/api/work-orders")
def work_orders_list(user: dict = Depends(require_view)):
    return ops_store.list_work_orders()


@app.post("/api/work-orders", status_code=status.HTTP_201_CREATED)
def work_orders_create(payload: WorkOrderCreate, user: dict = Depends(require_create)):
    try:
        return ops_store.create_work_order(payload.to_db(), actor(user))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.patch("/api/work-orders/{item_id}")
def work_orders_update(item_id: str, payload: WorkOrderUpdate, user: dict = Depends(require_edit)):
    updated = ops_store.update_work_order(item_id, payload.model_dump(exclude_unset=True), actor(user))
    if not updated:
        raise HTTPException(status_code=404, detail="Ordem de serviço não encontrada")
    return updated


@app.get("/api/agenda")
def agenda_list(user: dict = Depends(require_view)):
    return [_agenda_public(x) for x in ops_store.list_agenda()]


@app.post("/api/agenda", status_code=status.HTTP_201_CREATED)
def agenda_create(payload: AgendaCreate, user: dict = Depends(require_create)):
    try:
        return _agenda_public(ops_store.create_agenda(payload.to_db(), actor(user)))
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@app.get("/api/automation/rules")
def rules_list(user: dict = Depends(require_view)):
    return [_rule_public(x) for x in ops_store.list_rules()]


@app.post("/api/automation/rules", status_code=status.HTTP_201_CREATED)
def rules_create(payload: RuleCreate, user: dict = Depends(require_admin)):
    return _rule_public(ops_store.create_rule(payload.model_dump(), actor(user)))


@app.patch("/api/automation/rules/{item_id}")
def rules_update(item_id: str, payload: RuleUpdate, user: dict = Depends(require_admin)):
    patch = payload.to_db()
    enabled = patch.pop("enabled", None)
    updated = ops_store.update_rule(item_id, patch, actor(user))
    if not updated:
        raise HTTPException(status_code=404, detail="Regra não encontrada")
    if enabled is not None:
        try:
            updated = set_rule_enabled(item_id, enabled, actor(user))
        except ValueError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _rule_public(updated)


@app.get("/api/reports")
def reports_list(user: dict = Depends(require_view)):
    return ops_store.list_reports()


@app.post("/api/reports", status_code=status.HTTP_201_CREATED)
def reports_create(payload: ReportCreate, user: dict = Depends(require_create)):
    if payload.format.upper() not in {"CSV", "XLSX", "PDF"}:
        raise HTTPException(status_code=422, detail="Formato inválido")
    report = ops_store.create_report(payload.model_dump(), actor(user))
    try:
        generate_report(report, live_generators())
    except Exception as exc:
        raise HTTPException(status_code=500, detail="Falha ao gerar relatório") from exc
    return next(
        (item for item in ops_store.list_reports() if item["id"] == report["id"]),
        report,
    )


@app.get("/api/reports/{report_id}/download")
def reports_download(report_id: str, user: dict = Depends(require_view)):
    report = next((x for x in ops_store.list_reports() if x["id"] == report_id), None)
    if not report:
        raise HTTPException(status_code=404, detail="Relatório não encontrado")
    artifact = platform_store.get_report_artifact(report_id)
    if not artifact:
        raise HTTPException(
            status_code=410,
            detail="Artefato do relatório não está mais disponível. Gere uma nova fotografia operacional.",
        )
    try:
        path = safe_report_artifact_path(artifact["path"])
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not path.exists() or not path.is_file():
        raise HTTPException(
            status_code=410,
            detail="Artefato do relatório não está mais disponível. Gere uma nova fotografia operacional.",
        )
    media_type = artifact["media_type"]
    return FileResponse(path, media_type=media_type, filename=path.name)


@app.get("/api/webhooks")
def webhooks_list(user: dict = Depends(require_admin)):
    return ops_store.list_webhooks()


@app.post("/api/webhooks", status_code=status.HTTP_201_CREATED)
def webhooks_create(payload: WebhookCreate, user: dict = Depends(require_admin)):
    if not payload.url.lower().startswith(("https://", "http://")):
        raise HTTPException(status_code=422, detail="URL de webhook inválida")
    return ops_store.create_webhook(payload.model_dump(), actor(user))


@app.patch("/api/webhooks/{item_id}")
def webhooks_update(item_id: str, payload: WebhookUpdate, user: dict = Depends(require_admin)):
    patch = payload.model_dump(exclude_unset=True)
    if "url" in patch and not str(patch["url"]).lower().startswith(("https://", "http://")):
        raise HTTPException(status_code=422, detail="URL de webhook inválida")
    if "status" in patch and patch["status"] not in {"Ativo", "Pausado"}:
        raise HTTPException(status_code=422, detail="Status de webhook inválido")
    updated = ops_store.update_webhook(item_id, patch, actor(user))
    if not updated:
        raise HTTPException(status_code=404, detail="Webhook não encontrado")
    return updated


@app.get("/api/settings")
def settings_list(user: dict = Depends(require_view)):
    return _visible_settings(user, ops_store.list_settings())


@app.put("/api/settings/{key}")
def settings_update(key: str, payload: SettingUpdate, user: dict = Depends(require_admin)):
    if not key or len(key) > 120:
        raise HTTPException(status_code=422, detail="Chave de configuração inválida")
    return ops_store.set_setting(key, payload.value, actor(user))


@app.get("/api/backups")
def backups_list(user: dict = Depends(require_admin)):
    return [_backup_public(x) for x in ops_store.list_backups()]


@app.post("/api/backups", status_code=status.HTTP_201_CREATED)
def backups_create(user: dict = Depends(require_admin)):
    result = create_full_backup(actor(user))
    if result.get("result") != "OK":
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Backup não foi concluído. Consulte o histórico de backups e a auditoria.",
        )
    return _backup_public(result)


@app.get("/api/alarms/ack")
def alarm_acks_list(user: dict = Depends(require_view)):
    return ops_store.list_alarm_acks()


@app.post("/api/alarms/ack", status_code=status.HTTP_201_CREATED)
def alarm_ack(payload: AlarmAckRequest, user: dict = Depends(require_operate)):
    return ops_store.ack_alarm(payload.alarmKey, actor(user))


app.include_router(extra_router)
app.include_router(domain_router)
