"""Coletor de métricas de processo (CPU, RSS, FDs/handles, lag, latências) em Python stdlib."""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import platform
import time
from dataclasses import dataclass, field
from pathlib import Path


def percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 3)
    k = (len(ordered) - 1) * (pct / 100.0)
    low = int(k)
    high = min(low + 1, len(ordered) - 1)
    frac = k - low
    return round(ordered[low] + (ordered[high] - ordered[low]) * frac, 3)


def summarize_ms(values: list[float]) -> dict[str, float | int | None]:
    if not values:
        return {"count": 0, "p50_ms": None, "p95_ms": None, "p99_ms": None, "max_ms": None}
    return {
        "count": len(values),
        "p50_ms": percentile(values, 50),
        "p95_ms": percentile(values, 95),
        "p99_ms": percentile(values, 99),
        "max_ms": round(max(values), 3),
    }


def _sample_linux(pid: int) -> tuple[float | None, float | None, int | None]:
    """Retorna (cpu_seconds_total, rss_mb, open_fds) via /proc."""
    cpu_s: float | None = None
    rss_mb: float | None = None
    fds: int | None = None
    try:
        stat_text = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        right = stat_text.rfind(")")
        fields = stat_text[right + 2 :].split()
        utime = int(fields[11])
        stime = int(fields[12])
        ticks = os.sysconf(os.sysconf_names["SC_CLK_TCK"])
        cpu_s = (utime + stime) / float(ticks)
    except Exception:
        pass
    try:
        for line in Path(f"/proc/{pid}/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                kb = int(line.split()[1])
                rss_mb = kb / 1024.0
                break
    except Exception:
        pass
    try:
        fds = len(os.listdir(f"/proc/{pid}/fd"))
    except Exception:
        pass
    return cpu_s, rss_mb, fds


class _PROCESS_MEMORY_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("cb", ctypes.c_uint32),
        ("PageFaultCount", ctypes.c_uint32),
        ("PeakWorkingSetSize", ctypes.c_size_t),
        ("WorkingSetSize", ctypes.c_size_t),
        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPagedPoolUsage", ctypes.c_size_t),
        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
        ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
        ("PagefileUsage", ctypes.c_size_t),
        ("PeakPagefileUsage", ctypes.c_size_t),
    ]


class _FILETIME(ctypes.Structure):
    _fields_ = [("dwLowDateTime", ctypes.c_uint32), ("dwHighDateTime", ctypes.c_uint32)]


def _filetime_to_seconds(ft: _FILETIME) -> float:
    return ((ft.dwHighDateTime << 32) | ft.dwLowDateTime) / 10_000_000.0


def _sample_windows(pid: int) -> tuple[float | None, float | None, int | None]:
    """Retorna (cpu_seconds_total, rss_mb, handles) via kernel32/psapi ctypes."""
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    PROCESS_VM_READ = 0x0010
    kernel32 = ctypes.windll.kernel32
    psapi = ctypes.windll.psapi
    handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ, False, int(pid))
    if not handle:
        return None, None, None
    cpu_s: float | None = None
    rss_mb: float | None = None
    handles: int | None = None
    try:
        c_time, e_time, k_time, u_time = _FILETIME(), _FILETIME(), _FILETIME(), _FILETIME()
        if kernel32.GetProcessTimes(
            handle,
            ctypes.byref(c_time),
            ctypes.byref(e_time),
            ctypes.byref(k_time),
            ctypes.byref(u_time),
        ):
            cpu_s = _filetime_to_seconds(k_time) + _filetime_to_seconds(u_time)
        mem = _PROCESS_MEMORY_COUNTERS()
        mem.cb = ctypes.sizeof(mem)
        if psapi.GetProcessMemoryInfo(handle, ctypes.byref(mem), mem.cb):
            rss_mb = mem.WorkingSetSize / (1024.0 * 1024.0)
        h_count = ctypes.c_uint32(0)
        if kernel32.GetProcessHandleCount(handle, ctypes.byref(h_count)):
            handles = int(h_count.value)
    finally:
        kernel32.CloseHandle(handle)
    return cpu_s, rss_mb, handles


def sample_process(pid: int) -> tuple[float | None, float | None, int | None]:
    if platform.system() == "Linux":
        return _sample_linux(pid)
    if platform.system() == "Windows":
        return _sample_windows(pid)
    return None, None, None


@dataclass
class ProcessMetricsCollector:
    pid: int
    telemetry_file: Path | None = None
    interval_s: float = 0.5
    samples: list[dict] = field(default_factory=list)
    _task: asyncio.Task | None = None
    _running: bool = False

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._loop(), name="metrics-collector")

    async def stop(self) -> None:
        self._running = False
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
            self._task = None

    async def _loop(self) -> None:
        prev_cpu, _, _ = sample_process(self.pid)
        prev_wall = time.monotonic()
        while self._running:
            await asyncio.sleep(self.interval_s)
            now_wall = time.monotonic()
            cpu_s, rss_mb, fds = sample_process(self.pid)
            cpu_pct: float | None = None
            if cpu_s is not None and prev_cpu is not None:
                dt = max(1e-6, now_wall - prev_wall)
                cpu_pct = max(0.0, ((cpu_s - prev_cpu) / dt) * 100.0)
            prev_cpu = cpu_s
            prev_wall = now_wall

            internal = {}
            if self.telemetry_file is not None and self.telemetry_file.exists():
                try:
                    internal = json.loads(self.telemetry_file.read_text(encoding="utf-8"))
                except Exception:
                    internal = {}

            self.samples.append(
                {
                    "ts": round(now_wall, 3),
                    "cpu_pct": round(cpu_pct, 2) if cpu_pct is not None else None,
                    "rss_mb": round(rss_mb, 2) if rss_mb is not None else None,
                    "fds_or_handles": fds,
                    "asyncio_tasks": internal.get("asyncio_tasks"),
                    "loop_lag_p95_ms": internal.get("loop_lag_p95_ms"),
                    "loop_lag_max_ms": internal.get("loop_lag_max_ms"),
                    "loop_lag_samples_ms": internal.get("recent_lags_ms", []),
                }
            )

    def summary(self) -> dict:
        cpus = [s["cpu_pct"] for s in self.samples if s["cpu_pct"] is not None]
        rss = [s["rss_mb"] for s in self.samples if s["rss_mb"] is not None]
        fds = [s["fds_or_handles"] for s in self.samples if s["fds_or_handles"] is not None]
        tasks = [s["asyncio_tasks"] for s in self.samples if s["asyncio_tasks"] is not None]

        all_lags: list[float] = []
        fd_limit: int | None = None
        if self.telemetry_file is not None and self.telemetry_file.exists():
            try:
                final_internal = json.loads(self.telemetry_file.read_text(encoding="utf-8"))
                all_lags = [float(x) for x in final_internal.get("all_lags_ms", [])]
                fd_limit = final_internal.get("fd_limit")
            except Exception:
                pass

        return {
            "sample_count": len(self.samples),
            "cpu_pct_avg": round(sum(cpus) / len(cpus), 2) if cpus else None,
            "cpu_pct_max": round(max(cpus), 2) if cpus else None,
            "rss_mb_start": rss[0] if rss else None,
            "rss_mb_end": rss[-1] if rss else None,
            "rss_mb_max": max(rss) if rss else None,
            "fds_or_handles_label": "open_fds" if platform.system() == "Linux" else "windows_handles",
            "fds_or_handles_start": fds[0] if fds else None,
            "fds_or_handles_end": fds[-1] if fds else None,
            "fds_or_handles_max": max(fds) if fds else None,
            "fd_limit": fd_limit,
            "asyncio_tasks_max": max(tasks) if tasks else None,
            "asyncio_tasks_end": tasks[-1] if tasks else None,
            "event_loop_lag": summarize_ms(all_lags),
        }
