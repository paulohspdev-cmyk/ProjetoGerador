"""Simulador de modem Reverse TCP (conecta na porta remota 150xx da bridge)."""

from __future__ import annotations

import asyncio
import socket
import struct
import time
from dataclasses import dataclass

from .controller import ModbusBusSimulator
from .protocol import validate_rtu_crc


@dataclass
class ModemStats:
    connect_attempts: int = 0
    connect_successes: int = 0
    connect_failures: int = 0
    disconnects_fin: int = 0
    disconnects_rst: int = 0
    half_open_events: int = 0
    ip_changes: int = 0
    burst_connections: int = 0
    frames_rx: int = 0
    frames_tx: int = 0
    last_connected_at: float = 0.0


class ReverseTcpModem:
    """Ator que emula 1 modem/DTU conectando-se à bridge em ``host:remote_port``."""

    def __init__(
        self,
        host: str,
        remote_port: int,
        bus: ModbusBusSimulator,
        *,
        local_ip: str = "127.0.0.1",
        reconnect_delay_s: float = 0.25,
    ) -> None:
        self.host = host
        self.remote_port = int(remote_port)
        self.bus = bus
        self.local_ip = local_ip
        self.reconnect_delay_s = float(reconnect_delay_s)
        self.stats = ModemStats()

        self._running = False
        self._task: asyncio.Task | None = None
        self._reader: asyncio.StreamReader | None = None
        self._writer: asyncio.StreamWriter | None = None
        self._write_lock = asyncio.Lock()
        self._half_open = False
        self._abandoned_sockets: list[asyncio.StreamWriter] = []
        self._connected_event = asyncio.Event()
        self._reconnect_event = asyncio.Event()
        self._background_tasks: set[asyncio.Task] = set()

    @property
    def connected(self) -> bool:
        return self._writer is not None and not self._writer.is_closing() and not self._half_open

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._run_loop(), name=f"modem-{self.remote_port}")

    async def wait_connected(self, timeout: float = 10.0) -> bool:
        try:
            await asyncio.wait_for(self._connected_event.wait(), timeout)
            return True
        except TimeoutError:
            return False

    async def stop(self) -> None:
        self._running = False
        self._reconnect_event.set()
        for task in list(self._background_tasks):
            task.cancel()
        self._background_tasks.clear()
        await self._close_current(rst=False)
        for writer in self._abandoned_sockets:
            try:
                writer.close()
            except Exception:
                pass
        self._abandoned_sockets.clear()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None

    async def _close_current(self, *, rst: bool = False) -> None:
        writer = self._writer
        self._writer = None
        self._reader = None
        self._connected_event.clear()
        if writer is None:
            return
        try:
            if rst:
                sock = writer.get_extra_info("socket")
                if sock is not None:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            writer.close()
            try:
                await asyncio.wait_for(writer.wait_closed(), 1.0)
            except Exception:
                pass
        except Exception:
            pass

    async def drop_fin(self, pause_s: float = 0.2) -> None:
        """Queda limpa (FIN) seguida de reconexão automática."""
        self.stats.disconnects_fin += 1
        self.reconnect_delay_s = max(0.05, pause_s)
        await self._close_current(rst=False)

    async def drop_rst(self, pause_s: float = 0.2) -> None:
        """Queda abrupta (TCP RST) seguida de reconexão automática."""
        self.stats.disconnects_rst += 1
        self.reconnect_delay_s = max(0.05, pause_s)
        await self._close_current(rst=True)

    async def enter_half_open(self) -> None:
        """Congela o socket atual (sem FIN nem RST): para de ler e responder."""
        self.stats.half_open_events += 1
        self._half_open = True
        self._connected_event.clear()
        if self._writer is not None:
            self._abandoned_sockets.append(self._writer)
            self._writer = None
            self._reader = None

    async def reconnect_from_ip(self, new_ip: str) -> None:
        """Sai do modo half-open (se ativo) e reconecta usando ``new_ip``."""
        if new_ip != self.local_ip:
            self.stats.ip_changes += 1
            self.local_ip = new_ip
        self._half_open = False
        await self._close_current(rst=False)
        self._reconnect_event.set()

    async def release_half_open(self) -> None:
        """Fecha sockets abandonados do modo half-open."""
        for writer in self._abandoned_sockets:
            try:
                writer.close()
            except Exception:
                pass
        self._abandoned_sockets.clear()
        self._half_open = False
        self._reconnect_event.set()

    async def reconnect_burst(self, count: int = 35, interval_s: float = 0.02) -> tuple[int, int]:
        """Dispara rajada de conexões TCP contra a porta remota para testar rate-limit."""
        accepted = 0
        rejected = 0
        for _ in range(count):
            self.stats.burst_connections += 1
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(
                        self.host,
                        self.remote_port,
                        local_addr=(self.local_ip, 0),
                    ),
                    timeout=2.0,
                )
                # Verifica rapidamente se a bridge fechou imediatamente (rate-limit / rejeição)
                try:
                    data = await asyncio.wait_for(reader.read(1), timeout=0.05)
                    if data == b"":
                        rejected += 1
                    else:
                        accepted += 1
                except TimeoutError:
                    accepted += 1
                writer.close()
                try:
                    await asyncio.wait_for(writer.wait_closed(), 0.5)
                except Exception:
                    pass
            except OSError:
                rejected += 1
            if interval_s > 0:
                await asyncio.sleep(interval_s)
        return accepted, rejected

    async def _send_bytes(self, writer: asyncio.StreamWriter, data: bytes) -> None:
        if self._half_open or writer is not self._writer or writer.is_closing():
            return
        async with self._write_lock:
            if self._half_open or writer is not self._writer or writer.is_closing():
                return
            writer.write(data)
            await writer.drain()
            self.stats.frames_tx += 1

    async def _run_loop(self) -> None:
        while self._running:
            if self._half_open:
                self._reconnect_event.clear()
                try:
                    await asyncio.wait_for(self._reconnect_event.wait(), timeout=0.2)
                except TimeoutError:
                    pass
                continue

            self.stats.connect_attempts += 1
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(
                        self.host,
                        self.remote_port,
                        local_addr=(self.local_ip, 0),
                    ),
                    timeout=3.0,
                )
            except (OSError, TimeoutError):
                self.stats.connect_failures += 1
                await asyncio.sleep(self.reconnect_delay_s)
                continue

            sock = writer.get_extra_info("socket")
            if sock is not None:
                try:
                    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                except OSError:
                    pass

            self._reader = reader
            self._writer = writer
            # Fronteira física comprovada: nova sessão TCP do modem libera endereços expirados da sessão morta
            self.bus.notify_tcp_session_boundary()
            self.stats.connect_successes += 1
            self.stats.last_connected_at = time.monotonic()
            self._connected_event.set()

            try:
                await self._serve_connection(reader, writer)
            except (asyncio.IncompleteReadError, ConnectionError, OSError):
                pass
            except asyncio.CancelledError:
                raise
            finally:
                if self._writer is writer and not self._half_open:
                    await self._close_current(rst=False)

            if self._running and not self._half_open:
                await asyncio.sleep(self.reconnect_delay_s)

    async def _serve_connection(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        while self._running and not self._half_open and self._writer is writer:
            if self.bus.framing == "modbus_tcp":
                header = await reader.readexactly(7)
                tid, proto, length, unit = struct.unpack(">HHHB", header)
                if proto != 0 or length < 2 or length > 260:
                    return
                pdu = await reader.readexactly(length - 1)
                self.stats.frames_rx += 1
            else:
                # Requisições RTU do caminho somente leitura (FC03/FC04) têm 8 bytes fixos:
                # [unit(1), fc(1), addr(2), count(2), crc(2)]
                frame = await reader.readexactly(8)
                self.stats.frames_rx += 1
                if not validate_rtu_crc(frame):
                    continue
                tid = 0
                unit = frame[0]
                pdu = frame[1:-2]

            # Despacha em task para suportar delayed_ms sem congelar o recebimento do próximo frame
            rule = self.bus.unit_rules.get(unit)
            if rule is not None and rule.delayed_ms > 0:
                task = asyncio.create_task(
                    self.bus.handle_request(
                        tid,
                        unit,
                        pdu,
                        lambda data, w=writer: self._send_bytes(w, data),
                    )
                )
                self._background_tasks.add(task)
                task.add_done_callback(self._background_tasks.discard)
            else:
                await self.bus.handle_request(
                    tid,
                    unit,
                    pdu,
                    lambda data, w=writer: self._send_bytes(w, data),
                )
