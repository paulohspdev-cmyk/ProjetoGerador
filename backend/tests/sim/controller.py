"""Simulador de controladora Modbus TCP e RTU multi-unit com injeção de falhas."""

from __future__ import annotations

import asyncio
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Callable

from .protocol import (
    READ_FUNCTIONS,
    alloc_global_epoch,
    build_exception_pdu,
    build_read_response_pdu,
    encode_mbap,
    encode_rtu,
    oracle_registers,
    parse_read_request_pdu,
)


@dataclass
class UnitFaultRule:
    """Regras de falha aplicáveis a um Unit específico em um barramento."""

    slow_ms: float = 0.0
    mute: bool = False
    delayed_ms: float = 0.0
    duplicate: bool = False
    fragment_bytes: int = 0
    fragment_delay_ms: float = 0.0
    concat_other_unit: int | None = None
    bad_crc: bool = False
    modbus_exception: int | None = None
    one_shot: bool = False
    # Se definido, sobrescreve o 1º registrador com um marcador (para provar zero-swap em resposta atrasada)
    override_first_reg: int | None = None


@dataclass
class BusStats:
    requests_received: int = 0
    responses_sent: int = 0
    faults_injected: int = 0
    muted_requests: int = 0
    bad_crc_sent: int = 0
    delayed_sent: int = 0
    duplicates_sent: int = 0
    fragmented_sent: int = 0
    concatenated_sent: int = 0
    exceptions_sent: int = 0


class ModbusBusSimulator:
    """Representa um barramento (1..N Units) atrás de um modem reverse TCP."""

    def __init__(
        self,
        remote_port: int,
        units: list[int],
        framing: str = "modbus_tcp",
        base_latency_ms: float = 2.0,
    ) -> None:
        if framing not in ("modbus_tcp", "modbus_rtu"):
            raise ValueError(f"framing inválido: {framing}")
        self.remote_port = int(remote_port)
        self.units = [int(u) for u in units]
        self.framing = framing
        self.base_latency_ms = float(base_latency_ms)
        self.unit_rules: dict[int, UnitFaultRule] = {}
        self.stats = BusStats()
        self._custom_hooks: dict[int, Callable[[int, bytes], UnitFaultRule | None]] = {}
        self._unit_epoch: dict[int, int] = {int(u): 0 for u in self.units}
        self._last_served_meta: dict[int, tuple[int, int, int, int]] = {}
        # Correlação 100% pelo fio: mapa (unit, fc, wire_address, count) -> req_epoch (janela de 64.000 endereços).
        # _unresolved_keys impede sobrescrever qualquer endereço ainda pendente/expirado sem fronteira TCP.
        self._wire_epoch_map: OrderedDict[tuple[int, int, int, int], int] = OrderedDict()
        self._unresolved_keys: set[tuple[int, int, int, int]] = set()
        self._max_wire_entries = 64_000
        self.session_generation: int = 0

    def bind_wire_request(self, unit: int, fc: int, address: int, count: int, epoch: int) -> None:
        """Associa a identidade no fio ``(unit, fc, address, count)`` à época alocada ao ENVIAR.

        Recusa sobrescrever uma chave ainda não resolvida (pendente ou expirada sem fronteira TCP).
        """
        key = (int(unit), int(fc), int(address), int(count))
        if key in self._unresolved_keys:
            raise RuntimeError(
                f"WIRE_KEY_STILL_UNRESOLVED: endereco {address} (unit={unit}, fc={fc}) ainda nao resolvido"
            )
        # Se o mapa atingiu o limite e a nova chave não está presente, evicta APENAS uma chave já RESOLVIDA.
        # Nunca remove, sobrescreve nem reinsere chave em _unresolved_keys!
        if key not in self._wire_epoch_map and len(self._wire_epoch_map) >= self._max_wire_entries:
            evict_key = next((k for k in self._wire_epoch_map if k not in self._unresolved_keys), None)
            if evict_key is None:
                raise RuntimeError(
                    f"WIRE_MAP_EXHAUSTED_UNRESOLVED: mapa cheio ({self._max_wire_entries}) "
                    "apenas com chaves pendentes/expiradas"
                )
            del self._wire_epoch_map[evict_key]
        self._wire_epoch_map[key] = int(epoch)
        self._wire_epoch_map.move_to_end(key)
        self._unresolved_keys.add(key)

    def mark_wire_request_resolved(self, unit: int, fc: int, address: int, count: int) -> None:
        """Libera um endereço após o cliente receber resposta válida ou resposta tardia daquele pedido."""
        key = (int(unit), int(fc), int(address), int(count))
        self._unresolved_keys.discard(key)

    def notify_tcp_session_boundary(self) -> int:
        """Registra uma fronteira física comprovada (fechamento/reabertura real da sessão TCP do modem)."""
        self.session_generation += 1
        self._unresolved_keys.clear()
        return self.session_generation

    def current_epoch(self, unit: int) -> int:
        """Retorna a última época 32-bit emitida pela controladora para ``unit``."""
        return int(self._unit_epoch.get(int(unit), 0))

    def last_served_meta(self, unit: int) -> tuple[int, int, int, int] | None:
        """Retorna ``(epoch, fc, address, count)`` do último pedido atendido para ``unit``."""
        return self._last_served_meta.get(int(unit))

    def _epoch_for_wire_request(self, unit: int, fc: int, address: int, count: int) -> int:
        """Deriva a época diretamente do pedido recebido no fio ``(unit, fc, address, count)``."""
        u = int(unit)
        key = (u, int(fc), int(address), int(count))
        epoch = self._wire_epoch_map.get(key)
        if epoch is None:
            epoch = alloc_global_epoch()
        self._unit_epoch[u] = epoch
        return epoch

    def set_fault(self, unit: int, rule: UnitFaultRule | None) -> None:
        if rule is None:
            self.unit_rules.pop(int(unit), None)
        else:
            self.unit_rules[int(unit)] = rule

    def clear_faults(self) -> None:
        self.unit_rules.clear()
        self._custom_hooks.clear()

    def _encode_frame(self, tid: int, unit: int, pdu: bytes, *, bad_crc: bool = False) -> bytes:
        if self.framing == "modbus_tcp":
            return encode_mbap(tid, unit, pdu)
        return encode_rtu(unit, pdu, bad_crc=bad_crc)

    async def handle_request(
        self,
        tid: int,
        unit: int,
        pdu: bytes,
        send_fn: Callable[[bytes], asyncio.Future | None],
    ) -> None:
        """Processa uma requisição Modbus e chama ``send_fn(bytes)`` conforme as falhas ativas."""
        self.stats.requests_received += 1
        unit = int(unit)

        if unit not in self.units:
            # Unit inexistente no barramento -> silêncio (timeout no barramento real)
            self.stats.muted_requests += 1
            return

        rule = self.unit_rules.get(unit)
        if rule is not None and rule.one_shot:
            self.unit_rules.pop(unit, None)

        if rule is not None and rule.mute:
            self.stats.faults_injected += 1
            self.stats.muted_requests += 1
            return

        # Deriva a época diretamente do pedido recebido no fio (antes do sleep de slow/delayed),
        # sem fila lateral: pedido perdido não consome nada; resposta tardia sempre carrega sua própria época.
        req_epoch: int | None = None
        if pdu and pdu[0] in READ_FUNCTIONS:
            try:
                req_fc_pre, addr_pre, count_pre = parse_read_request_pdu(pdu)
                if count_pre >= 2:
                    req_epoch = self._epoch_for_wire_request(unit, req_fc_pre, addr_pre, count_pre)
            except ValueError:
                req_epoch = None

        # Latência nominal ou lentidão injetada
        delay_ms = self.base_latency_ms
        if rule is not None and rule.slow_ms > 0:
            delay_ms = rule.slow_ms
            self.stats.faults_injected += 1
        if rule is not None and rule.delayed_ms > 0:
            delay_ms = rule.delayed_ms
            self.stats.faults_injected += 1
            self.stats.delayed_sent += 1

        if delay_ms > 0:
            await asyncio.sleep(delay_ms / 1000.0)

        # Montagem do PDU de resposta
        fc = pdu[0] if pdu else 0
        if rule is not None and rule.modbus_exception is not None:
            self.stats.faults_injected += 1
            self.stats.exceptions_sent += 1
            resp_pdu = build_exception_pdu(fc, rule.modbus_exception)
        elif fc in READ_FUNCTIONS:
            req_fc, addr, count = parse_read_request_pdu(pdu)
            if count >= 2:
                epoch = req_epoch if req_epoch is not None else self._epoch_for_wire_request(unit, req_fc, addr, count)
                self._last_served_meta[unit] = (epoch, req_fc, addr, count)
                regs = oracle_registers(self.remote_port, unit, addr, count, req_fc, epoch=epoch)
            else:
                # Leituras internas de 1 registrador (ex.: sonda de vida RTU FC04 count=1 da bridge)
                # não são entregues ao cliente Rapid e não consomem/aliasam o contador 32-bit do oráculo.
                regs = oracle_registers(self.remote_port, unit, addr, count, req_fc, epoch=None)
            if rule is not None and rule.override_first_reg is not None and regs:
                regs[0] = rule.override_first_reg & 0xFFFF
            resp_pdu = build_read_response_pdu(req_fc, regs)
        else:
            resp_pdu = build_exception_pdu(fc, 1)

        bad_crc = bool(rule is not None and rule.bad_crc and self.framing == "modbus_rtu")
        if bad_crc:
            self.stats.faults_injected += 1
            self.stats.bad_crc_sent += 1

        primary_frame = self._encode_frame(tid, unit, resp_pdu, bad_crc=bad_crc)

        # Concatenação com frame de outro Unit no mesmo recv
        if rule is not None and rule.concat_other_unit is not None:
            self.stats.faults_injected += 1
            self.stats.concatenated_sent += 1
            other_unit = int(rule.concat_other_unit)
            other_regs = oracle_registers(self.remote_port, other_unit, 1000, 2, FC_READ_HOLDING_FALLBACK(fc))
            other_pdu = build_read_response_pdu(FC_READ_HOLDING_FALLBACK(fc), other_regs)
            other_frame = self._encode_frame((tid + 100) & 0xFFFF, other_unit, other_pdu)
            payload = other_frame + primary_frame
        else:
            payload = primary_frame

        # Envio fragmentado byte-a-byte / chunks
        if rule is not None and rule.fragment_bytes > 0:
            self.stats.faults_injected += 1
            self.stats.fragmented_sent += 1
            step = max(1, int(rule.fragment_bytes))
            pause = max(0.0, float(rule.fragment_delay_ms)) / 1000.0
            for idx in range(0, len(payload), step):
                chunk = payload[idx : idx + step]
                res = send_fn(chunk)
                if asyncio.iscoroutine(res):
                    await res
                if pause > 0 and idx + step < len(payload):
                    await asyncio.sleep(pause)
            self.stats.responses_sent += 1
        else:
            res = send_fn(payload)
            if asyncio.iscoroutine(res):
                await res
            self.stats.responses_sent += 1

        # Resposta duplicada
        if rule is not None and rule.duplicate:
            self.stats.faults_injected += 1
            self.stats.duplicates_sent += 1
            await asyncio.sleep(0.015)
            res = send_fn(primary_frame)
            if asyncio.iscoroutine(res):
                await res
            self.stats.responses_sent += 1


def FC_READ_HOLDING_FALLBACK(fc: int) -> int:
    return fc if fc in READ_FUNCTIONS else 3
