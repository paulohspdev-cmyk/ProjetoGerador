"""Cliente tipo Rapid SCADA (porta local 250xx) com oráculo zero-swap."""

from __future__ import annotations

import asyncio
import struct
import time
from dataclasses import dataclass, field

from .protocol import (
    FC_READ_HOLDING,
    FC_READ_INPUT,
    alloc_global_epoch,
    build_read_pdu,
    build_write_single_pdu,
    encode_mbap,
    verify_oracle_response,
)


@dataclass
class RapidPortStats:
    requests_sent: int = 0
    responses_ok: int = 0
    exceptions_0b: int = 0
    exceptions_other: int = 0
    client_timeouts: int = 0
    connection_errors: int = 0
    cancelled_before_write: int = 0
    cancelled_after_write: int = 0
    cancelled_in_flight: int = 0
    integrity_violations: int = 0
    window_boundary_resets: int = 0
    violation_samples: list[str] = field(default_factory=list)
    latencies_ms: list[float] = field(default_factory=list)
    per_unit_ok: dict[int, int] = field(default_factory=dict)
    per_unit_err: dict[int, int] = field(default_factory=dict)
    last_ok_at_by_unit: dict[int, float] = field(default_factory=dict)


class RapidClient:
    """Emula uma linha ScadaComm consultando a porta local ``local_port`` (250xx)."""

    def __init__(
        self,
        host: str,
        remote_port: int,
        local_port: int,
        units: list[int],
        *,
        poll_interval_s: float = 0.5,
        request_timeout_s: float = 6.0,
        register_blocks: list[tuple[int, int, int]] | None = None,
        epoch_provider=None,
        meta_provider=None,
        bus=None,
    ) -> None:
        self.host = host
        self.remote_port = int(remote_port)
        self.local_port = int(local_port)
        self.units = [int(u) for u in units]
        self.poll_interval_s = float(poll_interval_s)
        self.request_timeout_s = float(request_timeout_s)
        # Lista de (fc, start_addr, count) — sempre count >= 2 para época 32-bit anti-aliasing
        self.register_blocks = register_blocks or [
            (FC_READ_HOLDING, 1000, 4),
            (FC_READ_INPUT, 2000, 2),
        ]
        self._bus = bus
        self._epoch_provider = epoch_provider
        self._meta_provider = meta_provider
        self._last_accepted_epoch: dict[int, int] = {}
        # Janela de 64.000 endereços iniciais rotativos [1000..64999] por (unit, fc) para tornar
        # cada pedido único no próprio fio Modbus. Endereços não resolvidos (timeout/0x0B) NUNCA
        # são reutilizados até uma fronteira física comprovada da sessão TCP do modem.
        self._wire_addr_cursor: dict[tuple[int, int], int] = {}
        self._unresolved_wire_addrs: dict[tuple[int, int], set[int]] = {}
        self._seen_session_gen: int = int(getattr(bus, "session_generation", 0)) if bus is not None else 0
        self._wire_window_base = 1000
        self._wire_window_size = 64_000
        self.stats = RapidPortStats()
        self._running = False
        self._task: asyncio.Task | None = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._io_lock = asyncio.Lock()
        self._tid = 1

    def _next_tid(self) -> int:
        tid = self._tid
        self._tid = 1 if tid >= 65535 else tid + 1
        return tid

    async def _ensure_connected(self) -> tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        if self._writer is not None and not self._writer.is_closing() and self._reader is not None:
            return self._reader, self._writer
        self._reader, self._writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.local_port),
            timeout=3.0,
        )
        return self._reader, self._writer

    async def _close(self) -> None:
        writer = self._writer
        self._writer = None
        self._reader = None
        if writer is not None:
            try:
                writer.close()
                await asyncio.wait_for(writer.wait_closed(), 0.5)
            except Exception:
                pass

    def _sync_session_boundary(self) -> None:
        if self._bus is None:
            return
        cur_gen = int(getattr(self._bus, "session_generation", 0))
        if cur_gen > self._seen_session_gen:
            self._seen_session_gen = cur_gen
            self._unresolved_wire_addrs.clear()
            self.stats.window_boundary_resets += 1

    def _alloc_wire_address(self, unit: int, fc: int) -> int:
        self._sync_session_boundary()
        key = (int(unit), int(fc))
        unresolved = self._unresolved_wire_addrs.setdefault(key, set())
        if len(unresolved) >= self._wire_window_size:
            raise RuntimeError(
                f"WIRE_ADDRESS_WINDOW_EXHAUSTED: todos os {self._wire_window_size} enderecos "
                f"de unit={unit} fc={fc} estao nao resolvidos sem fronteira TCP"
            )
        offset = self._wire_addr_cursor.get(key, 0)
        for _ in range(self._wire_window_size):
            candidate = self._wire_window_base + offset
            offset = (offset + 1) % self._wire_window_size
            if candidate not in unresolved:
                self._wire_addr_cursor[key] = offset
                unresolved.add(candidate)
                return candidate
        raise RuntimeError(
            f"WIRE_ADDRESS_WINDOW_EXHAUSTED: sem endereco livre para unit={unit} fc={fc}"
        )

    def _release_wire_address(self, unit: int, fc: int, wire_address: int, count: int) -> None:
        key = (int(unit), int(fc))
        unresolved = self._unresolved_wire_addrs.get(key)
        if unresolved is not None:
            unresolved.discard(int(wire_address))
        if self._bus is not None:
            self._bus.mark_wire_request_resolved(unit, fc, wire_address, count)

    async def read_once(
        self,
        unit: int,
        fc: int = FC_READ_HOLDING,
        address: int = 1000,
        count: int = 4,
    ) -> tuple[str, float, bytes]:
        """Executa 1 transação MBAP na porta local e valida contra o oráculo 1:1 pelo fio.

        Quando conectado a um ``ModbusBusSimulator``, cada pedido recebe um endereço rotativo único
        na janela de 64.000 endereços e uma época global 32-bit vinculada a esse endereço no fio.
        """
        async with self._io_lock:
            tid = self._next_tid()
            wire_address = address
            req_epoch: int | None = None
            if self._bus is not None and count >= 2:
                wire_address = self._alloc_wire_address(unit, fc)
                req_epoch = alloc_global_epoch()
                self._bus.bind_wire_request(unit, fc, wire_address, count, req_epoch)
            pdu = build_read_pdu(fc, wire_address, count)
            frame = encode_mbap(tid, unit, pdu)
            started = time.perf_counter()
            self.stats.requests_sent += 1
            written_to_wire = False
            try:
                reader, writer = await self._ensure_connected()
                writer.write(frame)
                written_to_wire = True
                await writer.drain()
                header = await asyncio.wait_for(reader.readexactly(7), self.request_timeout_s)
                resp_tid, proto, length, resp_unit = struct.unpack(">HHHB", header)
                if proto != 0 or length < 2 or length > 260:
                    raise ValueError(f"MBAP local inválido: proto={proto} length={length}")
                resp_pdu = await asyncio.wait_for(reader.readexactly(length - 1), self.request_timeout_s)
            except asyncio.CancelledError:
                self.stats.cancelled_in_flight += 1
                if not written_to_wire:
                    # Cancelado ANTES de escrever no fio: não foi enviado -> desconta de requests_sent.
                    self.stats.requests_sent = max(0, self.stats.requests_sent - 1)
                    self.stats.cancelled_before_write += 1
                else:
                    # Já escrito no fio: permanece contado em requests_sent e registrado em cancelled_after_write.
                    self.stats.cancelled_after_write += 1
                await self._close()
                raise
            except TimeoutError:
                elapsed = (time.perf_counter() - started) * 1000.0
                self.stats.client_timeouts += 1
                self.stats.per_unit_err[unit] = self.stats.per_unit_err.get(unit, 0) + 1
                await self._close()
                return "timeout", elapsed, b""
            except (ConnectionError, OSError, asyncio.IncompleteReadError, ValueError):
                elapsed = (time.perf_counter() - started) * 1000.0
                self.stats.connection_errors += 1
                self.stats.per_unit_err[unit] = self.stats.per_unit_err.get(unit, 0) + 1
                await self._close()
                return "conn_error", elapsed, b""

            elapsed = (time.perf_counter() - started) * 1000.0
            if resp_tid != tid or resp_unit != unit:
                self.stats.integrity_violations += 1
                msg = (
                    f"MBAP header mismatch porta={self.remote_port}: "
                    f"esperado=(tid={tid},unit={unit}) recebido=(tid={resp_tid},unit={resp_unit})"
                )
                if len(self.stats.violation_samples) < 20:
                    self.stats.violation_samples.append(msg)
                return "integrity_violation", elapsed, resp_pdu

            expected_epoch: int | None = req_epoch
            if expected_epoch is None and self._epoch_provider is not None:
                expected_epoch = int(self._epoch_provider(unit))

            ok, detail, obs_epoch = verify_oracle_response(
                self.remote_port,
                unit,
                wire_address,
                count,
                fc,
                resp_pdu,
                expected_epoch=expected_epoch,
            )
            if not ok:
                self.stats.integrity_violations += 1
                if len(self.stats.violation_samples) < 20:
                    self.stats.violation_samples.append(detail)
                return "integrity_violation", elapsed, resp_pdu

            if detail == "ok":
                if obs_epoch is not None:
                    self._last_accepted_epoch[unit] = obs_epoch
                if self._bus is not None and count >= 2:
                    self._release_wire_address(unit, fc, wire_address, count)
                self.stats.responses_ok += 1
                self.stats.latencies_ms.append(elapsed)
                self.stats.per_unit_ok[unit] = self.stats.per_unit_ok.get(unit, 0) + 1
                self.stats.last_ok_at_by_unit[unit] = time.monotonic()
                return "ok", elapsed, resp_pdu

            if detail == "exception:0x0b":
                # 0x0B NÃO libera wire_address: permanece em _unresolved_wire_addrs até fronteira TCP!
                self.stats.exceptions_0b += 1
                self.stats.per_unit_err[unit] = self.stats.per_unit_err.get(unit, 0) + 1
                return detail, elapsed, resp_pdu

            # Exceção legítima da controladora (ex.: 0x02) comprova atendimento do pedido
            if self._bus is not None and count >= 2:
                self._release_wire_address(unit, fc, wire_address, count)
            self.stats.exceptions_other += 1
            return detail, elapsed, resp_pdu

    async def probe_write_blocked(self, unit: int) -> tuple[bool, bytes]:
        """Envia FC06 na porta local 250xx e verifica se a bridge bloqueia com Exception 0x01."""
        async with self._io_lock:
            tid = self._next_tid()
            pdu = build_write_single_pdu(4209, 1)
            frame = encode_mbap(tid, unit, pdu)
            reader, writer = await self._ensure_connected()
            writer.write(frame)
            await writer.drain()
            header = await asyncio.wait_for(reader.readexactly(7), self.request_timeout_s)
            _resp_tid, _proto, length, _resp_unit = struct.unpack(">HHHB", header)
            resp_pdu = await asyncio.wait_for(reader.readexactly(length - 1), self.request_timeout_s)
            return resp_pdu == bytes([0x86, 0x01]), resp_pdu

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._poll_loop(), name=f"rapid-{self.local_port}")

    async def stop(self) -> None:
        self._running = False
        task = self._task
        self._task = None
        if task is not None:
            # Aguarda conclusão ordenada do ciclo atual para evitar cortar leitura em voo;
            # só cancela se exceder o prazo de parada limpa.
            grace = max(0.5, min(2.0, self.poll_interval_s + 0.5))
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=grace)
            except TimeoutError:
                task.cancel()
                try:
                    await task
                except (asyncio.CancelledError, Exception):
                    pass
            except (asyncio.CancelledError, Exception):
                pass
        await self._close()

    async def _poll_loop(self) -> None:
        block_idx = 0
        while self._running:
            cycle_start = time.monotonic()
            fc, addr, count = self.register_blocks[block_idx % len(self.register_blocks)]
            block_idx += 1
            for unit in self.units:
                if not self._running:
                    break
                await self.read_once(unit, fc, addr, count)
            elapsed = time.monotonic() - cycle_start
            sleep_for = max(0.01, self.poll_interval_s - elapsed)
            await asyncio.sleep(sleep_for)
