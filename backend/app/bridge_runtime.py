"""Runtime da bridge RC.

A bridge atende equipamentos que iniciam a conexão TCP com a VM.

Dois enquadramentos de fio são suportados no lado remoto:
- Modbus TCP/MBAP (padrão histórico de ``reverse_tcp``);
- Modbus RTU transparente sobre TCP quando o Controller Pack declara
  ``reverseTcpFraming=modbus_rtu``. Nesse modo o modem/DTU transporta o
  barramento RS485 e a bridge converte MBAP local <-> RTU+CRC remoto.

O caminho local usado pelo Rapid SCADA permanece Modbus TCP e somente leitura
FC03/FC04. Escritas RTU só existem no socket LAB dedicado, fail-closed, para o
START do IG4 200 explicitamente habilitado e allowlisted na VM.
"""

import asyncio
import contextvars
import ipaddress
import json
import os
import socket
import struct
import time
from collections import defaultdict, deque
from pathlib import Path

from . import bridge, db, domain_store, ig4_lab, ig4_prod, traffic_store
from .controller_library import command_firmware_approval, pack_for_model
from .production_guard import production_mode, validate_production_runtime

STATUS_FILE = Path(os.environ.get("RC_BRIDGE_STATUS_FILE", "/run/rc-geradores/bridge-status.json"))
CONNECT_RATE_LIMIT = max(1, int(os.environ.get("RC_RAPID_CONNECT_RATE_LIMIT", "30")))
REPLACE_ACTIVE_AFTER = max(5, int(os.environ.get("RC_RAPID_REPLACE_ACTIVE_AFTER", "30")))
# FAB-0114 (Q01 rev 85): REPLACE_ACTIVE_AFTER não decide mais a admissão; com a sessão antiga aberta
# toda conexão de outro IP passa pela sonda (_takeover_needs_probe). Mantido só como informação.
# FAB-0114: o modem trocou de IP público; a sessão antiga estava meio-morta (RX recente, de
# antes da troca) e a proteção acima recusou a reconexão legítima até o modem desistir.
# Agora (decisão M01, Q01 rev 81/82), com sessão protegida, a conexão NOVA de outro IP fica EM
# ESPERA (nenhum frame a ela, nenhuma recusa) enquanto a bridge faz uma SONDA ATIVA DE LEITURA na
# antiga: reenvia ela mesma uma leitura (FC03/FC04, mesmo Unit e registradores) que o Rapid fez
# nesta porta (de preferência a última respondida), ignorando o backoff da Unit; nunca escrita.
# - resposta, qualquer byte de volta, ou correlação/barreira RTU = viva -> a nova é fechada;
# - sem resposta em 2x o prazo da requisição, em até TAKEOVER_PROBE_ATTEMPTS tentativas, ou erro
#   REAL de socket (SocketSessionLost, RST/EPIPE/EOF, OSError de transporte) = morta -> antiga
#   fechada, nova promovida.
# - sem leitura conhecida (bridge recém-iniciada) a espera continua até o Rapid fazer a primeira
#   leitura na porta; Unit RTU bloqueada: espera a liberação. Só ao fim de
#   RC_BRIDGE_TAKEOVER_WINDOW (padrão 120 s) sem prova nenhuma a nova é fechada.
# Sem tráfego não é prova. Uma conexão em espera por porta: outra do MESMO IP substitui a
# espera; de outro IP é recusada.
# Q01 rev 83: barreira/correlação RTU que LIMPA a antiga = morta; leituras do próprio Rapid que
# expiram sem nenhum byte contam como prova; a candidata é revalidada antes da promoção.
# Limite aceito (decisão M01): sem autenticação física do peer; mitigação = allowlist + sonda.
TAKEOVER_PROBE_ATTEMPTS = 2
TAKEOVER_WINDOW_SECONDS = float(bridge._env_int("RC_BRIDGE_TAKEOVER_WINDOW", 120, 10, 600))
TAKEOVER_RETRY_SECONDS = 0.25
REQUIRE_ALLOWLIST_EXPLICIT = os.environ.get("RC_RAPID_REQUIRE_ALLOWLIST", "0").strip() == "1"
# FAB-0109 M1: em produção a allowlist de peer é obrigatória no runtime, mesmo sem
# RC_RAPID_REQUIRE_ALLOWLIST=1 (antes só o preflight exigia). Sem CIDR, cada porta fica
# bloqueada e logada (falha fechada por porta); o processo não cai no import.
REQUIRE_ALLOWLIST = REQUIRE_ALLOWLIST_EXPLICIT or production_mode()
# RCG-07 Setor 4 (3) / I2: modems simultâneos em espera numa porta de admissão.
ADMISSION_MAX_PEERS = bridge._env_int("RC_BRIDGE_ADMISSION_MAX_PEERS", 16, 1, 256)
# RCG-07 Setor 4 (9) / RK05 (H12): o teto fixo de 256 portas de admissão (e faixa de 256) impedia
# o caso 1:1 com 500-1000 geradores. Agora configurável, padrão 1024 (faixa 1-4096). Com mil
# portas o recurso crítico passa a ser descritor de arquivo: há um teto GLOBAL de modems em espera
# somando todas as portas, limitado a 75 % do limite efetivo de FDs do processo (H12: pico <= 75 %
# dos FDs, 0 EMFILE), descontados listeners e uma reserva para a operação industrial.
ADMISSION_MAX_PORTS = bridge._env_int("RC_BRIDGE_ADMISSION_MAX_PORTS", 1024, 1, 4096)
ADMISSION_MAX_TOTAL_PEERS = bridge._env_int("RC_BRIDGE_ADMISSION_MAX_TOTAL_PEERS", 2048, 1, 65536)
FD_RESERVED_FOR_OPERATION = 256  # banco, status, sockets de controle, sessões industriais
admission_waiting_total = 0
_admission_blocked_logged: set[int] = set()


def fd_soft_limit() -> int | None:
    try:
        import resource  # POSIX

        soft, _hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        return None if soft == resource.RLIM_INFINITY else int(soft)
    except Exception:
        return None


FD_SOFT_LIMIT = fd_soft_limit()


def compact_ports(ports) -> str:
    """'15001-15999,16005' em vez de mil números no log."""
    items = sorted(ports)
    parts, start, prev = [], None, None
    for port in items:
        if start is None:
            start = prev = port
        elif port == prev + 1:
            prev = port
        else:
            parts.append(f"{start}-{prev}" if prev != start else str(start))
            start = prev = port
    if start is not None:
        parts.append(f"{start}-{prev}" if prev != start else str(start))
    return ",".join(parts) or "-"


def admission_fd_warning(fd_limit: int | None, ports: int) -> str | None:
    if not fd_limit:
        return None
    budget = int(fd_limit * 0.75) - FD_RESERVED_FOR_OPERATION
    if ports + ADMISSION_MAX_PEERS > budget:
        return (f"ALERTA: {ports} portas de admissão para limite de FDs {fd_limit} "
                f"(orçamento 75% = {budget}); aumente LimitNOFILE ou reduza as portas")
    return None


def admission_total_peer_cap(fd_limit: int | None = None, listeners: int | None = None) -> int:
    """Teto global de modems em espera: configurado, limitado ao orçamento de FDs (75 %)."""
    fd_limit = FD_SOFT_LIMIT if fd_limit is None else fd_limit
    cap = ADMISSION_MAX_TOTAL_PEERS
    if fd_limit:
        if listeners is None:
            listeners = len(admission_ports) + 2 * len(bridge.bridges)
        budget = int(fd_limit * 0.75) - listeners - FD_RESERVED_FOR_OPERATION
        cap = min(cap, budget)
    # Q01 rev.42: orçamento esgotado = teto 0 (nenhuma admissão nova), nunca "pelo menos 1".
    return max(0, cap)


admission_overload = {"active": False, "events": 0, "cap": None, "waiting": 0, "since": None}


def reevaluate_admission_cap(reason: str = "") -> int:
    """Q01 rev.42: reavalia o teto a cada listener aberto/fechado. Se os modems JÁ admitidos
    passam do teto novo, registra sobrecarga (alerta + contador) e só para de admitir novos:
    sessão admitida e saudável nunca é derrubada por isso."""
    cap = admission_total_peer_cap()
    over = admission_waiting_total > cap or cap == 0
    if over and not admission_overload["active"]:
        admission_overload.update(active=True, since=int(time.time()))
        admission_overload["events"] += 1
        bridge.log(
            f"ALERTA sobrecarga de admissão{f' ({reason})' if reason else ''}: teto global {cap} "
            f"(limite de FDs {FD_SOFT_LIMIT or 'N/D'}), {admission_waiting_total} modem(s) já em "
            "espera; sessões existentes mantidas, novas admissões recusadas"
        )
    elif not over and admission_overload["active"]:
        admission_overload.update(active=False, since=None)
        bridge.log(f"admissão normalizada: teto global {cap}, {admission_waiting_total} em espera")
    admission_overload.update(cap=cap, waiting=admission_waiting_total)
    return cap
ADMISSION_READ_CYCLE = 10.0  # ciclo de "ainda em espera" (touch) do modem em admissão
UNIT_BACKOFF_BASE = bridge._env_float("RC_RAPID_UNIT_BACKOFF_BASE", 5.0, 0.5, 3600.0)  # FAB-0109 M16
UNIT_BACKOFF_MAX = max(
    UNIT_BACKOFF_BASE,
    bridge._env_float("RC_RAPID_UNIT_BACKOFF_MAX", 30.0, 0.5, 3600.0),
)

FRAMING_MODBUS_TCP = "modbus_tcp"
FRAMING_MODBUS_RTU = "modbus_rtu"
SUPPORTED_REMOTE_FRAMINGS = {FRAMING_MODBUS_TCP, FRAMING_MODBUS_RTU}

IG4_START_ARGUMENT = 0x01FE0000
IG4_COMMAND_CODE = 0x0001
IG4_EXPECTED_START_RETURN = 0x000001FF
IG4_COMMAND_ARGUMENT_ADDRESS = 4207
IG4_COMMAND_CODE_ADDRESS = 4209
IG4_RPM_ADDRESS = 1000
IG4_BATTERY_ADDRESS = 1051
IG4_MODE_ADDRESS = 1320
IG4_ENGINE_ADDRESS = 1322
IG4_BREAKER_ADDRESS = 1323
IG4_TIMER_ADDRESS = 1324
IG4_LOG_BOUT_1_ADDRESS = 1387
IG4_MODE_MAN = 1
IG4_ENGINE_READY = 1
IG4_BREAKERS_OFF = 1
IG4_ALARM_MASK = 0x0400
IG4_RUNNING_STATES = {7, 8}

ig4_lab_control_server = None


def _parse_allowed_networks(raw: str, setting: str) -> list:
    networks = []
    for item in str(raw or "").split(","):
        text = item.strip()
        if not text:
            continue
        try:
            network = ipaddress.ip_network(text, strict=False)
        except ValueError as exc:
            raise RuntimeError(f"CIDR reverse TCP inválido em {setting}: {text}") from exc
        if network.prefixlen == 0:
            raise RuntimeError(f"CIDR reverse TCP amplo demais em {setting}: {network}")
        networks.append(network)
    return networks


def _allowed_networks():
    return _parse_allowed_networks(
        os.environ.get("RC_RAPID_REMOTE_ALLOWED_CIDRS", ""),
        "RC_RAPID_REMOTE_ALLOWED_CIDRS",
    )


def _port_allowed_networks() -> dict[int, list]:
    prefix = "RC_RAPID_REMOTE_ALLOWED_CIDRS_"
    configured: dict[int, list] = {}
    for key, raw in os.environ.items():
        if not key.startswith(prefix) or not str(raw).strip():
            continue
        suffix = key[len(prefix):]
        if not suffix.isdigit():
            raise RuntimeError(f"Porta inválida na configuração reverse TCP: {key}")
        port = int(suffix)
        if not 1 <= port <= 65535:
            raise RuntimeError(f"Porta fora da faixa na configuração reverse TCP: {key}")
        configured[port] = _parse_allowed_networks(raw, key)
    return configured


def _parse_admission_ports(raw: str) -> set[int]:
    ports: set[int] = set()
    for chunk in str(raw or "").split(","):
        token = chunk.strip()
        if not token:
            continue
        if "-" in token:
            start_text, end_text = token.split("-", 1)
            if not start_text.isdigit() or not end_text.isdigit():
                raise RuntimeError(f"Faixa de portas de admissão inválida: {token}")
            start, end = int(start_text), int(end_text)
            if start > end:
                raise RuntimeError(f"Faixa de portas de admissão invertida: {token}")
            if end - start + 1 > ADMISSION_MAX_PORTS:
                raise RuntimeError(
                    f"Faixa de portas de admissão ampla demais: {token} "
                    f"(máximo {ADMISSION_MAX_PORTS}; RC_BRIDGE_ADMISSION_MAX_PORTS)"
                )
            candidates = range(start, end + 1)
        else:
            if not token.isdigit():
                raise RuntimeError(f"Porta de admissão inválida: {token}")
            candidates = (int(token),)
        for port in candidates:
            if not 1 <= port <= 65535:
                raise RuntimeError(f"Porta de admissão fora da faixa: {port}")
            ports.add(port)
    if len(ports) > ADMISSION_MAX_PORTS:
        raise RuntimeError(
            f"No máximo {ADMISSION_MAX_PORTS} portas de admissão podem ser configuradas "
            f"({len(ports)} pedidas; RC_BRIDGE_ADMISSION_MAX_PORTS)"
        )
    return ports


REMOTE_ALLOWED_NETWORKS = _allowed_networks()
PORT_ALLOWED_NETWORKS = _port_allowed_networks()
ADMISSION_PORTS = _parse_admission_ports(os.environ.get("RC_MODEM_ADMISSION_PORTS", ""))
if REQUIRE_ALLOWLIST_EXPLICIT and not REMOTE_ALLOWED_NETWORKS and not PORT_ALLOWED_NETWORKS:
    raise RuntimeError(
        "RC_RAPID_REQUIRE_ALLOWLIST=1 exige RC_RAPID_REMOTE_ALLOWED_CIDRS "
        "ou RC_RAPID_REMOTE_ALLOWED_CIDRS_<PORTA>"
    )


def _networks_for_port(remote_port: int) -> tuple[list, str]:
    port = int(remote_port)
    if port in PORT_ALLOWED_NETWORKS:
        return PORT_ALLOWED_NETWORKS[port], f"port:{port}"
    if REMOTE_ALLOWED_NETWORKS:
        return REMOTE_ALLOWED_NETWORKS, "global"
    return [], "none"


def _remote_framing_for_generator(generator: dict) -> str:
    """Resolve framing remoto por Controller Pack sem alterar o cadastro legado.

    ``reverse_tcp`` continua Modbus TCP por padrão. Um pack pode declarar
    explicitamente ``reverseTcpFraming=modbus_rtu`` para modem/DTU transparente
    conectado a RS485. Valores ausentes mantêm o comportamento histórico.
    """

    pack = pack_for_model(generator.get("controller_model") or "")
    framing = str((pack or {}).get("reverseTcpFraming") or FRAMING_MODBUS_TCP).strip().lower()
    if framing not in SUPPORTED_REMOTE_FRAMINGS:
        raise ValueError(
            f"Controller Pack {generator.get('controller_model') or generator.get('id')} "
            f"declara reverseTcpFraming inválido: {framing}"
        )
    return framing


def resolve_ig200_bound_device(device_num):
    """Resolve um IG200 Modbus TCP pelo Rapid Device sem hardcode do Device 200."""
    device_num = int(device_num or 0)
    if device_num <= 0:
        raise ValueError("Rapid Device inválido para controle IG200")

    binding = next(
        (
            item
            for item in bridge.load_bindings()
            if int(item.get("rapid_device_num") or 0) == device_num
            and str(item.get("controller_type", "")).upper() == "COMAP"
            and str(item.get("controller_model", "")).strip().lower() == "inteligen 200"
            and str(item.get("transport") or "") == "reverse_tcp"
        ),
        None,
    )
    if not binding:
        raise ValueError(
            f"binding InteliGen 200 reverse TCP não encontrado para Rapid Device {device_num}"
        )

    generator_id = str(binding.get("generator_id") or "").strip()
    if not generator_id:
        raise ValueError("controle IG200 bloqueado: binding sem proprietário canônico")
    if str(binding.get("status") or "") != "field_validated":
        raise PermissionError("controle IG200 bloqueado: binding não está field_validated")

    port = int(binding.get("listen_port") or 0)
    unit = int(binding.get("modbus_unit") or 0)
    generator = next(
        (
            item
            for item in db.list_generators()
            if str(item.get("id") or "") == generator_id
            and int(item.get("rapid_device_num") or 0) == device_num
            and int(item.get("listen_port") or 0) == port
            and int(item.get("modbus_unit") or 0) == unit
            and str(item.get("controller_type", "")).upper() == "COMAP"
            and str(item.get("controller_model", "")).strip().lower() == "inteligen 200"
            and str(item.get("transport") or "") == "reverse_tcp"
        ),
        None,
    )
    if not generator:
        raise ValueError("gerador InteliGen 200 correspondente não encontrado no cadastro")
    if not generator.get("enabled"):
        raise ValueError("gerador está desabilitado no cadastro")
    if _remote_framing_for_generator(generator) != FRAMING_MODBUS_TCP:
        raise PermissionError("controle IG200 bloqueado: framing remoto não é Modbus TCP homologado")
    return generator, port, unit


bridge.resolve_ig200 = resolve_ig200_bound_device


def resolve_ig4_prod_bound_device(generator_id, device_num):
    """Resolve exatamente um IG4 allowlisted para o socket privilegiado de produção."""
    if not ig4_prod.enabled():
        raise PermissionError("controle IG4 de produção desabilitado")

    generator_id = str(generator_id or "").strip()
    device_num = int(device_num or 0)
    if not generator_id or device_num <= 0:
        raise ValueError("identidade do alvo IG4 de produção inválida")

    generator = next(
        (
            item
            for item in db.list_generators()
            if str(item.get("id") or "") == generator_id
            and int(item.get("rapid_device_num") or 0) == device_num
        ),
        None,
    )
    if not generator or not ig4_prod.is_target(generator):
        raise PermissionError("gerador fora da allowlist IG4 de produção")

    binding = next(
        (
            item
            for item in bridge.load_bindings()
            if str(item.get("generator_id") or "") == generator_id
        ),
        None,
    )
    if not binding or str(binding.get("status") or "") != "field_validated":
        raise ValueError("binding Rapid IG4 ausente ou não field_validated")

    expected = (
        str(generator.get("controller_type") or "").upper(),
        str(generator.get("controller_model") or "").strip().lower(),
        str(generator.get("transport") or ""),
        int(generator.get("listen_port") or 0),
        int(generator.get("modbus_unit") or 0),
        device_num,
    )
    actual = (
        str(binding.get("controller_type") or "").upper(),
        str(binding.get("controller_model") or "").strip().lower(),
        str(binding.get("transport") or ""),
        int(binding.get("listen_port") or 0),
        int(binding.get("modbus_unit") or 0),
        int(binding.get("rapid_device_num") or 0),
    )
    if actual != expected:
        raise ValueError("cadastro e binding divergem para o IG4 de produção")

    pack = pack_for_model(generator.get("controller_model") or "") or {}
    if pack.get("lifecycle") != "production" or pack.get("status") != "field_validated":
        raise PermissionError("IG4 de produção exige pack production field_validated")

    assets = [
        item
        for item in domain_store.list_assets()
        if str(item.get("legacy_generator_id") or "") == generator_id
    ]
    if len(assets) != 1:
        raise ValueError("inventário IG4 não possui asset único")
    controllers = [
        item
        for item in domain_store.list_controllers(str(assets[0].get("id") or ""))
        if item.get("enabled", True)
        and str(item.get("model") or "").strip().casefold()
        == str(generator.get("controller_model") or "").strip().casefold()
    ]
    if len(controllers) != 1:
        raise ValueError("inventário IG4 não possui controladora única compatível")
    firmware = str(controllers[0].get("firmware") or "").strip()
    approved, detail = command_firmware_approval(pack, firmware)
    if not approved:
        raise PermissionError(f"firmware IG4 não aprovado: {detail}")

    if _remote_framing_for_generator(generator) != FRAMING_MODBUS_TCP:
        raise PermissionError(
            "controle IG4 de produção exige framing remoto Modbus TCP nesta implantação"
        )

    return generator, int(generator["listen_port"]), int(generator["modbus_unit"])


bridge.resolve_ig4_prod = resolve_ig4_prod_bound_device


def resolve_ig4_lab_bound_device(generator_id, device_num):
    """Resolve exatamente um IG4 allowlisted; não promove o pack de produção."""
    if not ig4_lab.enabled():
        raise PermissionError("controle IG4 LAB desabilitado")

    generator_id = str(generator_id or "").strip()
    device_num = int(device_num or 0)
    if not generator_id or device_num <= 0:
        raise ValueError("identidade do alvo IG4 LAB inválida")

    generator = next(
        (
            item
            for item in db.list_generators()
            if str(item.get("id") or "") == generator_id
            and int(item.get("rapid_device_num") or 0) == device_num
        ),
        None,
    )
    if not generator or not ig4_lab.is_target(generator):
        raise PermissionError("gerador não autorizado na allowlist IG4 LAB")

    binding = next(
        (
            item
            for item in bridge.load_bindings()
            if str(item.get("generator_id") or "") == generator_id
        ),
        None,
    )
    if not binding:
        raise ValueError("binding Rapid do IG4 LAB não encontrado")

    expected = (
        str(generator.get("controller_type") or "").upper(),
        str(generator.get("controller_model") or "").strip().lower(),
        str(generator.get("transport") or ""),
        int(generator.get("listen_port") or 0),
        int(generator.get("modbus_unit") or 0),
        device_num,
    )
    actual = (
        str(binding.get("controller_type") or "").upper(),
        str(binding.get("controller_model") or "").strip().lower(),
        str(binding.get("transport") or ""),
        int(binding.get("listen_port") or 0),
        int(binding.get("modbus_unit") or 0),
        int(binding.get("rapid_device_num") or 0),
    )
    if actual != expected:
        raise ValueError("cadastro e binding divergem para o IG4 LAB")

    pack = pack_for_model(generator.get("controller_model") or "") or {}
    if pack.get("lifecycle") != "production" or pack.get("status") != "field_validated":
        raise PermissionError("IG4 LAB exige pack production field_validated")
    if _remote_framing_for_generator(generator) != FRAMING_MODBUS_RTU:
        raise PermissionError("IG4 LAB exige reverseTcpFraming=modbus_rtu")

    return generator, int(generator["listen_port"]), int(generator["modbus_unit"])


def _modbus_crc16(data: bytes) -> int:
    crc = 0xFFFF
    for byte in data:
        crc ^= byte
        for _ in range(8):
            if crc & 0x0001:
                crc = (crc >> 1) ^ 0xA001
            else:
                crc >>= 1
    return crc & 0xFFFF


def _rtu_frame(unit: int, pdu: bytes) -> bytes:
    if not 1 <= int(unit) <= 247:
        raise ValueError(f"Unit ID RTU inválido: {unit}")
    body = bytes([int(unit)]) + bytes(pdu)
    crc = _modbus_crc16(body)
    return body + bytes([crc & 0xFF, (crc >> 8) & 0xFF])


class RtuCorrelationLost(ConnectionError):
    """RCG-06 A01: o enlace RTU não silenciou; a sessão é restabelecida."""


class RtuSessionBarrier(ConnectionError):
    """RCG-06 A01: Unit voltou a responder após timeout; sessão TCP fechada sem entregar dados."""


class RtuSessionChanged(bridge.MbapSessionChanged):
    """RCG-06 A01: o par reader/writer mudou durante a transação; nada entregue nem enviado."""


class RtuUnitBlocked(TimeoutError):
    """RCG-06 A01: Unit com resposta antiga possível e sem prova de sessão limpa; nada entregue."""


RTU_MAX_READ_REGISTERS = 125


class RtuCrcError(ValueError):
    """CRC RTU inválido (mesmo tratamento de antes; classe só para as métricas por Unit)."""


def _validate_rtu_crc(frame: bytes) -> None:
    if len(frame) < 4:
        raise ValueError("frame RTU curto")
    received = frame[-2] | (frame[-1] << 8)
    calculated = _modbus_crc16(frame[:-2])
    if received != calculated:
        raise RtuCrcError(
            f"CRC RTU inválido: recebido=0x{received:04X} calculado=0x{calculated:04X}"
        )


class ModemAdmissionPort:
    """Listener passivo para modem ainda não vinculado a gerador."""

    _closing = False

    def __init__(self, remote_port: int):
        self.remote_port = int(remote_port)
        self.allowed_networks, self.allowlist_source = _networks_for_port(self.remote_port)
        self.server = None
        self._closing = False  # RCG-06 (Q01 #273): ver BridgePort._closing
        self._writers: set = set()
        self._peers: dict[int, dict] = {}
        self._attempts = defaultdict(deque)
        self._attempts_pruned_at = 0.0
        self.rejected_connections = 0
        self.persistence_errors = 0
        self.global_cap_rejections = 0
        self.accepted_connections = 0

    @staticmethod
    def _peer_ip(peer):
        if not isinstance(peer, (tuple, list)) or not peer:
            return None
        try:
            return ipaddress.ip_address(str(peer[0]))
        except ValueError:
            return None

    def _allowed(self, address) -> bool:
        if address is None:
            return False
        if not self.allowed_networks:
            return not REQUIRE_ALLOWLIST
        return any(address in network for network in self.allowed_networks)

    def _rate_allowed(self, address, now: float) -> bool:
        # I2/M03: tentativas expiram; origens sem tentativa na janela saem do mapa.
        if now - self._attempts_pruned_at >= bridge.ATTEMPT_WINDOW_SECONDS:
            bridge.prune_attempts(self._attempts, now)
            self._attempts_pruned_at = now
        key = str(address)
        bucket = self._attempts[key]
        cutoff = now - bridge.ATTEMPT_WINDOW_SECONDS
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= CONNECT_RATE_LIMIT:
            return False
        bucket.append(now)
        return True

    def _note_persist_error(self, exc) -> None:
        self.persistence_errors += 1
        if self.persistence_errors == 1 or self.persistence_errors % 100 == 0:
            bridge.log(
                f"porta {self.remote_port}: falha ao registrar peer de admissão "
                f"({self.persistence_errors}x): {type(exc).__name__}: {exc}"
            )

    def _persist(self, action, address, **kwargs) -> None:
        """Persistência do peer é observação: vai para a fila (fora do loop), coalescida por
        (porta, origem, ação); falha é contada/logada e nunca derruba a conexão (Setor 4.4)."""
        key = ("admission", self.remote_port, str(address), getattr(action, "__name__", str(action)),
               kwargs.get("reason") if action is traffic_store.record_bridge_peer else None)
        queued = bridge.persistence.submit_observation(
            key, action, self.remote_port, str(address),
            on_error=self._note_persist_error, **kwargs,
        )
        if not queued:
            self._note_persist_error(RuntimeError("fila de observações cheia"))

    async def start(self):
        self._closing = False
        self.server = await asyncio.start_server(
            self.accept_remote,
            bridge.REMOTE_BIND,
            self.remote_port,
        )
        # Registro agregado por passada na reconciliação (1000 portas = 1 linha, não 1000).

    async def stop(self):
        # RCG-06 B01: fechar os modems em espera ANTES de esperar o listener.
        self._closing = True  # antes de qualquer await
        server, self.server = self.server, None
        writers = list(self._writers)
        self._writers.clear()
        self._peers.clear()
        if server is not None:
            await bridge.close_server(server, writers, f"porta {self.remote_port} (admissão)")
        else:
            await asyncio.gather(*(bridge.close_writer(w) for w in writers), return_exceptions=True)

    async def _reject(self, writer, peer, reason: str):
        # I2: fecha primeiro; o registro da rejeição não pode impedir o fechamento.
        self.rejected_connections += 1
        await bridge.close_writer(writer)
        address = self._peer_ip(peer)
        if address is not None:
            self._persist(traffic_store.record_bridge_peer, address, accepted=False, reason=reason)

    async def accept_remote(self, reader, writer):
        if self._closing:
            await bridge.close_writer(writer)
            return
        bridge.configure_keepalive(writer)  # RCG-07 Setor 4 (1)
        peer = writer.get_extra_info("peername")
        address = self._peer_ip(peer)
        now_mono = time.monotonic()
        if not self._allowed(address):
            await self._reject(writer, peer, "origem fora da allowlist")
            return
        if not self._rate_allowed(address, now_mono):
            await self._reject(writer, peer, "limite de conexões por minuto excedido")
            return
        if len(self._writers) >= ADMISSION_MAX_PEERS:
            await self._reject(writer, peer, f"limite de {ADMISSION_MAX_PEERS} modems em espera na porta")
            return
        global admission_waiting_total
        total_cap = admission_total_peer_cap()
        if admission_waiting_total >= total_cap:
            self.global_cap_rejections += 1
            await self._reject(writer, peer, f"teto global de {total_cap} modems em espera (orçamento de FDs)")
            return

        now_epoch = int(time.time())
        key = id(writer)
        counted = False
        # I2/M03: registro e limpeza no MESMO try/finally, desde a entrada (sem resíduo).
        self.accepted_connections += 1
        try:
            admission_waiting_total += 1
            counted = True
            self._writers.add(writer)
            self._peers[key] = {
                "remoteIp": str(address),
                "connectedAt": now_epoch,
                "lastSeenAt": now_epoch,
                "bytesRx": 0,
            }
            self._persist(
                traffic_store.record_bridge_peer, address,
                accepted=True, reason="admission_connected",
            )
            while True:
                try:
                    # FAB-0102: socket morto (ETIMEDOUT do keepalive) vira SocketSessionLost e
                    # encerra a admissão; só o prazo do ciclo é "modem em espera".
                    data = await bridge.read_with_deadline(reader, ADMISSION_READ_CYCLE, reader.read, 4096)
                except TimeoutError:
                    data = None
                now_epoch = int(time.time())
                current = self._peers.get(key)
                if current is not None:
                    current["lastSeenAt"] = now_epoch
                self._persist(
                    traffic_store.touch_bridge_peer, address,
                    reason="admission_waiting", now=now_epoch,
                )
                if data is None:
                    continue
                if not data:
                    break
                if current is not None:
                    current["bytesRx"] = int(current.get("bytesRx") or 0) + len(data)
        except (OSError, asyncio.IncompleteReadError):  # ConnectionError/SocketSessionLost incluídos
            pass
        finally:
            if counted:
                admission_waiting_total -= 1
                if admission_overload["active"]:
                    reevaluate_admission_cap("modem saiu")  # Q01 rev.43: estado não fica velho
                else:
                    admission_overload["waiting"] = admission_waiting_total
            self._writers.discard(writer)
            self._peers.pop(key, None)
            await bridge.close_writer(writer)

    def snapshot(self) -> dict:
        peers = sorted(
            (dict(item) for item in self._peers.values()),
            key=lambda item: (item.get("remoteIp") or "", item.get("connectedAt") or 0),
        )
        return {
            "remotePort": self.remote_port,
            "listening": bool(self.server is not None),
            "connectedPeers": len(peers),
            "peers": peers,
            "peerAllowlistEnabled": bool(self.allowed_networks),
            "peerAllowlistSource": self.allowlist_source,
            "rejectedConnections": self.rejected_connections,
            "persistenceErrors": self.persistence_errors,
            "trackedOrigins": len(self._attempts),
            "maxWaitingPeers": ADMISSION_MAX_PEERS,
            "globalCapRejections": self.global_cap_rejections,
            "metrics": {"accepted": self.accepted_connections, "rejected": self.rejected_connections,
                        "identified": 0},
        }


admission_ports: dict[int, ModemAdmissionPort] = {}


# RCG-07 Setor 4 (10): métricas do contrato v1 (docs/technical/BRIDGE_METRICS_CONTRACT.md, E02).
METRICS_VERSION = 1
METRICS_WINDOW_SECONDS = 60.0
PROCESS_STARTED_AT = int(time.time())


class MetricWindow:
    """Janela móvel (60 s) para p50/p95/max em ms; limitada em amostras (sem crescer)."""

    def __init__(self, seconds: float = METRICS_WINDOW_SECONDS, cap: int = 4096):
        self.seconds = seconds
        self.samples: deque = deque(maxlen=cap)

    def add(self, value_ms: float) -> None:
        self.samples.append((time.monotonic(), max(0.0, float(value_ms))))

    def pct(self) -> dict:
        cutoff = time.monotonic() - self.seconds
        while self.samples and self.samples[0][0] < cutoff:
            self.samples.popleft()
        values = sorted(v for _t, v in self.samples)
        if not values:
            return {"p50": None, "p95": None, "max": None}

        def at(q: float) -> float:
            return round(values[min(len(values) - 1, int(q * len(values)))], 2)

        return {"p50": at(0.50), "p95": at(0.95), "max": round(values[-1], 2)}


loop_lag_window = MetricWindow()
status_write_window = MetricWindow()
reconcile_counters = {"reloads": 0, "reloadErrors": 0}


async def loop_lag_probe(interval: float = 0.05) -> None:
    """Sonda no próprio loop: atraso entre o horário agendado e o real (H08)."""
    loop = asyncio.get_running_loop()
    while True:
        started = loop.time()
        await asyncio.sleep(interval)
        loop_lag_window.add((loop.time() - started - interval) * 1000)


def _process_fds() -> tuple[int, str]:
    try:
        return len(os.listdir("/proc/self/fd")), "proc"
    except OSError:
        # Sem /proc (dev/Windows): estimativa pelos sockets que a bridge mantém.
        estimate = len(admission_ports) + sum(
            2 + len(getattr(p, "local_writers", ())) + (1 if getattr(p, "remote_writer", None) else 0)
            for p in bridge.bridges.values()
        ) + admission_waiting_total
        return estimate, "estimated-sockets"


def _process_rss() -> int:
    try:
        with open("/proc/self/status", encoding="ascii", errors="replace") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    return int(line.split()[1]) * 1024
    except OSError:
        pass
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            class _Counters(ctypes.Structure):
                _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD)] + [
                    (name, ctypes.c_size_t) for name in (
                        "PeakWorkingSetSize", "WorkingSetSize", "QuotaPeakPagedPoolUsage",
                        "QuotaPagedPoolUsage", "QuotaPeakNonPagedPoolUsage",
                        "QuotaNonPagedPoolUsage", "PagefileUsage", "PeakPagefileUsage")
                ]

            counters = _Counters()
            counters.cb = ctypes.sizeof(counters)
            kernel32 = ctypes.windll.kernel32
            kernel32.GetCurrentProcess.restype = wintypes.HANDLE
            get_info = kernel32.K32GetProcessMemoryInfo
            get_info.argtypes = [wintypes.HANDLE, ctypes.POINTER(_Counters), wintypes.DWORD]
            get_info.restype = wintypes.BOOL
            if get_info(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
                return int(counters.WorkingSetSize)
        except Exception:
            pass
    return 0


def process_metrics() -> dict:
    fds, fds_source = _process_fds()
    fd_limit = FD_SOFT_LIMIT or (8192 if os.name == "nt" else 1048576)
    try:
        tasks = len(asyncio.all_tasks())
    except RuntimeError:
        tasks = 0
    return {
        "startedAt": PROCESS_STARTED_AT,
        "fds": fds,
        "fdsSource": fds_source,
        "fdLimit": fd_limit,
        "fdLimitSource": "rlimit" if FD_SOFT_LIMIT else "platform-default",
        "tasks": tasks,
        "rssBytes": _process_rss(),
        "loopLagMs": loop_lag_window.pct(),
        "statusWriteMs": status_write_window.pct(),
        "reloads": reconcile_counters["reloads"],
        "reloadErrors": reconcile_counters["reloadErrors"],
    }


def _reject_kind(reason: str) -> str:
    text = str(reason or "").lower()
    if "allowlist" in text:
        return "allowlist"
    if "limite de conexões" in text:
        return "rateLimit"
    if "sessão legítima" in text:
        return "activeProtected"
    if "identidade" in text:
        return "identity"
    return "other"


# RCG-07 Setor 4 (8) / P4: sem modem, cada Unit registrava "conexão perdida" a cada backoff de
# 30 s (91 % do journal em produção). Agora: 1 registro por episódio de perda por porta (e toda
# queda de sessão ATIVA), repetições contadas e resumidas a cada LOSS_LOG_SUMMARY_SECONDS e um
# registro na reconexão com o total suprimido.
LOSS_LOG_SUMMARY_SECONDS = float(bridge._env_int("RC_BRIDGE_LOSS_LOG_SUMMARY", 600, 60, 3600))


class HardenedBridgePort(bridge.BridgePort):
    """Protege peer e impede um Unit em timeout de monopolizar a linha compartilhada."""

    remote_framing = FRAMING_MODBUS_TCP

    def __init__(self, remote_port):
        super().__init__(remote_port)
        self.allowed_networks, self.allowlist_source = _networks_for_port(remote_port)
        self._attempts = defaultdict(deque)
        self._attempts_pruned_at = 0.0
        self.rejected_connections = 0
        self._unit_consecutive_timeouts: dict[int, int] = {}
        self._unit_backoff_until: dict[int, float] = {}
        self._unit_last_timeout_at: dict[int, int] = {}
        self._unit_last_response_at: dict[int, int] = {}
        self.unit_backoff_skips = 0
        self.queue_timeouts = 0
        self.queue_waiters = 0
        self.queue_occupancy = 0
        self._rapid_holding = False
        self.queue_full_rejections = 0
        self.m_sessions = {"accepted": 0, "replaced": 0, "closedFin": 0, "closedRst": 0, "closedIdle": 0,
                           "rejected": {k: 0 for k in ("allowlist", "rateLimit", "activeProtected",
                                                       "identity", "other")},
                           "staleTakeover": {k: 0 for k in ("probed", "replacedDead", "keptAlive",
                                                            "candidateGone", "heldReplaced",
                                                            "heldRejected", "inconclusive")}}
        self._probe_reads: dict[int, tuple[bytes, float]] = {}  # Unit -> (PDU de leitura, último OK)
        self._silent_read_timeouts = 0  # leituras do Rapid enviadas que expiraram sem nenhum byte
        self._takeover_lock = asyncio.Lock()
        self._takeover_held = None  # (ip, writer) da única conexão em espera da porta
        self.m_requests = {k: 0 for k in ("total", "ok", "exception", "timeout", "expired",
                                          "rejectedQueueFull", "framingError")}
        self.m_units: dict[int, dict] = {}
        self.m_queue_max = 0
        self.m_queue_wait = MetricWindow()
        self.m_latency = MetricWindow()
        self.m_last_valid_at: int | None = None
        self._loss_since: float | None = None  # episódio de perda aberto (monotônico)
        self._loss_suppressed = 0  # repetições desde o último registro
        self._loss_summary_at = 0.0
        self.connection_loss_logs_suppressed = 0

    def _log_connection_loss(self, unit, function, exc, had_session: bool) -> None:
        now = time.monotonic()
        if had_session or self._loss_since is None:
            if self._loss_since is None:
                self._loss_since = now
                self._loss_summary_at = now
            bridge.log(
                f"porta {self.remote_port}: conexão perdida Unit {unit} FC{function:02d}: "
                f"{type(exc).__name__}; backoff {UNIT_BACKOFF_MAX:.1f}s até nova sessão"
                + ("" if had_session else "; repetições sem modem serão resumidas")
            )
            return
        self._loss_suppressed += 1
        self.connection_loss_logs_suppressed += 1
        if now - self._loss_summary_at >= LOSS_LOG_SUMMARY_SECONDS:
            bridge.log(
                f"porta {self.remote_port}: sem modem há {now - self._loss_since:.0f}s; "
                f"{self._loss_suppressed} pedido(s) recusado(s) desde o último registro"
            )
            self._loss_suppressed = 0
            self._loss_summary_at = now

    def _close_loss_episode(self) -> None:
        if self._loss_since is None:
            return
        bridge.log(
            f"porta {self.remote_port}: nova sessão do modem após {time.monotonic() - self._loss_since:.0f}s "
            f"sem sessão; {self._loss_suppressed} recusa(s) sem registro individual desde o último resumo"
        )
        self._loss_since = None
        self._loss_suppressed = 0

    @staticmethod
    def _peer_ip(peer):
        if not isinstance(peer, (tuple, list)) or not peer:
            return None
        try:
            return ipaddress.ip_address(str(peer[0]))
        except ValueError:
            return None

    def _allowed(self, address) -> bool:
        if address is None:
            return False
        if not self.allowed_networks:
            return not REQUIRE_ALLOWLIST
        return any(address in network for network in self.allowed_networks)

    def _rate_allowed(self, address, now: float) -> bool:
        key = str(address)
        bucket = self._attempts[key]
        cutoff = now - 60.0
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if len(bucket) >= CONNECT_RATE_LIMIT:
            return False
        bucket.append(now)
        # I2/M03: expiração por tempo (não só acima de 2048 origens).
        if len(self._attempts) > 2048 or now - self._attempts_pruned_at >= bridge.ATTEMPT_WINDOW_SECONDS:
            bridge.prune_attempts(self._attempts, now)
            self._attempts_pruned_at = now
        return True

    def _takeover_needs_probe(self, incoming) -> bool:
        """FAB-0114 (Q01 rev 85): com sessão antiga ABERTA, toda conexão de outro IP passa pela
        sonda, sem atalho pela idade do último RX. Antes (pré-existente na main), com o Rapid
        parado > REPLACE_ACTIVE_AFTER (30 s) e o socket antigo saudável, outro IP permitido
        substituía a sessão direto, sem prova de falha."""
        current_writer = self.remote_writer
        if current_writer is None or current_writer.is_closing():
            return False
        current = self._peer_ip(self.remote_peer)
        return current is not None and current != incoming

    def _active_peer_is_protected(self, incoming, now_epoch: int) -> bool:
        current_writer = self.remote_writer
        if current_writer is None or current_writer.is_closing():
            return False
        current = self._peer_ip(self.remote_peer)
        if current is None or current == incoming:
            return False
        # Somente RX real comprova que a sessão antiga ainda está viva.
        # O Rapid continua transmitindo mesmo quando o modem já caiu; usar last_tx_at
        # aqui fazia uma sessão morta parecer ativa e bloqueava a reconexão legítima.
        activity = int(self.last_rx_at or 0)
        if activity <= 0:
            activity = int(self.connected_at or 0)
        return activity > 0 and now_epoch - activity < REPLACE_ACTIVE_AFTER

    def _record_peer(self, peer, accepted: bool, reason: str) -> None:
        address = self._peer_ip(peer)
        if address is None:
            return
        port = self.remote_port

        def failed(exc) -> None:
            bridge.log(f"porta {port}: falha ao registrar peer {address}: {type(exc).__name__}")

        # Setor 4.4: observação na fila de persistência (fora do loop), coalescida por chave.
        if not bridge.persistence.submit_observation(
            ("bridge", port, str(address), accepted, reason),
            traffic_store.record_bridge_peer, port, str(address),
            accepted=accepted, reason=reason, on_error=failed,
        ):
            failed(RuntimeError("fila de observações cheia"))

    async def _reject(self, writer, reason: str) -> None:
        self.rejected_connections += 1
        self.m_sessions["rejected"][_reject_kind(reason)] += 1
        peer = writer.get_extra_info("peername")
        self._record_peer(peer, accepted=False, reason=reason)
        bridge.log(f"porta {self.remote_port}: conexão rejeitada de {peer}: {reason}")
        await bridge.close_writer(writer)

    def metrics_snapshot(self, generators: list[dict] | None = None) -> tuple[dict, list[dict]]:
        """(ports[].metrics, ports[].units[]) do contrato v1; todo Unit de gerador aparece."""
        try:
            now_mono = asyncio.get_running_loop().time()  # mesma base do _unit_backoff_until
        except RuntimeError:
            now_mono = time.monotonic()
        now_epoch = time.time()
        metrics = {
            "sessions": {**{k: v for k, v in self.m_sessions.items() if k not in ("rejected", "staleTakeover")},
                         "rejected": dict(self.m_sessions["rejected"]),
                         "staleTakeover": dict(self.m_sessions["staleTakeover"])},
            "requests": dict(self.m_requests),
            "queue": {"depth": self.queue_waiters, "max": self.m_queue_max,
                      "limit": bridge.QUEUE_LIMIT, "waitMsP95": self.m_queue_wait.pct()["p95"]},
            "latencyMs": self.m_latency.pct(),
            "lastValidResponseAt": self.m_last_valid_at,
            "rapidClients": len(self.local_writers),
        }
        unit_ids = set(self.m_units)
        for generator in generators or []:
            if isinstance(generator.get("unit"), int):
                unit_ids.add(generator["unit"])
        units = []
        for unit in sorted(unit_ids):
            data = self.m_units.get(unit) or {
                "requests": 0, "ok": 0, "exception": 0, "timeout": 0, "crcError": 0,
                "lastOkAt": None, "consecutiveFailures": 0,
            }
            until = self._unit_backoff_until.get(unit, 0.0)
            units.append({
                "unit": unit, **data,
                "backoffUntil": int(now_epoch + (until - now_mono)) if until > now_mono else None,
            })
        return metrics, units

    def _clear_unit_backoff(self) -> None:
        self._unit_consecutive_timeouts.clear()
        self._unit_backoff_until.clear()
        self._unit_last_timeout_at.clear()
        self._unit_last_response_at.clear()

    def _unit_health_snapshot(self) -> dict[str, dict]:
        now = time.monotonic()
        units = set(self._unit_consecutive_timeouts)
        units.update(self._unit_backoff_until)
        units.update(self._unit_last_timeout_at)
        units.update(self._unit_last_response_at)
        return {
            str(unit): {
                "consecutiveTimeouts": int(self._unit_consecutive_timeouts.get(unit, 0)),
                "backoffRemainingSeconds": round(
                    max(0.0, self._unit_backoff_until.get(unit, 0.0) - now),
                    3,
                ),
                "lastTimeoutAt": self._unit_last_timeout_at.get(unit),
                "lastResponseAt": self._unit_last_response_at.get(unit),
            }
            for unit in sorted(units)
        }

    async def accept_remote(self, reader, writer):
        if self._closing:
            await bridge.close_writer(writer)
            return
        peer = writer.get_extra_info("peername")
        address = self._peer_ip(peer)
        now_mono = time.monotonic()
        now_epoch = int(time.time())
        if not self._allowed(address):
            await self._reject(writer, "origem fora da allowlist")
            return
        if not self._rate_allowed(address, now_mono):
            await self._reject(writer, "limite de conexões por minuto excedido")
            return
        if self._takeover_needs_probe(address):
            stats = self.m_sessions["staleTakeover"]
            held = self._takeover_held
            if held is not None and not held[1].is_closing():
                if held[0] != address:
                    stats["heldRejected"] += 1
                    await self._reject(writer, "sessão legítima de outro peer ainda está ativa (outra conexão já em espera)")
                    return
                stats["heldReplaced"] += 1  # o mesmo modem tentou de novo: a mais nova assume a espera
                await bridge.close_writer(held[1])
            async with self._takeover_lock:  # uma espera por porta
                if self._closing or writer.is_closing():
                    await bridge.close_writer(writer)
                    return
                if self._takeover_needs_probe(address):
                    old_peer = self._peer_ip(self.remote_peer)
                    self._takeover_held = (address, writer)
                    bridge.log(
                        f"porta {self.remote_port}: conexão de {address} em espera; sondando a sessão de "
                        f"{old_peer} com leitura"
                    )
                    try:
                        verdict, detail = await self._probe_protected_session(writer, address)
                    finally:
                        if self._takeover_held is not None and self._takeover_held[1] is writer:
                            self._takeover_held = None
                    stats["probed"] += 1
                    if verdict == "gone":
                        stats["candidateGone"] += 1
                        bridge.log(f"porta {self.remote_port}: conexão em espera de {address} encerrada ({detail})")
                        await bridge.close_writer(writer)
                        return
                    if verdict == "inconclusive":
                        stats["inconclusive"] += 1
                        bridge.log(
                            f"porta {self.remote_port}: sessão de {old_peer} sem prova de falha ao fim de "
                            f"{TAKEOVER_WINDOW_SECONDS:g}s ({detail}); conexão em espera de {address} fechada"
                        )
                        await self._reject(writer, "sessão legítima de outro peer ainda está ativa")
                        return
                    if verdict == "alive":
                        stats["keptAlive"] += 1
                        bridge.log(
                            f"porta {self.remote_port}: sessão de {old_peer} viva ({detail}); conexão em espera "
                            f"de {address} fechada"
                        )
                        await self._reject(writer, "sessão legítima de outro peer ainda está ativa")
                        return
                    if writer.is_closing():  # Q01 rev 83: candidata fechou -> não promove nem derruba a antiga
                        stats["candidateGone"] += 1
                        bridge.log(
                            f"porta {self.remote_port}: sessão de {old_peer} morta ({detail}), mas a conexão "
                            f"em espera de {address} já fechou; nada promovido, antiga intocada"
                        )
                        await bridge.close_writer(writer)
                        return
                    stats["replacedDead"] += 1
                    bridge.log(
                        f"porta {self.remote_port}: sessão de {old_peer} morta ({detail}); fechada e "
                        f"conexão de {address} promovida"
                    )
                if self._closing:
                    await bridge.close_writer(writer)
                    return
        self._record_peer(peer, accepted=True, reason="conexão aceita")
        self._clear_unit_backoff()
        self._close_loss_episode()
        self.m_sessions["accepted"] += 1
        if self.remote_reader is not None and self.remote_reader is not reader:
            self.m_sessions["replaced"] += 1
            try:
                self.remote_reader._rc_close_counted = True  # substituída: não é FIN/RST/ociosa
            except Exception:
                pass
        await super().accept_remote(reader, writer)

    def _rx_arrived(self, reader) -> int:
        """FAB-0114 (Q01 rev 84): bytes que CHEGARAM na sessão: consumidos (bytes_rx), descartados
        (não solicitados no MBAP, drenagem no RTU) e ainda no buffer (frame MBAP/RTU parcial que readexactly não
        consumiu). Só cresce com chegada; consumir move do buffer para bytes_rx."""
        buffered = len(getattr(reader, "_buffer", b"") or b"") if reader is not None else 0
        discarded = int(getattr(self, "unsolicited_bytes", 0) or 0) + int(getattr(self, "rtu_drained_bytes", 0) or 0)
        return int(self.bytes_rx) + discarded + buffered

    def _request_timeout_seconds(self) -> float:
        return float(getattr(self, "rtu_timeout", None) or bridge.TIMEOUT)

    async def _probe_protected_session(self, candidate, candidate_ip=None) -> tuple[str, str]:
        """FAB-0114 (Q01 rev 81/82): sonda ativa de LEITURA na sessão protegida.

        Retorna ("alive"|"dead"|"gone"|"inconclusive", detalhe). Reenvia uma leitura que o Rapid
        fez na porta (FC03/FC04; escrita é impossível: a PDU é verificada), pelo mesmo
        request_locked do Rapid sob remote_lock, sem passar pelo backoff da Unit e sem tocar nas
        métricas/backoff do Rapid. Sem leitura conhecida ou com a Unit RTU bloqueada, espera dentro
        de TAKEOVER_WINDOW_SECONDS; só então "inconclusive".
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + TAKEOVER_WINDOW_SECONDS
        writer = self.remote_writer
        timeout = self._request_timeout_seconds()
        failures = 0
        silent0 = self._silent_read_timeouts
        reader0 = self.remote_reader
        arrived0 = self._rx_arrived(reader0)
        waiting = "aguardando a primeira leitura do Rapid nesta porta"
        while True:
            # Q01 rev 84: QUALQUER byte na sessão antiga desde a chegada da candidata (parcial,
            # de qualquer Unit) = viva. A prova de morta (abaixo) só vale com zero bytes na sessão
            # inteira desde então: os timeouts contados são necessariamente consecutivos.
            if self.remote_writer is writer and self._rx_arrived(reader0) > arrived0:
                return "alive", f"{self._rx_arrived(reader0) - arrived0} B chegaram na sessão antiga durante a espera"
            rapid_silent = self._silent_read_timeouts - silent0
            if failures + rapid_silent >= TAKEOVER_PROBE_ATTEMPTS and self.remote_writer is writer:
                return "dead", (
                    f"{failures} leitura(s) de sonda e {rapid_silent} do Rapid sem nenhum byte de volta"
                )
            if candidate.is_closing():
                return "gone", "o peer novo fechou a conexão durante a espera"
            current = self.remote_writer
            if current is None or current.is_closing():
                return "dead", "sessão encerrada durante a espera"
            if current is not writer:  # o próprio peer antigo reconectou: sonda a sessão atual
                writer, failures, silent0 = current, 0, self._silent_read_timeouts
                reader0 = self.remote_reader
                arrived0 = self._rx_arrived(reader0)
                if candidate_ip is not None and not self._takeover_needs_probe(candidate_ip):
                    return "dead", "sessão trocada por outra do mesmo IP da candidata durante a espera"
            if loop.time() >= deadline:
                return "inconclusive", waiting
            reads = sorted(self._probe_reads.items(), key=lambda item: -item[1][1])[:3]
            sent = False
            for unit, (pdu, _ok_at) in reads:
                kind, detail = await self._probe_read_once(writer, unit, pdu, timeout, deadline)
                if kind in ("alive", "dead"):
                    return kind, detail
                if kind == "noanswer":
                    failures += 1
                    sent = True
                    break  # o topo do laço decide (sonda + leituras do Rapid sem resposta)
                if kind == "retry":
                    waiting = detail
                    break  # sem prova; pausa e reavalia
                waiting = detail  # "unsent": Unit bloqueada; tenta a próxima leitura
            if not reads:
                waiting = "aguardando a primeira leitura do Rapid nesta porta"
            if not sent:
                await asyncio.sleep(TAKEOVER_RETRY_SECONDS)

    async def _probe_read_once(self, writer, unit, pdu, timeout, deadline):
        """Uma leitura de sonda: ("alive"|"dead"|"noanswer"|"unsent"|"retry", detalhe)."""
        if not pdu or pdu[0] not in bridge.READ_FUNCTIONS:
            raise PermissionError(f"sonda só lê: FC{pdu[:1].hex()} recusada")
        label = f"Unit {unit} FC{pdu[0]:02d}"
        loop = asyncio.get_running_loop()
        try:
            await asyncio.wait_for(self.remote_lock.acquire(), max(0.1, deadline - loop.time()))
        except asyncio.TimeoutError:
            return "unsent", "fila da porta ocupada"
        reader = self.remote_reader
        rx0, tx0 = self._rx_arrived(reader), self.bytes_tx
        try:
            if self.remote_writer is not writer or writer.is_closing():
                return "retry", "sessão mudou antes da sonda"
            await asyncio.wait_for(self.request_locked(unit, pdu), 2 * timeout)
            return "alive", f"{label} respondeu à sonda"
        except PermissionError:
            raise
        except bridge.MbapSessionChanged:  # antes de TimeoutError (é subclasse); o laço reavalia
            return "retry", "sessão mudou durante a sonda"
        except (RtuCorrelationLost, RtuSessionBarrier) as exc:
            # Q01 rev 83: se a própria bridge LIMPOU a sessão antiga, ela acabou -> morta (promove);
            # se a sessão segue de pé, houve tráfego RTU de volta -> viva.
            if writer.is_closing() or self.remote_writer is not writer:
                return "dead", f"{label}: {type(exc).__name__} encerrou a sessão antiga"
            return "alive", f"{label}: {type(exc).__name__} (houve tráfego RTU, sessão mantida)"
        except (asyncio.TimeoutError, TimeoutError, ValueError) as exc:
            if self._rx_arrived(reader) > rx0:
                return "alive", f"{label}: {self._rx_arrived(reader) - rx0} B de volta ({type(exc).__name__})"
            if self.bytes_tx == tx0:
                return "unsent", f"{label} não enviada ({type(exc).__name__}); aguardando liberação"
            return "noanswer", f"{label} sem resposta"
        except (bridge.SocketSessionLost, bridge.DrainTimeout, ConnectionResetError, BrokenPipeError,
                ConnectionAbortedError, asyncio.IncompleteReadError) as exc:
            return "dead", f"erro de socket na sonda: {type(exc).__name__}"
        except ConnectionError as exc:  # genérico: só é morte se o socket de fato acabou
            if writer.is_closing() or self.remote_writer is not writer:
                return "dead", f"sessão encerrada na sonda ({exc})"
            if self._rx_arrived(reader) > rx0:
                return "alive", f"{label}: {self._rx_arrived(reader) - rx0} B de volta ({type(exc).__name__})"
            return "retry", f"{type(exc).__name__}: {exc}"
        except OSError as exc:  # erro de transporte do kernel (EHOSTUNREACH, ETIMEDOUT com errno...)
            return "dead", f"erro de transporte na sonda: {type(exc).__name__}"
        finally:
            self.remote_lock.release()

    def _forget_session(self, reader) -> None:
        """Métricas (contrato v1): classifica o fim da sessão uma única vez por reader."""
        super()._forget_session(reader)
        if reader is None or self._closing or getattr(reader, "_rc_close_counted", False):
            return
        try:
            reader._rc_close_counted = True
        except Exception:
            return
        exc = reader.exception() if hasattr(reader, "exception") else None
        if exc is not None:
            idle = isinstance(exc, TimeoutError) or getattr(exc, "errno", None) == 110  # ETIMEDOUT
            self.m_sessions["closedIdle" if idle else "closedRst"] += 1
        elif hasattr(reader, "at_eof") and reader.at_eof():
            self.m_sessions["closedFin"] += 1
        else:
            self.m_sessions["closedRst"] += 1  # encerrada por erro/dessincronia do lado da bridge

    async def transact(self, local_tid, unit, pdu):
        """Métricas (contrato v1): cada pedido termina em exatamente um resultado."""
        outcome: dict = {}
        self.m_requests["total"] += 1
        try:
            unit_key = int(unit)
        except (TypeError, ValueError):
            unit_key = 0
        unit_metrics = self.m_units.setdefault(unit_key, {
            "requests": 0, "ok": 0, "exception": 0, "timeout": 0, "crcError": 0,
            "lastOkAt": None, "consecutiveFailures": 0,
        })
        unit_metrics["requests"] += 1
        response = b""
        try:
            response = await self._transact_measured(local_tid, unit, pdu, outcome)
            return response
        finally:
            kind = outcome.get("kind")
            if kind is None:
                kind = "exception" if (not response or response[0] & 0x80) else "ok"
            self.m_requests[kind] += 1
            if kind == "ok":
                now = int(time.time())
                self.m_last_valid_at = now
                unit_metrics["ok"] += 1
                unit_metrics["lastOkAt"] = now
                unit_metrics["consecutiveFailures"] = 0
            else:
                unit_metrics["consecutiveFailures"] += 1
                if kind in ("exception", "timeout"):
                    unit_metrics[kind] += 1
                elif kind == "framingError":
                    unit_metrics["exception"] += 1  # o Rapid recebe exceção 0x0B
                    if outcome.get("crc"):
                        unit_metrics["crcError"] += 1
                else:  # expired / rejectedQueueFull: exceção 0x06 entregue ao Rapid
                    unit_metrics["exception"] += 1

    async def _transact_measured(self, local_tid, unit, pdu, outcome):
        if not pdu:
            return bridge.exception_pdu(0, 3)
        function = pdu[0]
        if function not in bridge.READ_FUNCTIONS:
            return bridge.exception_pdu(function, 1)

        unit = int(unit)
        if unit not in self._probe_reads:  # FAB-0114: leitura do Rapid disponível para a sonda
            self._probe_reads[unit] = (bytes(pdu), 0.0)
        # RCG-07 I1/H06: fila limitada em QUANTIDADE (no máximo QUEUE_LIMIT esperando) e em
        # DURAÇÃO (QUEUE_TIMEOUT). Fila cheia: exceção 6 imediata, sem entrar na fila nem enviar.
        # Q01 rev.30: ocupação própria (em uso + esperando), contada ANTES de tentar o lock e
        # descontada no finally, independente de lock.locked() (sem corrida no handoff). Um
        # comando segurando o lock (fora do transact) ocupa a vaga de "em uso".
        foreign_holder = 1 if (self.remote_lock.locked() and not self._rapid_holding) else 0
        if self.queue_occupancy + foreign_holder >= 1 + bridge.QUEUE_LIMIT:
            self.queue_full_rejections += 1
            outcome["kind"] = "rejectedQueueFull"
            return bridge.exception_pdu(function, 6)
        self.queue_occupancy += 1
        try:
            self.queue_waiters += 1
            self.m_queue_max = max(self.m_queue_max, self.queue_waiters)
            wait_started = time.monotonic()
            try:
                await asyncio.wait_for(self.remote_lock.acquire(), bridge.QUEUE_TIMEOUT)
            except asyncio.TimeoutError:
                self.queue_timeouts += 1
                outcome["kind"] = "expired"
                return bridge.exception_pdu(function, 6)  # Server Device Busy: nada enviado
            finally:
                self.queue_waiters -= 1
                self.m_queue_wait.add((time.monotonic() - wait_started) * 1000)
            self._rapid_holding = True
            try:
                return await self._transact_holding_lock(unit, function, pdu, outcome)
            finally:
                self._rapid_holding = False
                self.remote_lock.release()
        finally:
            self.queue_occupancy -= 1

    async def _transact_holding_lock(self, unit, function, pdu, outcome=None):
        outcome = {} if outcome is None else outcome
        loop = asyncio.get_running_loop()
        now_mono = loop.time()
        until = self._unit_backoff_until.get(unit, 0.0)
        if until > now_mono:
            self.unit_backoff_skips += 1
            return bridge.exception_pdu(function, 11)

        writer = self.remote_writer
        rx_reader = self.remote_reader
        rx_before, tx_before = self._rx_arrived(rx_reader), self.bytes_tx
        try:
            sent_at = time.monotonic()
            response = await self.request_locked(unit, pdu)
            self.m_latency.add((time.monotonic() - sent_at) * 1000)
            self._unit_consecutive_timeouts[unit] = 0
            self._unit_backoff_until.pop(unit, None)
            self._unit_last_response_at[unit] = int(time.time())
            if function in bridge.READ_FUNCTIONS and response and not response[0] & 0x80:
                self._probe_reads[unit] = (bytes(pdu), time.monotonic())  # FAB-0114: sonda de leitura
            return response
        except bridge.MbapSessionChanged as exc:  # RTU (A01) e MBAP (RCG-07 B1)
            bridge.log(
                f"porta {self.remote_port}: Unit {unit} FC{function:02d} abortada: {exc}; "
                "nada entregue, próxima tentativa usa a sessão nova"
            )
            return bridge.exception_pdu(function, 11)
        except asyncio.TimeoutError:
            if self.bytes_tx != tx_before and self._rx_arrived(rx_reader) <= rx_before:
                self._silent_read_timeouts += 1  # FAB-0114: prova de morte para a sonda da troca
            self.timeouts += 1
            outcome["kind"] = "timeout"
            failures = int(self._unit_consecutive_timeouts.get(unit, 0)) + 1
            self._unit_consecutive_timeouts[unit] = failures
            delay = min(UNIT_BACKOFF_MAX, UNIT_BACKOFF_BASE * (2 ** min(failures - 1, 8)))
            self._unit_backoff_until[unit] = loop.time() + delay
            self._unit_last_timeout_at[unit] = int(time.time())
            bridge.log(
                f"porta {self.remote_port}: timeout Unit {unit} FC{function:02d}; "
                f"backoff {delay:.1f}s sem derrubar os demais Units"
            )
            return bridge.exception_pdu(function, 11)
        except (ConnectionError, asyncio.IncompleteReadError) as exc:
            self.errors += 1
            # Quando o modem cai, o Rapid SCADA continua consultando a porta local.
            # Sem backoff isso gerava centenas de erros por minuto e inundava o journal.
            # Uma nova sessão remota limpa o backoff imediatamente em accept_remote().
            self._unit_backoff_until[unit] = loop.time() + UNIT_BACKOFF_MAX
            self._log_connection_loss(unit, function, exc, had_session=writer is not None)
            await self.clear_remote(only_writer=writer)
            return bridge.exception_pdu(function, 11)
        except Exception as exc:
            self.errors += 1
            if isinstance(exc, ValueError):  # MBAP/RTU inválido, CRC, eco/forma divergente
                outcome["kind"] = "framingError"
                outcome["crc"] = isinstance(exc, RtuCrcError)
            self._unit_backoff_until[unit] = loop.time() + UNIT_BACKOFF_MAX
            bridge.log(
                f"porta {self.remote_port}: erro remoto Unit {unit} FC{function:02d}: {exc}; "
                f"backoff {UNIT_BACKOFF_MAX:.1f}s até nova sessão"
            )
            await self.clear_remote(only_writer=writer)
            return bridge.exception_pdu(function, 11)

    def snapshot(self):
        return {
            **super().snapshot(),
            "remoteFraming": self.remote_framing,
            "rejectedConnections": self.rejected_connections,
            "peerAllowlistEnabled": bool(bridge.bridges)
            and all(bool(getattr(item, "allowed_networks", [])) for item in bridge.bridges.values()),
            "peerAllowlistGlobalEnabled": bool(REMOTE_ALLOWED_NETWORKS),
            "peerAllowlistPortsConfigured": sorted(PORT_ALLOWED_NETWORKS),
            "peerAllowlistRequired": REQUIRE_ALLOWLIST,
            "connectRateLimitPerMinute": CONNECT_RATE_LIMIT,
            "activePeerProtectionSeconds": REPLACE_ACTIVE_AFTER,
            "unitBackoffBaseSeconds": UNIT_BACKOFF_BASE,
            "unitBackoffMaxSeconds": UNIT_BACKOFF_MAX,
            "unitBackoffSkips": self.unit_backoff_skips,
            "connectionLossLogsSuppressed": self.connection_loss_logs_suppressed,
            "queueTimeouts": self.queue_timeouts,
            "queueWaiters": self.queue_waiters,
            "queueOccupancy": self.queue_occupancy,
            "queueLimit": bridge.QUEUE_LIMIT,
            "queueFullRejections": self.queue_full_rejections,
            "unitHealth": self._unit_health_snapshot(),
        }


class HardenedRtuBridgePort(HardenedBridgePort):
    """Converte MBAP local do Rapid para Modbus RTU transparente no modem."""

    remote_framing = FRAMING_MODBUS_RTU

    def __init__(self, remote_port):
        super().__init__(remote_port)
        raw_timeout = str(
            os.environ.get(f"RC_RAPID_BRIDGE_TIMEOUT_{int(remote_port)}", "")
        ).strip()
        self.rtu_timeout = float(raw_timeout) if raw_timeout else float(bridge.TIMEOUT)
        if not 0.5 <= self.rtu_timeout <= 30.0:
            raise ValueError(
                f"timeout RTU inválido na porta {int(remote_port)}: {self.rtu_timeout}"
            )
        # RCG-06 A01 (desenho R5 validado pelo Q01): RTU não tem transaction id.
        # Depois de um timeout do Unit X a classe (FC, byte count) expirada fica ANTIGA e X fica
        # BLOQUEADO: nenhum dado de X é entregue nesta sessão TCP. Uma sonda de vida (classe que
        # não pode ser confundida com nenhuma antiga) só decide QUANDO reabrir: concluída, a
        # bridge fecha a sessão TCP do modem sem entregar nada; o modem reconecta e a sessão nova
        # começa zerada, com drenagem até silêncio antes do 1º envio. Sonda sem resposta: X segue
        # bloqueado, sem reabrir (escravo mudo não faz a porta oscilar). Sem sonda distinguível:
        # falha fechada (exceção 11, nada enviado). Estado vinculado ao par reader/writer.
        quiet_ms = bridge._env_float("RC_RAPID_RTU_QUIET_MS", 300.0, 50.0, 2000.0)  # FAB-0109 M16
        self.rtu_quiet = min(2.0, max(0.05, quiet_ms / 1000.0))
        self.rtu_drain_limit = max(1.0, self.rtu_timeout + 2 * self.rtu_quiet)
        self._rtu_state_reader = None
        self._rtu_dirty = False
        self._rtu_stale: dict[int, set[tuple[int, int]]] = {}
        self.rtu_discarded_frames = 0
        self._rtu_discard_log = bridge.DiscardLog()  # FAB-0106 A3: log agregado
        self.rtu_stale_frames = 0
        self.rtu_drained_bytes = 0
        self.rtu_liveness_probes = 0
        self.rtu_probe_expired = 0
        self.rtu_last_probe_expired: dict | None = None
        self.rtu_session_reopens = 0
        self.rtu_blocked_without_probe = 0
        self.rtu_correlation_resets = 0
        # Q01 rev.24: escrita enviada sem eco válido -> sessão suja; nada mais é enviado nela.
        self._rtu_pending_write_reader = None
        self.rtu_pending_write_closes = 0

    def _forget_session(self, reader) -> None:
        super()._forget_session(reader)  # métricas de encerramento (contrato v1)
        # Q01 rev.25: soltar referências ao reader da sessão encerrada (estado/eco pendente).
        if reader is None:
            return
        if self._rtu_state_reader is reader:
            self._rtu_state_reader = None
            self._rtu_stale = {}
        if self._rtu_pending_write_reader is reader:
            self._rtu_pending_write_reader = None

    def _rtu_session_state(self) -> None:
        reader = self.remote_reader
        if self._rtu_state_reader is not reader:
            self._rtu_state_reader = reader
            # Sessão nova: estado zerado; drenagem até silêncio antes do 1º envio.
            self._rtu_dirty = reader is not None
            self._rtu_stale = {}

    def _mark_rtu_stale(self, reader, unit: int, function: int, byte_count: int) -> None:
        """Registra resposta possivelmente tardia, só se o estado ainda for desta sessão."""
        if self._rtu_state_reader is not reader:
            return
        self._rtu_dirty = True
        self._rtu_stale.setdefault(int(unit), set()).add((int(function), int(byte_count)))

    async def _read_rtu_frame(self, reader, deadline: float, allow_echo: bool = False):
        """Lê um frame RTU completo com CRC válido: (unit, function, byte_count|None, frame).

        ``allow_echo`` (só no caminho privilegiado): aceita eco FC06/FC16 de 8 bytes.
        """
        loop = asyncio.get_running_loop()

        async def read_exactly(count: int) -> bytes:
            remaining = deadline - loop.time()
            if remaining <= 0:
                raise asyncio.TimeoutError()
            data = await bridge.read_with_deadline(reader, remaining, reader.readexactly, count)
            self.bytes_rx += len(data)
            self.last_rx_at = int(time.time())
            return data

        head = await read_exactly(2)
        unit, function = head[0], head[1]
        if function & 0x80:
            frame = head + await read_exactly(3)
            _validate_rtu_crc(frame)
            return unit, function, None, frame
        if allow_echo and function in (6, 16):
            frame = head + await read_exactly(6)
            _validate_rtu_crc(frame)
            return unit, function, None, frame
        if function not in bridge.READ_FUNCTIONS:
            # Sem tamanho conhecido não há como delimitar o frame: fluxo perdido.
            raise ValueError(
                f"função RTU {function} não delimitável no caminho somente leitura"
            )
        byte_count_raw = await read_exactly(1)
        byte_count = byte_count_raw[0]
        if byte_count <= 0 or byte_count > 250:
            raise ValueError(f"byte count RTU inválido: {byte_count}")
        frame = head + byte_count_raw + await read_exactly(byte_count + 2)
        _validate_rtu_crc(frame)
        return unit, function, byte_count, frame

    def _log_discarded_rtu(self, unit: int, function: int, byte_count, why: str) -> None:
        self.rtu_discarded_frames += 1
        self._rtu_discard_log.record(
            f"porta {self.remote_port}: descartando frame RTU ({why}) Unit {unit} FC{function:02X}"
            + (f" byte_count={byte_count}" if byte_count is not None else "")
        )

    def _check_rtu_pair(self, reader, writer, where: str) -> None:
        if self.remote_reader is not reader or self.remote_writer is not writer:
            raise RtuSessionChanged(f"sessão do modem trocou {where}")

    async def _drain_rtu_until_quiet(self, reader, writer) -> int:
        """Descarta tudo até o enlace ficar `rtu_quiet` segundos em silêncio (só neste par)."""
        if reader is None:
            return 0
        loop = asyncio.get_running_loop()
        limit = loop.time() + self.rtu_drain_limit
        drained = 0
        while True:
            self._check_rtu_pair(reader, writer, "durante a drenagem")
            if loop.time() >= limit:
                self.rtu_correlation_resets += 1
                raise RtuCorrelationLost(
                    f"porta {self.remote_port}: enlace RTU não silenciou em "
                    f"{self.rtu_drain_limit:.1f}s; sessão será restabelecida"
                )
            wait = min(self.rtu_quiet, limit - loop.time())
            try:
                data = await bridge.read_with_deadline(reader, max(0.001, wait), reader.read, 512)
            except asyncio.TimeoutError:
                if wait < self.rtu_quiet:
                    continue  # janela truncada pelo limite: não prova silêncio
                break  # silêncio
            if not data:
                self._check_rtu_pair(reader, writer, "durante a drenagem")
                raise ConnectionError("modem fechou a conexão durante a drenagem RTU")
            drained += len(data)
        if drained:
            self.rtu_drained_bytes += drained
            bridge.log(
                f"porta {self.remote_port}: {drained} bytes RTU antigos descartados antes do envio"
            )
        return drained

    async def _read_rtu_response(
        self,
        expected_unit: int,
        expected_function: int,
        expected_byte_count: int | None = None,
        reader=None,
    ) -> bytes:
        reader = reader if reader is not None else self.remote_reader
        if reader is None:
            raise ConnectionError("modem desconectado")
        deadline = asyncio.get_running_loop().time() + self.rtu_timeout
        unit_class = (int(expected_unit), int(expected_function))
        try:
            while True:
                unit, function, byte_count, frame = await self._read_rtu_frame(reader, deadline)
                if (unit, function & 0x7F) != unit_class:
                    # RCG-06 A02: frame íntegro de outro Unit/função; descarta sem derrubar a porta.
                    self._log_discarded_rtu(unit, function, byte_count, "outro Unit/função")
                    continue
                if function & 0x80 or expected_byte_count is None or byte_count == expected_byte_count:
                    return frame[1:-2]
                self._log_discarded_rtu(unit, function, byte_count, "tamanho de outra requisição")
        except asyncio.TimeoutError:
            if expected_byte_count is not None:
                self._mark_rtu_stale(reader, expected_unit, expected_function, expected_byte_count)
            raise

    def _liveness_probe_class(self, unit: int, pdu: bytes):
        """(função, quantidade, aceita_exceção) distinguível de toda classe antiga, ou None."""
        stale = self._rtu_stale.get(int(unit), set())
        original = int(pdu[0])
        other = 4 if original == 3 else 3
        stale_functions = {function for function, _ in stale}
        for function in (other, original):
            if function not in stale_functions:
                # FC sem nada antigo: qualquer resposta dela (normal ou exceção) é nova.
                return function, 1, True
        # Após falha nas duas FCs, intercalar por tamanho. Assim um dispositivo
        # que ignora a FC alternativa não espera 125 timeouts para repetir a sua.
        for candidate in range(1, RTU_MAX_READ_REGISTERS + 1):
            for function in (original, other):
                if (function, candidate * 2) not in stale:
                    # Ambas as FCs contaminadas: só resposta NORMAL com tamanho livre conclui.
                    return function, candidate, False
        return None

    async def _rtu_liveness_probe(self, unit: int, pdu: bytes, reader, writer) -> None:
        """Unit bloqueado: decide se a sessão deve ser reaberta. Nunca libera dados."""
        choice = self._liveness_probe_class(unit, pdu)
        if choice is None:
            self.rtu_blocked_without_probe += 1
            bridge.log(
                f"porta {self.remote_port}: Unit {unit} bloqueado sem sonda distinguível; "
                "nada enviado nem entregue até nova sessão"
            )
            raise RtuUnitBlocked(f"Unit {unit} bloqueado sem sonda distinguível")
        function, quantity, accept_exception = choice
        probe = bytes([function]) + pdu[1:3] + struct.pack(">H", quantity)
        frame = _rtu_frame(unit, probe)
        self.rtu_liveness_probes += 1
        self._check_rtu_pair(reader, writer, "antes do envio da sonda")
        writer.write(frame)
        await bridge.drain_with_deadline(writer, f"porta {self.remote_port} sonda RTU")
        self.bytes_tx += len(frame)
        self.last_tx_at = int(time.time())
        self._check_rtu_pair(reader, writer, "após o envio da sonda")
        deadline = asyncio.get_running_loop().time() + self.rtu_timeout
        try:
            while True:
                rx_unit, rx_function, byte_count, _frame = await self._read_rtu_frame(reader, deadline)
                if self.remote_reader is not reader:
                    break  # sessão trocou durante o await: resultado descartado abaixo
                if rx_unit != int(unit):
                    self._log_discarded_rtu(rx_unit, rx_function, byte_count, "outro Unit/função")
                    continue
                if (rx_function & 0x7F) == function:
                    if rx_function & 0x80:
                        if accept_exception:
                            break
                        self._log_discarded_rtu(rx_unit, rx_function, None, "exceção ambígua na sonda")
                        continue
                    if byte_count == quantity * 2:
                        break
                self.rtu_stale_frames += 1
                self._log_discarded_rtu(rx_unit, rx_function, byte_count, "resposta antiga de Unit bloqueado")
        except asyncio.TimeoutError:
            if self.remote_reader is not reader or self.remote_writer is not writer:
                raise RtuSessionChanged(f"durante a sonda do Unit {unit}") from None
            if self.remote_reader is reader:
                self.rtu_probe_expired += 1
                self.rtu_last_probe_expired = {
                    "unit": int(unit), "function": function, "quantity": quantity, "at": int(time.time()),
                }
                self._mark_rtu_stale(reader, unit, function, quantity * 2)
                bridge.log(
                    f"porta {self.remote_port}: EVENTO sonda RTU expirada Unit {unit} FC{function:02d} "
                    f"qtd {quantity}; Unit segue bloqueado, sessão mantida"
                )
            raise RtuUnitBlocked(f"Unit {unit} sem resposta à sonda") from None
        except (asyncio.IncompleteReadError, ConnectionError, ValueError):
            if self.remote_reader is not reader:
                raise RtuSessionChanged(f"durante a sonda do Unit {unit}") from None
            raise
        if self.remote_reader is not reader or self.remote_writer is not writer:
            # Nunca fechar por engano o modem recém-reconectado.
            raise RtuSessionChanged(f"durante a sonda do Unit {unit}; resultado descartado")
        self.rtu_session_reopens += 1
        bridge.log(
            f"porta {self.remote_port}: Unit {unit} respondeu à sonda após timeout; "
            "fechando sessão TCP sem entregar dados (barreira RCG-06 A01)"
        )
        await self.clear_remote(only_writer=writer)
        raise RtuSessionBarrier(f"porta {self.remote_port}: sessão reaberta para limpar Unit {unit}")

    async def request_locked(self, unit, pdu):
        if not pdu:
            raise ValueError("PDU vazio")
        function = pdu[0]
        if function not in bridge.READ_FUNCTIONS:
            raise PermissionError(f"FC{function:02d} bloqueada no reverse TCP RTU somente leitura")
        reader = self.remote_reader
        writer = self.remote_writer
        if reader is None or writer is None or writer.is_closing():
            raise ConnectionError("modem desconectado")

        # RCG-06 A01: um único par reader/writer por transação; se mudar em qualquer ponto,
        # aborta (nada entregue nem enviado na sessão nova; ela começa com drenagem própria).
        try:
            return await self._request_rtu_pair(unit, pdu, reader, writer)
        except (RtuSessionChanged, RtuSessionBarrier):
            raise  # barreira: fechamento intencional desta sessão pela própria bridge
        except Exception as exc:
            if self.remote_reader is not reader or self.remote_writer is not writer:
                # Erro de I/O do par ANTIGO (ex.: reset durante writer.drain()): não pode
                # aplicar backoff nem fechar a sessão nova (revisão Q01 R6).
                raise RtuSessionChanged(
                    f"durante a transação ({type(exc).__name__} no par antigo)"
                ) from exc
            raise

    async def _close_if_pending_write(self, reader, writer, label: str) -> None:
        """Escrita anterior sem eco nesta sessão: fecha ANTES de qualquer novo envio."""
        if self._rtu_pending_write_reader is not None and self._rtu_pending_write_reader is reader:
            self.rtu_pending_write_closes += 1
            self._rtu_pending_write_reader = None
            bridge.log(
                f"porta {self.remote_port}: eco de escrita pendente nesta sessão; fechando antes de "
                f"{label} (nada enviado)"
            )
            await self.clear_remote(only_writer=writer)
            raise RtuCorrelationLost(f"eco de escrita pendente; sessão encerrada antes de {label}")

    async def _request_rtu_pair(self, unit, pdu, reader, writer):
        function = pdu[0]
        await self._close_if_pending_write(reader, writer, "leitura Rapid")
        self._rtu_session_state()
        if self._rtu_dirty or len(getattr(reader, "_buffer", b"") or b""):
            # Nada recebido antes deste envio pode virar resposta dele.
            await self._drain_rtu_until_quiet(reader, writer)
            self._check_rtu_pair(reader, writer, "após a drenagem")
            self._rtu_dirty = False
        if int(unit) in self._rtu_stale:
            await self._rtu_liveness_probe(int(unit), pdu, reader, writer)  # sempre levanta
        self._check_rtu_pair(reader, writer, "antes do envio")
        frame = _rtu_frame(unit, pdu)
        writer.write(frame)
        await bridge.drain_with_deadline(writer, f"porta {self.remote_port} RTU")
        self.bytes_tx += len(frame)
        self.last_tx_at = int(time.time())
        self._check_rtu_pair(reader, writer, "após o envio")

        expected_byte_count = None
        if function in bridge.READ_FUNCTIONS and len(pdu) >= 5:
            register_count = struct.unpack(">H", pdu[3:5])[0]
            expected_byte_count = int(register_count) * 2

        try:
            response = await self._read_rtu_response(
                int(unit),
                int(function),
                expected_byte_count=expected_byte_count,
                reader=reader,
            )
        except (asyncio.TimeoutError, asyncio.IncompleteReadError, ConnectionError, ValueError):
            self._check_rtu_pair(reader, writer, "durante a leitura")
            raise
        self._check_rtu_pair(reader, writer, "antes de entregar a resposta")
        return response

    def snapshot(self):
        return {
            **super().snapshot(),
            "rtuTimeoutSeconds": self.rtu_timeout,
            "rtuQuietSeconds": self.rtu_quiet,
            "rtuSessionDirty": self._rtu_dirty,
            "rtuBlockedUnits": sorted(self._rtu_stale),
            "rtuDiscardedFrames": self.rtu_discarded_frames,
            "rtuStaleFrames": self.rtu_stale_frames,
            "rtuDrainedBytes": self.rtu_drained_bytes,
            "rtuLivenessProbes": self.rtu_liveness_probes,
            "rtuProbeExpired": self.rtu_probe_expired,
            "rtuLastProbeExpired": self.rtu_last_probe_expired,
            "rtuSessionReopens": self.rtu_session_reopens,
            "rtuBlockedWithoutProbe": self.rtu_blocked_without_probe,
            "rtuCorrelationResets": self.rtu_correlation_resets,
            "rtuPendingWriteCloses": self.rtu_pending_write_closes,
        }

    async def ig200_command(self, unit, action, password=None):
        raise PermissionError(
            "controle IG200 bloqueado no reverse TCP RTU; caminho Rapid disponível somente para FC03/FC04"
        )

    async def _privileged_rtu_request_locked(self, unit: int, pdu: bytes, label: str) -> bytes:
        """RCG-07 B2/N06: etapa de comando RTU (ICNT/IG4 LAB) DENTRO da barreira A01.

        Mesmo par reader/writer do envio à resposta; drenagem até silêncio em sessão suja;
        Unit bloqueado (timeout anterior, de leitura Rapid ou de comando) = recusa antes de
        enviar; resposta com CRC, Unit/FC e forma exata da requisição (eco FC06/FC16 com o
        mesmo endereço). Qualquer ambiguidade = falha fechada: leitura expirada bloqueia o Unit
        (classe antiga), escrita expirada ou frame inesperado do mesmo Unit encerram a sessão.
        """
        if not pdu or pdu[0] not in {3, 6, 16}:
            function = pdu[0] if pdu else 0
            raise PermissionError(f"FC{function:02d} não permitida no {label}")
        reader = self.remote_reader
        writer = self.remote_writer
        if reader is None or writer is None or writer.is_closing():
            raise ConnectionError("modem desconectado")
        unit = int(unit)
        function = int(pdu[0])
        is_write = function not in bridge.READ_FUNCTIONS
        try:
            await self._close_if_pending_write(reader, writer, label)
            self._rtu_session_state()
            if self._rtu_dirty or len(getattr(reader, "_buffer", b"") or b""):
                await self._drain_rtu_until_quiet(reader, writer)
                self._check_rtu_pair(reader, writer, "após a drenagem")
                self._rtu_dirty = False
            if unit in self._rtu_stale:
                self.rtu_blocked_without_probe += 1
                raise RtuUnitBlocked(
                    f"Unit {unit} bloqueado (resposta antiga possível); {label} recusado sem envio"
                )
            self._check_rtu_pair(reader, writer, "antes do envio")
            frame = _rtu_frame(unit, pdu)
            if is_write:
                # Marcado ANTES do envio: timeout, cancelamento ou erro deixam a sessão suja.
                self._rtu_pending_write_reader = reader
            writer.write(frame)
            await bridge.drain_with_deadline(writer, f"porta {self.remote_port} {label}")
            self.bytes_tx += len(frame)
            self.last_tx_at = int(time.time())
            self._check_rtu_pair(reader, writer, "após o envio")
            expected = bridge.expected_response_size(pdu)
            deadline = asyncio.get_running_loop().time() + self.rtu_timeout
            while True:
                try:
                    rx_unit, rx_function, byte_count, rx_frame = await self._read_rtu_frame(
                        reader, deadline, allow_echo=True
                    )
                except ValueError as exc:
                    # Q01 rev.24: função desconhecida/CRC/byte count = enquadramento perdido.
                    self._check_rtu_pair(reader, writer, "durante a leitura")
                    await self.clear_remote(only_writer=writer)
                    raise RtuCorrelationLost(f"{label}: {exc}; sessão encerrada") from exc
                except asyncio.CancelledError:
                    # Cancelamento externo (ex.: wait_for do executor): leitura vira classe antiga;
                    # escrita fica pendente (fechamento antes do próximo envio).
                    if not is_write and expected is not None:
                        self._mark_rtu_stale(reader, unit, function, expected - 2)
                    raise
                except bridge.SocketSessionLost:
                    # FAB-0102: socket morto não é "sem resposta": encerra esta sessão já.
                    self._check_rtu_pair(reader, writer, "durante a leitura")
                    await self.clear_remote(only_writer=writer)
                    raise
                except asyncio.TimeoutError:
                    self._check_rtu_pair(reader, writer, "durante a leitura")
                    if function in bridge.READ_FUNCTIONS and expected is not None:
                        self._mark_rtu_stale(reader, unit, function, expected - 2)
                    else:
                        # Eco de escrita pode chegar depois: sessão encerrada (nova sessão drena).
                        await self.clear_remote(only_writer=writer)
                    raise
                self._check_rtu_pair(reader, writer, "durante a leitura")
                if rx_unit != unit:
                    self._log_discarded_rtu(rx_unit, rx_function, byte_count, "outro Unit")
                    continue
                response = rx_frame[1:-2]
                try:
                    bridge.validate_response_shape(pdu, response)
                except ValueError as exc:
                    # Mesmo Unit com função/forma de outra requisição: não há como correlacionar.
                    self._log_discarded_rtu(rx_unit, rx_function, byte_count, "forma divergente")
                    await self.clear_remote(only_writer=writer)
                    raise RtuCorrelationLost(f"{label}: {exc}; sessão encerrada") from exc
                self._check_rtu_pair(reader, writer, "antes de entregar a resposta")
                if is_write and self._rtu_pending_write_reader is reader:
                    self._rtu_pending_write_reader = None  # eco idêntico ao pedido recebido
                return response
        except (
            RtuSessionChanged, RtuUnitBlocked, RtuCorrelationLost, asyncio.TimeoutError,
            bridge.SocketSessionLost,  # FAB-0102: sessão já encerrada aqui; não é "troca de par"
        ):
            raise
        except Exception as exc:
            if self.remote_reader is not reader or self.remote_writer is not writer:
                raise RtuSessionChanged(
                    f"durante {label} ({type(exc).__name__} no par antigo)"
                ) from exc
            raise

    async def _icnt_privileged_request_locked(self, unit: int, pdu: bytes) -> bytes:
        return await self._privileged_rtu_request_locked(unit, pdu, "executor InteliCompact NT")

    async def _ig4_lab_request_locked(self, unit: int, pdu: bytes) -> bytes:
        return await self._privileged_rtu_request_locked(unit, pdu, "socket IG4 LAB")

    async def _ig4_lab_read_locked(self, unit: int, address: int, count: int = 1) -> list[int]:
        response = await self._ig4_lab_request_locked(unit, bridge.read_holding_pdu(address, count))
        return bridge.parse_registers(response, count)

    async def _ig4_lab_snapshot_locked(self, unit: int) -> dict[str, int]:
        return {
            "mode": (await self._ig4_lab_read_locked(unit, IG4_MODE_ADDRESS))[0],
            "engine": (await self._ig4_lab_read_locked(unit, IG4_ENGINE_ADDRESS))[0],
            "breaker": (await self._ig4_lab_read_locked(unit, IG4_BREAKER_ADDRESS))[0],
            "timer": (await self._ig4_lab_read_locked(unit, IG4_TIMER_ADDRESS))[0],
            "rpm": (await self._ig4_lab_read_locked(unit, IG4_RPM_ADDRESS))[0],
            "battery_raw": (await self._ig4_lab_read_locked(unit, IG4_BATTERY_ADDRESS))[0],
            "log_bout_1": (await self._ig4_lab_read_locked(unit, IG4_LOG_BOUT_1_ADDRESS))[0],
        }

    @staticmethod
    def _require_ig4_lab_start_state(state: dict[str, int]) -> None:
        failures = []
        if state["mode"] != IG4_MODE_MAN:
            failures.append(f"mode={state['mode']} (esperado MAN=1)")
        if state["engine"] != IG4_ENGINE_READY:
            failures.append(f"engine={state['engine']} (esperado Ready=1)")
        if state["breaker"] != IG4_BREAKERS_OFF:
            failures.append(f"breaker={state['breaker']} (esperado BrksOff=1)")
        if state["rpm"] != 0:
            failures.append(f"rpm={state['rpm']} (esperado 0)")
        if state["log_bout_1"] & IG4_ALARM_MASK:
            failures.append(f"LogBout1=0x{state['log_bout_1']:04X} indica Alarm ativo")
        if failures:
            raise PermissionError("START LAB recusado: " + "; ".join(failures))

    async def ig4_lab_start(self, unit: int) -> dict:
        """START único do IG4 LAB, isolado do caminho Modbus usado pelo Rapid.

        A trava de comando por Unit cobre validação, escrita e feedback; o remote_lock
        (enlace compartilhado com o Rapid) só é segurado em cada leitura (RCG-06 M01).
        """
        lock = self.command_locks.setdefault(int(unit), asyncio.Lock())
        if lock.locked():
            raise PermissionError("comando já em andamento para esta controladora")
        async with lock:
            return await self._ig4_lab_start_exclusive(unit)

    async def _ig4_lab_start_exclusive(self, unit: int) -> dict:
        async with self.remote_lock:
            before = await self._ig4_lab_snapshot_locked(unit)
            self._require_ig4_lab_start_state(before)
            await asyncio.sleep(0.15)
            immediate = await self._ig4_lab_snapshot_locked(unit)
            self._require_ig4_lab_start_state(immediate)

            critical = ("mode", "engine", "breaker", "rpm", "log_bout_1")
            if any(before[key] != immediate[key] for key in critical):
                raise PermissionError(
                    f"START LAB recusado: estado crítico mudou entre validações; before={before}; immediate={immediate}"
                )

            # Q01 rev.40/41: 1ª escrita de efeito. Parada em curso já respondeu "não enviado" ->
            # recusa aqui (nada escrito); senão marca escrito (parada responde indeterminate).
            bridge.mark_control_write()
            trace = _ig4_lab_trace.get()
            if trace is not None:
                trace["written"] = True
            arg_response = await self._ig4_lab_request_locked(
                unit,
                bridge.write_multiple_u32_pdu(IG4_COMMAND_ARGUMENT_ADDRESS, IG4_START_ARGUMENT),
            )
            bridge.ensure_write_ok(arg_response, 16)
            if len(arg_response) != 5:
                raise ValueError(f"eco FC16 inválido: {arg_response.hex()}")
            _, arg_address, arg_count = struct.unpack(">BHH", arg_response)
            if arg_address != IG4_COMMAND_ARGUMENT_ADDRESS or arg_count != 2:
                raise ValueError(f"eco FC16 inválido: address={arg_address} count={arg_count}")

            await asyncio.sleep(0.10)
            cmd_response = await self._ig4_lab_request_locked(
                unit,
                bridge.write_single_pdu(IG4_COMMAND_CODE_ADDRESS, IG4_COMMAND_CODE),
            )
            bridge.ensure_write_ok(cmd_response, 6)
            if len(cmd_response) != 5:
                raise ValueError(f"eco FC06 inválido: {cmd_response.hex()}")
            _, cmd_address, cmd_value = struct.unpack(">BHH", cmd_response)
            if cmd_address != IG4_COMMAND_CODE_ADDRESS or cmd_value != IG4_COMMAND_CODE:
                raise ValueError(f"eco FC06 inválido: address={cmd_address} value=0x{cmd_value:04X}")

            await asyncio.sleep(0.35)
            regs = await self._ig4_lab_read_locked(unit, IG4_COMMAND_ARGUMENT_ADDRESS, 2)
            return_value = (regs[0] << 16) | regs[1]
            accepted = return_value == IG4_EXPECTED_START_RETURN

            if not accepted:
                if return_value == 0x00000001:
                    reason = "controlador recusou: argumento inválido"
                elif return_value == 0x00000002:
                    reason = "controlador recusou o comando (modo, acesso ou intertravamento)"
                else:
                    reason = f"retorno inesperado 0x{return_value:08X}"
                return {
                    "ok": False,
                    "accepted": False,
                    "action": "start",
                    "reason": reason,
                    "return_value": f"0x{return_value:08X}",
                    "state_before": before,
                }

        # Comando aceito: o feedback é lido fora da trava do enlace (RCG-06 M01).
        samples = []
        motion_observed = False
        running_confirmed = False
        deadline = asyncio.get_running_loop().time() + 6.0
        while asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.5)  # RCG-06 M01: sem remote_lock no sleep (Rapid segue lendo)
            try:
                async with self.remote_lock:
                    state = await self._ig4_lab_snapshot_locked(unit)
            except Exception as exc:  # RCG-06 M01: falha de leitura não vira "START falhou"
                samples.append({"error": f"{type(exc).__name__}: {exc}"})
                continue
            samples.append({"engine": state["engine"], "timer": state["timer"], "rpm": state["rpm"]})
            motion_observed = motion_observed or state["rpm"] > 0 or state["engine"] in {3, 4, 5, 6, 7, 8}
            running_confirmed = running_confirmed or (
                state["rpm"] > 0 and state["engine"] in IG4_RUNNING_STATES
            )
            if running_confirmed or state["engine"] in {2, 11, 12}:
                break

        reason = (
            "START LAB aceito; Running/RPM observado"
            if running_confirmed
            else "START LAB aceito; partida ainda não confirmada por Running/RPM"
        )
        return {
            "ok": True,
            "accepted": True,
            "action": "start",
            "reason": reason,
            "return_value": f"0x{return_value:08X}",
            "state_before": before,
            "motion_observed": motion_observed,
            "running_confirmed": running_confirmed,
            "samples": samples,
        }


IG4_LAB_JOURNAL_EXECUTOR = "comap_privileged"  # mesma identidade física/leitura de RPM do IG4
_ig4_lab_trace: contextvars.ContextVar = contextvars.ContextVar("rc_ig4_lab_trace", default=None)


async def handle_ig4_lab_control(reader, writer):
    response = {"ok": False, "accepted": False, "error": "requisição inválida", "action": "start"}
    generator = None
    try:
        raw = await asyncio.wait_for(reader.readline(), 5)
        if not raw or len(raw) > 4096:
            raise ValueError("requisição vazia ou grande demais")
        req = json.loads(raw.decode("utf-8"))
        if not ig4_lab.enabled():
            raise PermissionError("controle IG4 LAB desabilitado")
        if req.get("confirm") != ig4_lab.CONFIRMATION:
            raise PermissionError("confirmação explícita IG4 LAB ausente")
        if str(req.get("action") or "").strip().lower() != "start":
            raise PermissionError("socket IG4 LAB aceita somente START")

        generator, port, unit = await asyncio.to_thread(
            resolve_ig4_lab_bound_device,
            req.get("generator_id"),
            req.get("device"),
        )
        port_bridge = bridge.bridges.get(port)
        if not isinstance(port_bridge, HardenedRtuBridgePort):
            raise ConnectionError(f"ponte RTU da porta {port} não está ativa")
        if port_bridge.remote_writer is None or port_bridge.remote_writer.is_closing():
            raise ConnectionError(f"modem da porta {port} está desconectado")

        # Q01 rev.41: o IG4 LAB usa o MESMO diário de comandos do socket principal (mesma trava
        # por gerador, mesma identidade física do IG4 e "sent" reservado antes da escrita):
        # resultado indeterminado/expirado bloqueia novo START por qualquer caminho.
        generator_id = str(generator["id"])
        identity = bridge.command_identity(IG4_LAB_JOURNAL_EXECUTOR, generator, port, unit)
        lock = bridge._generator_command_locks.setdefault(generator_id, asyncio.Lock())
        if lock.locked():
            raise PermissionError("comando já em andamento para este gerador")
        base = {"device": int(req.get("device") or 0), "generator": generator.get("tag"),
                "port": port, "unit": unit, "lab": True, "action": "start"}
        async with lock:
            block = await bridge.resolve_resend_block(
                generator_id, identity, IG4_LAB_JOURNAL_EXECUTOR, generator, port_bridge, unit
            )
            if block is not None:
                response = {**base, "ok": False, "accepted": False, "state": "rejected",
                            "written": False, "resendBlocked": block["stateRead"] is None,
                            "stateRead": block["stateRead"], "error": block["reason"]}
                return
            if not bridge._reserve_command_intent(generator_id, "start", identity):
                raise PermissionError("intenção do comando não pôde ser persistida; nada foi enviado")
            trace = {"written": False}
            token = _ig4_lab_trace.set(trace)
            try:
                result = await port_bridge.ig4_lab_start(unit)
            except Exception as exc:
                written = bool(trace["written"])
                state = "indeterminate" if written else "rejected"
                blocked = bridge._record_command_outcome(generator_id, "start", state, written, identity)
                response = {**base, "ok": False, "accepted": False, "state": state, "written": written,
                            "resendBlocked": blocked,
                            "error": (f"resultado indeterminado após a escrita ({exc}); não reenvie: "
                                      "aguarde a leitura de estado") if written else str(exc)}
                bridge.log(f"controle IG4 LAB START {state}: {exc}")
                try:  # B3: falha ao gravar o evento não muda o desfecho
                    await bridge.persist_priority(
                        db.add_event, generator_id, "ERROR", f"Controle IG4 LAB START [{state}]: {exc}"
                    )
                except Exception as persist_exc:
                    bridge.log(f"ALERTA: IG4 LAB {state} mantido; evento não gravado: {persist_exc}")
                return
            finally:
                _ig4_lab_trace.reset(token)
            written = bool(trace["written"])
            if result.get("accepted") is True:
                state = "confirmed" if result.get("running_confirmed") else "expired"
            else:
                state = "rejected"  # recusa explícita do controlador (retorno lido)
            blocked = bridge._record_command_outcome(generator_id, "start", state, written, identity)
        response = {**result, **base, "state": state, "written": written, "resendBlocked": blocked}
        level = "WARN" if result.get("accepted") else "ERROR"
        try:  # B3 (rev.34): depois do envio, falha ao gravar o evento nunca troca o desfecho
            await bridge.persist_priority(
                db.add_event,
                generator["id"],
                level,
                f"Controle IG4 LAB START [{state}]: "
                f"{result.get('reason', '')}; retorno={result.get('return_value', '-')}; "
                f"running_confirmed={result.get('running_confirmed', False)}",
            )
            response["eventPersisted"] = True
        except Exception as persist_exc:
            response["eventPersisted"] = False
            bridge.log(f"ALERTA: IG4 LAB {state} mantido; evento não gravado: {persist_exc}")
        bridge.log(
            f"controle IG4 LAB START: gerador={generator.get('tag')} unit={unit} "
            f"aceito={result.get('accepted')} running={result.get('running_confirmed')}"
        )
    except Exception as exc:
        # Só falhas ANTES da reserva/escrita chegam aqui: nada foi escrito.
        response = {"ok": False, "accepted": False, "error": str(exc), "action": "start", "lab": True,
                    "state": "rejected", "written": False,
                    "resendBlocked": isinstance(exc, bridge.CommandStateUnreadable)}
        if generator:
            try:
                await bridge.persist_priority(
                    db.add_event, generator["id"], "ERROR", f"Controle IG4 LAB START falhou: {exc}"
                )
            except Exception:
                pass
        bridge.log(f"controle IG4 LAB recusado/falhou: {exc}")
    finally:
        try:
            if not bridge.control_reply_taken():
                writer.write((json.dumps(response, ensure_ascii=False) + "\n").encode("utf-8"))
                await bridge.drain_with_deadline(writer, "socket IG4 LAB")
        except Exception:
            pass
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


async def start_ig4_lab_control_server():
    global ig4_lab_control_server
    socket_path = ig4_lab.control_socket_path()
    try:
        socket_path.unlink(missing_ok=True)
    except Exception:
        pass
    if not ig4_lab.enabled():
        bridge.log("socket IG4 LAB desabilitado")
        return
    if not ig4_lab.allowlist():
        raise RuntimeError("RC_ENABLE_IG4_LAB_CONTROL=1 exige RC_IG4_LAB_ALLOWLIST")
    socket_path.parent.mkdir(parents=True, exist_ok=True)
    ig4_lab_control_server = await asyncio.start_unix_server(
        bridge.tracked_control_handler("ig4-lab", handle_ig4_lab_control), path=str(socket_path)
    )
    os.chmod(socket_path, 0o660)
    bridge.log(f"socket IG4 LAB ATIVO em {socket_path}; somente START e somente allowlist")


async def stop_ig4_lab_control_server():
    global ig4_lab_control_server
    if ig4_lab_control_server:
        server, ig4_lab_control_server = ig4_lab_control_server, None
        await bridge.stop_control_listener(server, "ig4-lab")  # I4: com prazo
    try:
        ig4_lab.control_socket_path().unlink(missing_ok=True)
    except Exception:
        pass


status_stats = {
    "writes": 0, "errors": 0, "lastWriteMs": None, "lastWrittenAt": None, "lastError": None,
    "generatorErrors": 0, "portErrors": 0, "planErrors": 0, "lastPlanError": None,
}


def _status_generators(enabled: list[dict]) -> dict[int, list[dict]]:
    """Dados de gerador do status (packs/framing): calculados fora do loop, junto do plano."""
    # L02/N15 (RCG-07 Setor 4.6): o erro de UM gerador (pack inválido, cadastro torto) fica na
    # linha dele; o status das demais portas/geradores continua sendo publicado.
    by_port: dict[int, list[dict]] = {}
    for generator in enabled:
        try:
            port = int(generator.get("listen_port") or 0)
        except (TypeError, ValueError):
            port = 0
        entry = {
            "generatorId": generator.get("id"),
            "tag": generator.get("tag") or generator.get("id"),
            "unit": 1,
            "rapidDeviceNum": generator.get("rapid_device_num"),
            "transport": generator.get("transport"),
            "remoteFraming": None,
        }
        try:
            if not 1 <= port <= 65535:
                entry["configuredListenPort"] = str(generator.get("listen_port"))
                raise ValueError(f"listen_port inválido: {generator.get('listen_port')!r}")
            entry["unit"] = int(generator.get("modbus_unit") or 1)
            entry["remoteFraming"] = _remote_framing_for_generator(generator)
        except Exception as exc:
            entry["statusError"] = f"{type(exc).__name__}: {exc}"
            status_stats["generatorErrors"] = status_stats.get("generatorErrors", 0) + 1
        by_port.setdefault(port, []).append(entry)
    return by_port


def _admission_status(port: int, item) -> dict:
    try:
        return item.snapshot()
    except Exception as exc:
        # Q01 rev.38: snapshot quebrado de UMA porta de admissão não derruba o status inteiro.
        status_stats["portErrors"] = status_stats.get("portErrors", 0) + 1
        return {"port": port, "statusError": f"{type(exc).__name__}: {exc}"}


def _port_status(port: int, item, by_port: dict[int, list[dict]]) -> dict:
    generators = sorted(by_port.get(port, []), key=lambda x: (x["unit"], str(x["tag"])))
    try:
        extra = {}
        if hasattr(item, "metrics_snapshot"):
            metrics, units = item.metrics_snapshot(generators)
            extra = {"metrics": metrics, "units": units}
        return {
            **item.snapshot(),
            **extra,
            "peerAllowlistEnabled": bool(getattr(item, "allowed_networks", [])),
            "peerAllowlistSource": getattr(item, "allowlist_source", "none"),
            "peerAllowedCidrs": [str(network) for network in getattr(item, "allowed_networks", [])],
            "generators": generators,
        }
    except Exception as exc:
        # L02: uma porta com snapshot quebrado não derruba o status das outras.
        status_stats["portErrors"] = status_stats.get("portErrors", 0) + 1
        return {"remotePort": port, "statusError": f"{type(exc).__name__}: {exc}", "generators": generators}


def _write_status_file(payload: dict) -> None:
    STATUS_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATUS_FILE.with_name(f".{STATUS_FILE.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.chmod(tmp, 0o640)
    os.replace(tmp, STATUS_FILE)


def write_status(enabled: list[dict]) -> None:
    """Compatibilidade (síncrono): monta e grava no próprio chamador."""
    _write_status_file(_status_payload(_status_generators(enabled)))


async def publish_status(by_port: dict[int, list[dict]]) -> None:
    """Snapshot no loop (barato); serialização + gravação numa thread. Falha não interrompe a
    passada: fica em status_stats (degradação visível) e é logada."""
    started = time.monotonic()
    try:
        payload = _status_payload(by_port)
        await asyncio.to_thread(_write_status_file, payload)
    except Exception as exc:
        status_stats["errors"] += 1
        status_stats["lastError"] = f"{type(exc).__name__}: {exc}"
        bridge.log(f"falha ao publicar status da bridge: {exc}")
        return
    status_stats["writes"] += 1
    status_stats["lastWriteMs"] = round((time.monotonic() - started) * 1000, 1)
    status_write_window.add(status_stats["lastWriteMs"])
    status_stats["lastWrittenAt"] = int(time.time())


def _status_payload(by_port: dict[int, list[dict]]) -> dict:
    payload = {
        "metricsVersion": METRICS_VERSION,
        "instance": (os.environ.get("RC_BRIDGE_INSTANCE") or "").strip() or None,
        "updatedAt": int(time.time()),
        "pid": os.getpid(),
        "process": process_metrics(),
        "security": {
            "peerAllowlistEnabled": bool(REMOTE_ALLOWED_NETWORKS),
            "peerAllowlistRequired": REQUIRE_ALLOWLIST,
            "connectRateLimitPerMinute": CONNECT_RATE_LIMIT,
            "activePeerProtectionSeconds": REPLACE_ACTIVE_AFTER,
            "ig4LabControlEnabled": ig4_lab.enabled(),
            "ig4LabAllowlistConfigured": bool(ig4_lab.allowlist()),
            "ig4ProdControlEnabled": ig4_prod.enabled(),
            "ig4ProdAllowlist": sorted(ig4_prod.allowlist()),
        },
        "admissionLimits": {
            "configuredPorts": len(ADMISSION_PORTS),
            "maxPorts": ADMISSION_MAX_PORTS,
            "waitingTotal": admission_waiting_total,
            "maxTotalWaiting": admission_total_peer_cap(),
            "overload": dict(admission_overload),
            "fdSoftLimit": FD_SOFT_LIMIT,
        },
        "admissionPorts": [
            _admission_status(port, item) for port, item in sorted(admission_ports.items())
        ],
        "ports": [_port_status(port, item, by_port) for port, item in sorted(bridge.bridges.items())],
        # L02: gerador sem listener (pack inválido, framing misto, allowlist) continua visível.
        "unlistenedGenerators": [
            {**entry, "listenPort": port}
            for port, entries in sorted(by_port.items())
            if port not in bridge.bridges
            for entry in entries
        ],
        "persistence": bridge.persistence.snapshot(),
        "statusPublisher": dict(status_stats),
    }
    return payload


_port_start_failures: dict[tuple[str, int], str] = {}


async def _start_isolated(kind: str, port: int, factory):
    """Abre um listener sem deixar a falha de uma porta derrubar as demais (RCG-06 A06).

    Retorna o item iniciado ou None. A falha é logada na primeira vez e quando muda;
    a porta é tentada de novo a cada ciclo de reconciliação.
    """
    key = (kind, int(port))
    item = None
    try:
        item = factory(port)
        await item.start()
    except Exception as exc:
        message = f"{type(exc).__name__}: {exc}"
        if _port_start_failures.get(key) != message:
            bridge.log(f"porta {port}: falha ao abrir {kind}; porta ignorada até o próximo ciclo: {message}")
        _port_start_failures[key] = message
        if item is not None:
            await _stop_isolated(item, f"porta {port} ({kind} parcial)")
        return None
    if _port_start_failures.pop(key, None) is not None:
        bridge.log(f"porta {port}: {kind} recuperada após falha anterior")
    return item


async def _stop_isolated(item, label: str) -> None:
    try:
        await item.stop()
    except Exception as exc:
        bridge.log(f"{label}: falha ao encerrar; seguindo: {type(exc).__name__}: {exc}")


def prune_all_attempts(now: float | None = None) -> int:
    """Manutenção periódica (Q01 rev.32): expira _attempts de todas as portas, com ou sem tráfego."""
    now = time.monotonic() if now is None else now
    removed = 0
    for item in list(bridge.bridges.values()) + list(admission_ports.values()):
        attempts = getattr(item, "_attempts", None)
        if attempts is None:
            continue
        removed += bridge.prune_attempts(attempts, now)
        item._attempts_pruned_at = now
    return removed


async def reconcile_reverse_tcp(*, first_pass_done: bool = False):
    while True:
        if first_pass_done:
            first_pass_done = False
        else:
            try:
                await reconcile_once()
            except Exception as exc:  # RCG-06 A06: uma passada ruim não derruba a bridge
                bridge.log(f"reconciliação falhou; nova tentativa no próximo ciclo: {type(exc).__name__}: {exc}")
                # L02: o status não congela. Publica as portas vivas com a última lista de geradores
                # conhecida e a degradação visível (statusPublisher.planErrors/lastPlanError).
                status_stats["planErrors"] = status_stats.get("planErrors", 0) + 1
                status_stats["lastPlanError"] = f"{type(exc).__name__}: {exc}"
                try:
                    await publish_status(_last_status_generators)
                except Exception as publish_exc:
                    bridge.log(f"status após falha da reconciliação não publicado: {publish_exc}")
            else:
                await sd_report_degraded_async()
        try:
            prune_all_attempts()  # manutenção a cada passada, independente de tráfego
        except Exception as exc:
            bridge.log(f"poda de tentativas falhou: {type(exc).__name__}: {exc}")
        await asyncio.sleep(bridge.RECONCILE_SECONDS)


# RCG-07 FAB-0091(d) (contrato com E02, unit Type=notify, NotifyAccess=main, WatchdogSec=30):
# protocolo sd_notify por datagrama AF_UNIX em $NOTIFY_SOCKET (caminho ou @abstrato), sem
# dependência nova. READY=1 depois de abertos o socket de controle, o socket IG4 LAB e os listeners
# da 1ª reconciliação; WATCHDOG=1 enviado por uma task DO PRÓPRIO event loop (loop congelado =
# sem pings = systemd reinicia); STOPPING=1 no encerramento. Sem NOTIFY_SOCKET: nada é enviado.
SD_WATCHDOG_MAX_INTERVAL_SECONDS = 10.0
sd_notify_stats = {
    "sent": 0, "errors": 0, "watchdogPings": 0, "ready": False,
    "readyBlocked": None, "degradedPorts": [], "degradedAlerts": 0,
}


def sd_configured_ports() -> set[int]:
    """Portas que a configuração pede: reverse TCP habilitado + portas de admissão."""
    ports = set(ADMISSION_PORTS)
    for g in db.list_generators():
        try:
            port = int(g.get("listen_port") or 0)
        except (TypeError, ValueError):
            continue
        if g.get("enabled") and g.get("transport") == "reverse_tcp" and 1 <= port <= 65535:
            ports.add(port)
    return ports


def sd_active_ports() -> set[int]:
    return set(bridge.bridges) | set(admission_ports)


def sd_readiness(first_pass_ok: bool, configured: set[int] | None = None) -> tuple[bool, str, list[int]]:
    """Decisão M01 (Q01 rev.17), preservando o isolamento por porta do A06:
    (a) 1ª reconciliação falhou -> sem READY (systemd reinicia por TimeoutStartSec);
    (b) portas configuradas > 0 e 0 listeners ativos -> sem READY;
    (c) parte das portas sem listener -> READY + STATUS=degraded:<portas> + alerta/métrica.
    """
    if not first_pass_ok:
        return False, "reconciliação inicial falhou", []
    if configured is None:  # chamadores do loop passam as portas lidas numa thread (Setor 4.4)
        configured = sd_configured_ports()
    active = sd_active_ports() & configured
    missing = sorted(configured - active)
    if configured and not active:
        return False, f"{len(configured)} porta(s) configurada(s) e 0 listeners ativos", missing
    if missing:
        return True, "degraded:" + ",".join(str(p) for p in missing), missing
    return True, f"bridge pronta: {len(active)} porta(s)", []


def _sd_set_degraded(missing: list[int]) -> bool:
    changed = missing != sd_notify_stats["degradedPorts"]
    sd_notify_stats["degradedPorts"] = list(missing)
    if changed and missing:
        sd_notify_stats["degradedAlerts"] += 1
        bridge.log(f"ALERTA bridge degradada: portas sem listener {missing}")
    return changed


async def sd_report_degraded_async() -> None:
    """Versão do loop: a leitura do banco (portas configuradas) vai para uma thread (H08)."""
    if not sd_notify_stats["ready"]:
        return
    try:
        configured = await asyncio.to_thread(sd_configured_ports)
    except Exception as exc:
        bridge.log(f"verificação de portas degradadas falhou: {type(exc).__name__}: {exc}")
        return
    sd_report_degraded(configured)


def sd_report_degraded(configured: set[int] | None = None) -> None:
    """Após o READY: atualiza STATUS quando o conjunto de portas degradadas muda."""
    if not sd_notify_stats["ready"]:
        return
    try:
        ok, status, missing = sd_readiness(True, configured)
    except Exception as exc:
        bridge.log(f"verificação de portas degradadas falhou: {type(exc).__name__}: {exc}")
        return
    if _sd_set_degraded(missing):
        sd_notify(f"STATUS={status}")


def _sd_notify_address(raw: str | None):
    raw = str(raw or "")
    if raw.startswith("@"):
        return "\0" + raw[1:]
    if raw.startswith("/"):
        return raw
    return None


def sd_notify(message: str) -> bool:
    address = _sd_notify_address(os.environ.get("NOTIFY_SOCKET"))
    if address is None or not hasattr(socket, "AF_UNIX"):
        return False
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.setblocking(False)  # nunca bloqueia o event loop
            sock.connect(address)
            sock.send(message.encode("utf-8"))
        sd_notify_stats["sent"] += 1
        return True
    except OSError as exc:
        sd_notify_stats["errors"] += 1
        bridge.log(f"sd_notify falhou ({message.split('=')[0]}): {type(exc).__name__}: {exc}")
        return False


def sd_watchdog_interval() -> float | None:
    """Intervalo dos pings: min(WATCHDOG_USEC/3, 10 s). None se o watchdog não é deste processo."""
    if _sd_notify_address(os.environ.get("NOTIFY_SOCKET")) is None:
        return None
    pid = os.environ.get("WATCHDOG_PID")
    if pid and pid.strip() != str(os.getpid()):
        return None
    try:
        usec = int(os.environ.get("WATCHDOG_USEC") or 0)
    except ValueError:
        usec = 0
    if usec <= 0:
        return SD_WATCHDOG_MAX_INTERVAL_SECONDS
    return max(0.5, min(usec / 3_000_000, SD_WATCHDOG_MAX_INTERVAL_SECONDS))


async def sd_watchdog_loop(interval: float) -> None:
    while True:
        if sd_notify("WATCHDOG=1"):
            sd_notify_stats["watchdogPings"] += 1
        await asyncio.sleep(interval)


def _listen_port(generator: dict) -> int:
    try:
        return int(generator.get("listen_port") or 0)
    except (TypeError, ValueError):
        return 0  # cadastro torto: fica fora do plano, sem derrubar a passada (L02)


_last_status_generators: dict[int, list[dict]] = {}


def _plan_reverse_tcp() -> tuple[list[dict], dict[int, str], dict[int, list[dict]]]:
    """Banco, bindings e packs — roda numa thread (Setor 4.4: nada disso no event loop)."""
    reverse = [g for g in db.list_generators() if g.get("enabled") and g.get("transport") == "reverse_tcp"]
    enabled = [g for g in reverse if 1 <= _listen_port(g) <= 65535]
    # Q01 rev.38: gerador com listen_port inválido fica fora do plano, mas NÃO some do status.
    invalid_port = [g for g in reverse if not 1 <= _listen_port(g) <= 65535]

    by_port: dict[int, list[dict]] = {}
    for generator in enabled:
        by_port.setdefault(int(generator["listen_port"]), []).append(generator)
    status_generators = _status_generators(enabled + invalid_port)

    wanted: dict[int, str] = {}
    for port, generators in sorted(by_port.items()):
        try:
            allowed_networks, allowlist_source = _networks_for_port(port)
        except Exception as exc:
            bridge.log(f"porta {port}: allowlist inválida; listener bloqueado: {exc}")
            continue
        if REQUIRE_ALLOWLIST and not allowed_networks:
            bridge.log(
                f"porta {port}: listener bloqueado; allowlist obrigatória "
                "(RC_RAPID_REQUIRE_ALLOWLIST=1 ou RC_ENVIRONMENT=production) "
                "e nenhuma allowlist global/por-porta foi configurada"
            )
            continue
        try:
            framings = {_remote_framing_for_generator(g) for g in generators}
        except Exception as exc:
            bridge.log(f"porta {port}: framing inválido; listener bloqueado: {exc}")
            continue
        if len(framings) != 1:
            labels = ", ".join(
                f"{g.get('tag') or g['id']}={_remote_framing_for_generator(g)}"
                for g in generators
            )
            bridge.log(f"porta {port}: framing misto no mesmo listener ({labels}); porta bloqueada")
            continue
        wanted[port] = next(iter(framings))
    return enabled, wanted, status_generators


async def reconcile_once():
    """Uma passada de reconciliação; contadores reloads/reloadErrors do contrato v1 (H09)."""
    try:
        await _reconcile_once_body()
    except Exception:
        reconcile_counters["reloadErrors"] += 1
        raise
    reconcile_counters["reloads"] += 1


async def _reconcile_once_body():
    global _last_status_generators
    enabled, wanted, status_generators = await asyncio.to_thread(_plan_reverse_tcp)
    _last_status_generators = status_generators

    claimed_ports = set(wanted)
    for port in sorted(claimed_ports):
        admission = admission_ports.pop(port, None)
        if admission is not None:
            await _stop_isolated(admission, f"porta {port} (admissão)")
            bridge.log(f"porta {port}: admissão encerrada; operação industrial assumirá a porta")

    for port, framing in wanted.items():
        current = bridge.bridges.get(port)
        if current is not None and getattr(current, "remote_framing", None) == framing:
            continue
        if current is not None:
            bridge.bridges.pop(port, None)
            await _stop_isolated(current, f"porta {port}")
            bridge.log(f"porta {port}: framing alterado; ponte anterior removida")

        factory = HardenedRtuBridgePort if framing == FRAMING_MODBUS_RTU else HardenedBridgePort
        item = await _start_isolated("ponte", port, factory)
        if item is None:
            continue
        bridge.bridges[port] = item
        reevaluate_admission_cap(f"ponte {port} aberta")
        bridge.log(f"porta {port}: framing remoto {framing}")

    for port in list(bridge.bridges):
        if port in wanted:
            continue
        item = bridge.bridges.pop(port)
        await _stop_isolated(item, f"porta {port}")
        bridge.log(f"porta {port}: ponte removida")
        reevaluate_admission_cap(f"ponte {port} fechada")

    global _admission_blocked_logged
    desired_admission = ADMISSION_PORTS - claimed_ports
    opened: list[int] = []
    blocked: list[int] = []
    for port in sorted(desired_admission):
        if port in admission_ports:
            continue
        allowed_networks, _ = _networks_for_port(port)
        if REQUIRE_ALLOWLIST and not allowed_networks:
            blocked.append(port)
            continue
        item = await _start_isolated("admissão", port, ModemAdmissionPort)
        if item is None:
            continue
        admission_ports[port] = item
        opened.append(port)
        reevaluate_admission_cap(f"listener {port} aberto")
    # Setor 4.9: com até milhares de portas, 1 linha agregada por passada; bloqueio só quando muda.
    if opened:
        bridge.log(f"admissão passiva de modem ativa em {len(opened)} porta(s): {compact_ports(opened)}")
    if set(blocked) != _admission_blocked_logged:
        if blocked:
            bridge.log(
                f"admissão bloqueada em {len(blocked)} porta(s) (allowlist obrigatória não "
                f"configurada): {compact_ports(blocked)}"
            )
        _admission_blocked_logged = set(blocked)

    for port in list(admission_ports):
        if port in desired_admission:
            continue
        item = admission_ports.pop(port)
        await _stop_isolated(item, f"porta {port} (admissão)")
        bridge.log(f"porta {port}: admissão removida")
        reevaluate_admission_cap(f"listener {port} fechado")

    await publish_status(status_generators)


async def main():
    validate_production_runtime()
    db.init_db()
    try:
        STATUS_FILE.unlink(missing_ok=True)
    except Exception:
        pass
    bridge.log(
        "iniciando ponte reverse TCP; caminho Rapid somente leitura FC03/FC04; "
        "framing remoto definido por Controller Pack; "
        f"allowlist_global={'ativa' if REMOTE_ALLOWED_NETWORKS else 'não configurada'}; "
        f"allowlists_por_porta={sorted(PORT_ALLOWED_NETWORKS)}; "
        f"portas_admissao={len(ADMISSION_PORTS)} [{compact_ports(ADMISSION_PORTS)}]; "
        f"teto_espera_global={admission_total_peer_cap(listeners=len(ADMISSION_PORTS))}; "
        f"limite_fds={FD_SOFT_LIMIT or 'N/D'}; "
        f"require_allowlist={'sim' if REQUIRE_ALLOWLIST else 'não'}; "
        f"IG4_LAB={'ativo' if ig4_lab.enabled() else 'desabilitado'}; "
        f"IG4_PROD={'ativo' if ig4_prod.enabled() else 'desabilitado'}"
    )
    fd_warning = admission_fd_warning(FD_SOFT_LIMIT, len(ADMISSION_PORTS))
    if fd_warning:
        bridge.log(fd_warning)
    await bridge.start_control_server()
    await start_ig4_lab_control_server()
    watchdog_task = None
    lag_probe = asyncio.create_task(loop_lag_probe(), name="loop-lag-probe")  # contrato v1 (H08)
    try:
        first_pass_ok = True
        try:
            await reconcile_once()  # 1ª passada: abre os listeners remotos/locais
        except Exception as exc:  # RCG-06 A06: segue; as próximas passadas tentam de novo
            first_pass_ok = False
            bridge.log(f"reconciliação inicial falhou; seguindo: {type(exc).__name__}: {exc}")
        try:
            configured = await asyncio.to_thread(sd_configured_ports) if first_pass_ok else None
            ready, status, missing = sd_readiness(first_pass_ok, configured)
        except Exception as exc:
            ready, status, missing = False, f"verificação de prontidão falhou: {exc}", []
        if ready:
            _sd_set_degraded(missing)
            sd_notify_stats["ready"] = sd_notify(f"READY=1\nSTATUS={status}")
            interval = sd_watchdog_interval()
            if interval is not None:
                watchdog_task = asyncio.create_task(sd_watchdog_loop(interval), name="sd-watchdog")
        else:
            # Sem READY nem WATCHDOG: sob systemd a unit é reiniciada por TimeoutStartSec.
            sd_notify_stats["readyBlocked"] = status
            bridge.log(f"ALERTA READY não enviado: {status}")
            sd_notify(f"STATUS=não pronta: {status}")
        await reconcile_reverse_tcp(first_pass_done=True)
    finally:
        sd_notify("STOPPING=1")
        lag_probe.cancel()
        if watchdog_task is not None:
            watchdog_task.cancel()
        # I4: os dois sockets de controle param juntos e com prazo; depois as portas.
        await asyncio.gather(
            stop_ig4_lab_control_server(), bridge.stop_control_server(), return_exceptions=True
        )
        await asyncio.gather(
            *(item.stop() for item in list(bridge.bridges.values())),
            *(item.stop() for item in list(admission_ports.values())),
            return_exceptions=True,
        )
        admission_ports.clear()
        try:
            STATUS_FILE.unlink(missing_ok=True)
        except Exception:
            pass


if __name__ == "__main__":
    asyncio.run(main())
