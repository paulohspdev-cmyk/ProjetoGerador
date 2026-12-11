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
import json
import os
import socket
import struct
import time
from pathlib import Path

from . import db, ignt_basebox, il4_amf25, icnt
from .binding_store import load_runtime_bindings

PROJECT_ROOT = Path(__file__).resolve().parents[2]
REMOTE_BIND = os.environ.get("RC_RAPID_REMOTE_BIND", os.environ.get("RC_GATEWAY_BIND", "0.0.0.0"))
LOCAL_BIND = os.environ.get("RC_RAPID_LOCAL_BIND", "127.0.0.1")
LOCAL_OFFSET = int(os.environ.get("RC_RAPID_LOCAL_OFFSET", "10000"))
TIMEOUT = float(os.environ.get("RC_RAPID_BRIDGE_TIMEOUT", "4"))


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
RECONCILE_SECONDS = float(os.environ.get("RC_RAPID_RECONCILE_SECONDS", "5"))
# Limite para fechar um listener/sessão; acima disso as conexões são abortadas (RCG-06 B01).
STOP_TIMEOUT = max(0.1, float(os.environ.get("RC_RAPID_BRIDGE_STOP_TIMEOUT", "5")))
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


def log(message):
    print(f"[rapid-bridge] {message}", flush=True)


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
        header = await asyncio.wait_for(reader.readexactly(7), timeout=remaining)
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
        while True:
            self._require_session(reader, writer, generation)
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError()
            header = await asyncio.wait_for(reader.readexactly(7), remaining)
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
            pdu = await asyncio.wait_for(reader.readexactly(length - 1), remaining)
            self.bytes_rx += len(pdu)
            self.last_rx_at = int(time.time())
            if tid != expected_tid or unit != expected_unit:
                log(f"porta {self.remote_port}: descartado frame atrasado tid={tid} unit={unit}; esperado tid={expected_tid} unit={expected_unit}")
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


async def handle_control(reader, writer):
    response = {"ok": False, "error": "requisição inválida"}
    generator = None
    action = ""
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
            generator, port, unit = resolve_ig200(int(req.get("device") or 0))
        elif executor == "comap_privileged":
            if not ENABLE_IG4_PROD_CONTROL:
                raise PermissionError("controle IG4 de produção desabilitado")
            generator, port, unit = resolve_ig4_prod(
                req.get("generator_id"),
                int(req.get("device") or 0),
            )
        elif executor == "ignt_basebox_privileged":
            if not ENABLE_IGNT_BASEBOX_CONTROL:
                raise PermissionError("controle InteliGen NT BaseBox desabilitado")
            generator = resolve_ignt_basebox_control(
                req.get("generator_id"),
                int(req.get("device") or 0),
            )
            port = int(generator.get("listen_port") or 502)
            unit = int(generator.get("modbus_unit") or 1)
        elif executor == "il4_amf25_privileged":
            if not ENABLE_IL4_AMF25_CONTROL:
                raise PermissionError("controle InteliLite 4 AMF25 desabilitado")
            generator = resolve_il4_amf25_control(
                req.get("generator_id"),
                int(req.get("device") or 0),
            )
            port = int(generator.get("listen_port") or 502)
            unit = int(generator.get("modbus_unit") or 1)
        elif executor == "icnt_privileged":
            if not ENABLE_ICNT_CONTROL:
                raise PermissionError("controle InteliCompact NT desabilitado")
            generator = resolve_icnt_control(
                req.get("generator_id"),
                int(req.get("device") or 0),
            )
            port = int(generator.get("listen_port") or 0)
            unit = int(generator.get("modbus_unit") or 0)
        else:
            raise PermissionError(f"executor não permitido no socket: {executor or 'N/D'}")

        port_bridge = None
        if executor not in {"ignt_basebox_privileged", "il4_amf25_privileged"}:
            port_bridge = bridges.get(port)
            if port_bridge is None:
                raise ConnectionError(f"ponte da porta {port} não está ativa")
            if port_bridge.remote_writer is None:
                raise ConnectionError(f"modem da porta {port} está desconectado")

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

        response = {
            **result,
            "device": int(req.get("device")),
            "generator": generator.get("tag"),
            "port": port,
            "unit": unit,
            "executor": executor,
        }
        level = "INFO" if result.get("feedback_confirmed") else "ERROR"
        db.add_event(
            generator["id"],
            level,
            f"Controle remoto {controller_label} {action.upper()}: "
            f"{result.get('reason', '')}; retorno={result.get('return_value', '-')}",
        )
        log(
            f"controle {controller_label} {action}: gerador={generator.get('tag')} "
            f"unit={unit} aceito={result.get('accepted')} retorno={result.get('return_value')}"
        )
    except Exception as exc:
        response = {"ok": False, "accepted": False, "error": str(exc), "action": action}
        if generator:
            try:
                db.add_event(generator["id"], "ERROR", f"Controle remoto IG200 falhou: {exc}")
            except Exception:
                pass
        log(f"controle privilegiado recusado/falhou: {exc}")
    finally:
        try:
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
    control_server = await asyncio.start_unix_server(handle_control, path=str(socket_path))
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
        control_server.close()
        await control_server.wait_closed()
        control_server = None
    try:
        Path(CONTROL_SOCKET).unlink(missing_ok=True)
    except Exception:
        pass


if __name__ == "__main__":
    raise SystemExit("runtime legado desativado; execute: python -m app.bridge_runtime")
