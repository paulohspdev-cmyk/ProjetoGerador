import asyncio
import json
import os
import time
from pathlib import Path

from . import db, domain_store, ibcom_web, ig4_prod, ignt_basebox, il4_amf25, icnt
from .binding_store import load_runtime_bindings
from .config import CONTROL_SOCKET
from .controller_library import (
    command_firmware_approval,
    command_homologation_decision,
    pack_for_model,
    pack_is_production_ready,
)

COMMAND_ACTIONS = frozenset({
    "start", "stop", "off", "auto", "manual", "test",
    "mcb_open", "mcb_close", "gcb_open", "gcb_close", "paralleling",
})

def require_pack_command_homologation(pack: dict, action: str, generator_id: object = None) -> dict:
    """Toda ação de comando exige a homologação declarada no próprio pack (RCG-07 FAB-0089, H05).

    Regra única em controller_library.command_homologation_decision: operação normal só com
    fieldState field_validated; 1ª validação só em modo de validação em campo configurado para
    o gerador. Allowlist e gate de ambiente apenas restringem. Devolve a decisão (modo).
    """
    decision = command_homologation_decision(pack, action, generator_id)
    if not decision["allowed"]:
        raise ValueError(f"Controle bloqueado: {decision['reason']}")
    return decision


def _audit_field_validation_use(generator: dict, action: str, contract: dict) -> None:
    """Cada comando liberado pelo modo de validação em campo fica na auditoria ANTES do envio.

    Sem registro não há envio (fail-closed, nada escrito).
    """
    if contract.get("homologationMode") != "field_validation":
        return
    expires = time.strftime(
        "%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(contract.get("fieldValidationExpiresAt") or 0))
    )
    try:
        db.add_audit(
            "system",
            f"command_{action}_field_validation_mode",
            "generator",
            str(generator.get("id") or ""),
            f"{action.upper()} liberado pelo modo de validação em campo; janela expira {expires}",
        )
    except Exception as exc:
        raise ValueError(
            "Controle bloqueado: uso do modo de validação em campo não pôde ser registrado na auditoria"
        ) from exc


def _validated_binding(generator: dict) -> dict:
    generator_id = str(generator.get("id") or "")
    rapid_device = int(generator.get("rapid_device_num") or 0)
    if not generator_id or rapid_device <= 0:
        raise ValueError("Gerador sem identidade Rapid válida para controle")

    binding = next(
        (
            item
            for item in load_runtime_bindings()
            if str(item.get("generator_id") or "") == generator_id
        ),
        None,
    )
    if not binding:
        raise ValueError("Controle bloqueado: binding Rapid ativo não pertence ao gerador")

    expected = {
        "controller_type": str(generator.get("controller_type") or "").upper(),
        "controller_model": str(generator.get("controller_model") or "").strip().lower(),
        "transport": str(generator.get("transport") or ""),
        "listen_port": int(generator.get("listen_port") or 0),
        "modbus_unit": int(generator.get("modbus_unit") or 0),
        "rapid_device_num": rapid_device,
    }
    actual = {
        "controller_type": str(binding.get("controller_type") or "").upper(),
        "controller_model": str(binding.get("controller_model") or "").strip().lower(),
        "transport": str(binding.get("transport") or ""),
        "listen_port": int(binding.get("listen_port") or 0),
        "modbus_unit": int(binding.get("modbus_unit") or 0),
        "rapid_device_num": int(binding.get("rapid_device_num") or 0),
    }
    if actual != expected:
        raise ValueError("Controle bloqueado: cadastro e binding Rapid divergem")
    return binding


def _validated_controller_firmware(generator: dict, pack: dict) -> str:
    generator_id = str(generator.get("id") or "")
    model = str(generator.get("controller_model") or "").strip().casefold()
    assets = [
        item
        for item in domain_store.list_assets()
        if str(item.get("legacy_generator_id") or "") == generator_id
    ]
    if len(assets) != 1:
        raise ValueError(
            "Controle bloqueado: inventário da controladora não está vinculado de forma única ao gerador"
        )

    controllers = [
        item
        for item in domain_store.list_controllers(str(assets[0].get("id") or ""))
        if item.get("enabled", True)
        and str(item.get("model") or "").strip().casefold() == model
    ]
    if len(controllers) != 1:
        raise ValueError(
            "Controle bloqueado: inventário possui zero ou múltiplas controladoras compatíveis"
        )

    firmware = str(controllers[0].get("firmware") or "").strip()
    if not firmware and model == "inteligen nt basebox" and ibcom_web.supports(generator):
        web_data, web_error = ibcom_web.telemetry(generator)
        if web_data and not web_error:
            age = max(0, int(__import__("time").time()) - int(web_data.get("at") or 0))
            detail_data = dict(web_data.get("detail") or {})
            version = str(detail_data.get("swVersion") or "").strip()
            branch = str(detail_data.get("swBranch") or "").strip()
            if age <= 20 and version and branch:
                observed = f"{version}-branch-{branch}"
                observed_ok, _observed_detail = command_firmware_approval(pack, observed)
                if observed_ok:
                    metadata = dict(controllers[0].get("metadata") or {})
                    metadata.update({
                        "firmwareObservedVia": "ibcom_web",
                        "firmwareObservedAt": int(__import__("time").time()),
                    })
                    domain_store.update_controller(
                        str(controllers[0].get("id") or ""),
                        {"firmware": observed, "metadata": metadata},
                        actor="system:ibcom-firmware-inventory",
                    )
                    firmware = observed
    approved, detail = command_firmware_approval(pack, firmware)
    if not approved:
        raise ValueError(f"Controle bloqueado: {detail}")
    return firmware


# RCG-06 A04: a bridge gasta o próprio prazo de feedback (15/30 s) DEPOIS das leituras
# e escritas prévias. A API espera o contrato + esta margem antes de desistir.
COMMAND_PIPELINE_MARGIN_SECONDS = 15.0
# Revisão Q01 do #284: a resposta HTTP tem de chegar ANTES do limite da camada web
# (frontend/src/lib/api.ts: 45 s no POST de comando; proxy /api: 240 s). A espera pelo
# socket é limitada a este orçamento; se a bridge ainda estiver executando, a API
# responde "em andamento" e a bridge conclui o comando (sem cancelar) e registra o evento.
# Pior caso total: conexão (3 s) + pausa BaseBox (0,75 s) + orçamento.
COMMAND_CONNECT_SECONDS = 3.0
# RCG-07 FAB-0089 (B3/N08): prazo do pedido. A bridge recusa como "expired" (nada escrito) um
# pedido que ela só conseguiu processar depois disso.
COMMAND_REQUEST_TTL_SECONDS = 15.0
# Estados explícitos (commandState). "state" continua o campo legado da UI:
# confirmed | rejected | in_progress ("não repita": enviado, indeterminado ou expirado).
COMMAND_STAGES = ("requested", "authorized", "sent", "protocol_accepted", "feedback_confirmed")
COMMAND_TERMINAL_STATES = frozenset({"confirmed", "rejected", "indeterminate", "expired"})
COMMAND_UNRESOLVED_STATES = frozenset({"sent", "indeterminate", "expired"})
# Teto rígido (revisão Q01 R2): 45 s do POST no frontend - 3 s de transporte - 3 s de conexão
# - 0,75 s de pausa BaseBox = 38,25 s; fixado em 35 s. O ambiente só pode REDUZIR a espera.
COMMAND_RESPONSE_BUDGET_MAX_SECONDS = 35.0
COMMAND_RESPONSE_BUDGET_MIN_SECONDS = 5.0


def _command_response_budget(raw: str | None) -> float:
    try:
        value = float(raw) if raw not in (None, "") else COMMAND_RESPONSE_BUDGET_MAX_SECONDS
    except ValueError:
        value = COMMAND_RESPONSE_BUDGET_MAX_SECONDS
    if value != value or value <= 0:  # NaN, zero, negativo e -inf são inválidos -> teto
        value = COMMAND_RESPONSE_BUDGET_MAX_SECONDS
    return min(COMMAND_RESPONSE_BUDGET_MAX_SECONDS, max(COMMAND_RESPONSE_BUDGET_MIN_SECONDS, value))


COMMAND_RESPONSE_BUDGET_SECONDS = _command_response_budget(
    os.environ.get("RC_COMMAND_RESPONSE_BUDGET_SECONDS")
)


class CommandNotSentError(ConnectionError, TimeoutError):
    """Falha ANTES de qualquer byte do pedido sair para a bridge: nada pode ter sido escrito."""


class CommandPendingError(TimeoutError):
    """Comando entregue à bridge, mas a resposta não chegou no prazo (estado incerto)."""


async def _send_socket_command(socket_path: Path, payload: dict, timeout: float = 20.0) -> dict:
    if not socket_path.exists():
        raise CommandNotSentError(f"Socket de controle indisponível: {socket_path}; comando não enviado")

    reader = writer = None
    try:
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_unix_connection(str(socket_path)),
                timeout=COMMAND_CONNECT_SECONDS,
            )
        except TimeoutError as exc:
            raise CommandNotSentError(
                "Bridge de controle não aceitou a conexão em 3 s; comando não enviado"
            ) from exc
        except OSError as exc:
            raise CommandNotSentError(f"Bridge de controle recusou a conexão ({exc}); comando não enviado") from exc
        # RCG-07 FAB-0089 (B3/N08): a partir daqui o pedido pode ter chegado à bridge. Qualquer
        # falha (conexão fechada, resposta ilegível) é "enviado, resultado desconhecido", nunca
        # "falhou": o operador não pode ser induzido a repetir.
        try:
            writer.write((json.dumps(payload) + "\n").encode("utf-8"))
            await writer.drain()
            raw = await asyncio.wait_for(reader.readline(), timeout=max(3.0, timeout))
        except TimeoutError as exc:
            raise CommandPendingError(
                f"Comando enviado à bridge; confirmação não recebida em {max(3.0, timeout):g} s"
            ) from exc
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Inclui ConnectionError/OSError e o ValueError de StreamReader.readline() para linha
            # acima do limite (revisão Q01 05): depois do write nada é "falhou".
            raise CommandPendingError(
                f"Falha ao ler a resposta da bridge após o envio do comando: {type(exc).__name__}: {exc}"
            ) from exc
        if not raw:
            raise CommandPendingError("Bridge encerrou a conexão sem resposta após o envio do comando")
        try:
            result = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise CommandPendingError("Resposta ilegível da bridge após o envio do comando") from exc
        if not isinstance(result, dict):
            raise CommandPendingError("Resposta inválida da bridge após o envio do comando")
        return result
    finally:
        if writer is not None:
            writer.close()
            try:
                await writer.wait_closed()
            except Exception:
                pass


async def _send_or_pending(payload: dict, wait_seconds: float) -> dict:
    """Envia o comando; se a bridge não responder no prazo, devolve "em andamento".

    RCG-06 A04: antes a API respondia 409 com mensagem vazia (str(TimeoutError()))
    e auditava "failed" com o motor parando, e o operador repetia o comando. O
    comando já foi entregue: o estado real precisa ser conferido antes de repetir.
    """
    try:
        return await _send_socket_command(Path(CONTROL_SOCKET), payload, timeout=wait_seconds)
    except CommandNotSentError:
        raise
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # CommandPendingError e qualquer falha depois do envio
        return {
            "ok": False,
            "accepted": True,
            "feedback_confirmed": False,
            "action": payload.get("action"),
            "state": "in_progress",
            "commandState": "sent",
            "reason": (
                f"{str(payload.get('action') or '').upper()} em andamento: {exc}. "
                "Confira o estado do gerador antes de repetir o comando."
            ),
        }


def command_contract(generator: dict, action: str) -> tuple[dict, dict]:
    action = str(action or "").strip().lower()
    if action not in COMMAND_ACTIONS:
        raise ValueError(f"Comando industrial desconhecido: {action or '-'}")
    if not generator.get("enabled"):
        raise ValueError("Controle bloqueado: gerador desabilitado")

    pack = pack_for_model(generator.get("controller_model") or "")
    if not pack or not pack_is_production_ready(pack):
        raise ValueError("Controle bloqueado: Controller Pack não está pronto para produção")
    decision = require_pack_command_homologation(pack, action, generator.get("id"))
    basebox_documented = bool(
        action in ignt_basebox.ACTIONS
        and ignt_basebox.is_target(generator)
        and ignt_basebox.documented_command_ready(pack, action)
    )
    il4_documented = bool(
        action in il4_amf25.ACTIONS
        and il4_amf25.is_target(generator)
        and il4_amf25.documented_command_ready(pack, action)
    )
    icnt_documented = bool(
        action in icnt.ACTIONS
        and icnt.is_target(generator)
        and icnt.documented_command_ready(pack, action)
    )
    if (
        str(generator.get("controller_model") or "").strip().casefold() == icnt.MODEL.casefold()
        and action in icnt.ACTIONS
        and not icnt_documented
    ):
        raise ValueError("Controle bloqueado: InteliCompact NT fora da allowlist/documentação de comando")
    if pack.get("status") != "field_validated" and not basebox_documented and not il4_documented and not icnt_documented:
        raise ValueError("Controle bloqueado: comandos exigem Controller Pack validado fisicamente em campo")

    capabilities = dict(pack.get("capabilities") or {})
    commands = dict(pack.get("commands") or {})

    if basebox_documented:
        contract = ignt_basebox.command_contract(pack, action)
    elif il4_documented:
        contract = il4_amf25.command_contract(pack, action)
    elif icnt_documented:
        contract = icnt.command_contract(pack, action)
    elif action in ig4_prod.ACTIONS and ig4_prod.is_target(generator):
        contract = ig4_prod.command_contract(pack, action)
    else:
        if not bool(capabilities.get(action)):
            raise ValueError(
                f"Controle bloqueado: comando {action.upper()} não está homologado neste Controller Pack"
            )
        contract = commands.get(action)
        if not isinstance(contract, dict):
            raise ValueError(
                f"Controle bloqueado: capability {action.upper()} sem contrato de comando no Controller Pack"
            )

    expected_transport = str(contract.get("transport") or "")
    actual_transport = str(generator.get("transport") or "")
    if expected_transport and actual_transport != expected_transport:
        raise ValueError(
            f"Controle bloqueado: {action.upper()} exige transporte {expected_transport}, "
            f"cadastro usa {actual_transport or 'N/D'}"
        )

    if not il4_documented:
        _validated_controller_firmware(generator, pack)
    _validated_binding(generator)
    contract = {
        **contract,
        "homologationMode": decision["mode"],
        "fieldValidationExpiresAt": decision["expiresAt"],
    }
    return pack, contract


async def send_homologated_command(generator: dict, action: str) -> dict:
    action = str(action or "").strip().lower()
    _pack, contract = command_contract(generator, action)
    executor = str(contract.get("executor") or "")
    rapid_device = int(generator.get("rapid_device_num") or 0)

    if executor not in {"ig200_privileged", "comap_privileged", "ignt_basebox_privileged", "il4_amf25_privileged", "icnt_privileged"}:
        raise ValueError(
            f"Controle bloqueado: executor {executor or 'N/D'} ainda não possui implementação "
            "de produção homologada"
        )
    if action not in {"start", "stop"}:
        raise ValueError(
            f"Controle bloqueado: executor atual não implementa {action.upper()} em produção"
        )
    if executor == "comap_privileged" and not ig4_prod.is_target(generator):
        raise ValueError("Controle bloqueado: IG4 fora da allowlist de produção")
    if executor == "ignt_basebox_privileged" and not ignt_basebox.is_target(generator):
        raise ValueError("Controle bloqueado: BaseBox fora da allowlist de produção")
    if executor == "il4_amf25_privileged" and not il4_amf25.is_target(generator):
        raise ValueError("Controle bloqueado: InteliLite 4 AMF25 fora da allowlist de produção")
    if executor == "icnt_privileged" and not icnt.is_target(generator):
        raise ValueError("Controle bloqueado: InteliCompact NT fora da allowlist de produção")

    if executor == "ignt_basebox_privileged":
        web_data, web_error = ibcom_web.telemetry(generator)
        if not web_data or web_error:
            raise ValueError(
                "Controle bloqueado: telemetria IB-COM fresca não disponível"
                + (f" ({web_error})" if web_error else "")
            )
        age = max(0, int(__import__("time").time()) - int(web_data.get("at") or 0))
        if age > 20:
            raise ValueError(f"Controle bloqueado: telemetria IB-COM com {age}s")
        values = dict(web_data.get("values") or {})
        mode = int(values.get("controller_mode_raw", -1))
        rpm = float(values.get("rpm", -1))
        engine = int(values.get("engine_state_raw", -1))
        breaker = int(values.get("breaker_state_raw", -1))
        if mode != 1:
            raise ValueError(f"Controle bloqueado: BaseBox não está em MAN (modo={mode})")
        if action == "start":
            if rpm != 0 or engine != 1 or breaker != 1:
                raise ValueError(
                    "START bloqueado: exige RPM=0, Engine state=Ready e Breaker state=BrksOff"
                )
        elif rpm <= 100:
            raise ValueError(f"STOP bloqueado: motor já está parado/abaixo de 100 rpm ({rpm:g})")

    timeout = float(contract.get("timeoutSeconds") or 20)
    wait_seconds = min(timeout + COMMAND_PIPELINE_MARGIN_SECONDS, COMMAND_RESPONSE_BUDGET_SECONDS)
    _audit_field_validation_use(generator, action, contract)
    payload = {
        "device": rapid_device,
        "action": action,
        "executor": executor,
        "confirm": "REMOTE_CONTROL_CONFIRMED",
        "deadline": time.time() + COMMAND_REQUEST_TTL_SECONDS,
    }
    if executor in {"comap_privileged", "ignt_basebox_privileged", "il4_amf25_privileged", "icnt_privileged"}:
        payload["generator_id"] = str(generator.get("id") or "")

    if executor == "ignt_basebox_privileged":
        # FAB-0106 A1: suspend_for_control faz logout do IB-COM e espera o lock da sessão, que
        # fica preso enquanto uma leitura de fundo percorre as páginas (até ~8 s cada). Síncrono
        # aqui, congelava o event loop da API inteira. Roda numa thread; o prazo do pedido só é
        # calculado depois, para a bridge não receber um pedido já vencido pela espera.
        await asyncio.to_thread(
            ibcom_web.suspend_for_control,
            str(generator.get("id") or ""),
            seconds=max(50, int(wait_seconds) + 5),
        )
        try:
            await asyncio.sleep(0.75)
            payload["deadline"] = time.time() + COMMAND_REQUEST_TTL_SECONDS
            result = await _send_or_pending(payload, wait_seconds)
        finally:
            try:
                ibcom_web.resume_after_control(str(generator.get("id") or ""), delay_seconds=2)
            except Exception:
                pass  # retomar o IB-COM nunca muda o estado do comando já despachado
    else:
        result = await _send_or_pending(payload, wait_seconds)
    command_state = classify_command_result(result)
    stages = ["requested", "authorized"]
    for stage in result.get("stages") or ["sent"]:
        if stage in COMMAND_STAGES and stage not in stages:
            stages.append(stage)
    if command_state == "confirmed":
        for stage in ("protocol_accepted", "feedback_confirmed"):
            if stage not in stages:
                stages.append(stage)
    return {
        **result,
        "ok": command_state == "confirmed",
        "commandState": command_state,
        "stages": stages,
        "contract": {
            "schema": 4,
            "executor": executor,
            "action": action,
            "timeoutSeconds": int(timeout),
            "feedback": contract.get("feedback") or {},
        },
        # Campo legado da UI: in_progress = "não repita; confira o estado do gerador".
        "state": (
            "confirmed" if command_state == "confirmed"
            else "rejected" if command_state == "rejected"
            else "in_progress"
        ),
    }


def classify_command_result(result: dict) -> str:
    """Estado explícito do comando a partir da resposta da bridge (RCG-07 FAB-0089 B3/N08).

    - "confirmed" SÓ com accepted is True e feedback_confirmed is True (revisão Q01 05);
    - "rejected" SÓ com recusa explícita da bridge (state/commandState == "rejected") (revisão
      Q01 09): resposta vazia, ilegível ou sem estado e sem aceite depois do envio é
      "indeterminate" — a bridge antiga usa o mesmo formato para "recusado" e "falhou após a
      escrita", então não comprova recusa;
    - aceito sem feedback = "expired"; estado desconhecido = "indeterminate".
    """
    if not isinstance(result, dict) or not result:
        return "indeterminate"
    explicit = str(result.get("commandState") or result.get("state") or "")
    accepted = result.get("accepted") is True
    feedback = result.get("feedback_confirmed") is True
    if explicit == "rejected":
        return "rejected"
    if explicit == "in_progress":
        return "sent"
    if explicit in ("sent", "indeterminate", "expired"):
        return explicit
    if explicit in ("confirmed", ""):
        if accepted and feedback:
            return "confirmed"
        return "expired" if accepted else "indeterminate"
    return "indeterminate"  # estado desconhecido nunca é lido como recusa
