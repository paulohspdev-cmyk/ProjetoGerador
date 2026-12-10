"""Simulador de controladora Modbus TCP e RTU multi-unit com injeção de falhas."""

from __future__ import annotations

import asyncio
from collections import deque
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
        # Fila FIFO de épocas alocadas pelo cliente Rapid ao ENVIAR cada pedido por Unit.
        # Cada item é (epoch, fc, address, count). Garante casamento 1:1 do pedido servido.
        self._pending_epochs: dict[int, deque[tuple[int, int, int, int]]] = {
            int(u): deque() for u in self.units
        }
        self._expired_epochs: set[int] = set()

    def register_outgoing_request(self, unit: int, epoch: int, fc: int, address: int, count: int) -> None:
        """Registra na fila do barramento a época alocada pelo cliente Rapid ao ENVIAR um pedido."""
        q = self._pending_epochs.setdefault(int(unit), deque())
        q.append((int(epoch), int(fc), int(address), int(count)))

    def mark_request_expired(self, unit: int, epoch: int) -> None:
        """Marca uma época como expirada (timeout ou Exception 0x0B) SEM removê-la da fila.

        Um timeout ou 0x0B não comprova que o pedido deixou de poder chegar à controladora;
        mantê-lo na fila garante que uma entrega tardia de A consuma a época expirada de A
        e NUNCA consuma a época de um pedido posterior B.
        """
        self._expired_epochs.add(int(epoch))
        if len(self._expired_epochs) > 50_000:
            # Mantém as mais recentes em ensaios muito longos
            self._expired_epochs = set(sorted(self._expired_epochs)[-25_000:])

    def is_epoch_expired(self, epoch: int) -> bool:
        return int(epoch) in self._expired_epochs

    def clear_pending_requests(self) -> None:
        """Descarta pedidos pendentes somente quando a sessão TCP do modem é fisicamente encerrada."""
        for q in self._pending_epochs.values():
            q.clear()

    def current_epoch(self, unit: int) -> int:
        """Retorna a última época 32-bit emitida pela controladora para ``unit``."""
        return int(self._unit_epoch.get(int(unit), 0))

    def last_served_meta(self, unit: int) -> tuple[int, int, int, int] | None:
        """Retorna ``(epoch, fc, address, count)`` do último pedido atendido para ``unit``."""
        return self._last_served_meta.get(int(unit))

    def _consume_request_epoch(self, unit: int, fc: int, address: int, count: int) -> int:
        """Consome a época do pedido mais antigo pendente (FIFO) para ``unit``, ou aloca nova se sem cliente registrado."""
        u = int(unit)
        q = self._pending_epochs.get(u)
        if q:
            epoch, _q_fc, _q_addr, _q_cnt = q.popleft()
            self._unit_epoch[u] = epoch
            return epoch
        nxt = alloc_global_epoch()
        self._unit_epoch[u] = nxt
        return nxt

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
            # Consome a época do pedido recebido (pois A chegou à controladora antes de ser silenciado)
            if pdu and pdu[0] in READ_FUNCTIONS:
                try:
                    req_fc, addr, count = parse_read_request_pdu(pdu)
                    if count >= 2:
                        self._consume_request_epoch(unit, req_fc, addr, count)
                except ValueError:
                    pass
            self.stats.faults_injected += 1
            self.stats.muted_requests += 1
            return

        # Consome a época do pedido NO MOMENTO EM QUE ELE CHEGA na controladora (antes do sleep de slow/delayed!),
        # garantindo que uma resposta atrasada de A sempre carregue a época de A e nunca a de B.
        req_epoch: int | None = None
        if pdu and pdu[0] in READ_FUNCTIONS:
            try:
                req_fc_pre, addr_pre, count_pre = parse_read_request_pdu(pdu)
                if count_pre >= 2:
                    req_epoch = self._consume_request_epoch(unit, req_fc_pre, addr_pre, count_pre)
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
                epoch = req_epoch if req_epoch is not None else self._consume_request_epoch(unit, req_fc, addr, count)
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
