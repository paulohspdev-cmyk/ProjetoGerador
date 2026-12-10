"""Entrypoint do subprocesso SUT (bridge real) com sonda leve de event loop lag.

Não modifica ``backend/app/``: importa ``app.bridge`` e ``app.bridge_runtime`` intactos,
pula apenas ``start_unix_server`` no Windows (onde ``AF_UNIX`` não existe em asyncio),
e publica a contagem de tarefas e amostras de atraso do event loop em ``RC_SIM_TELEMETRY_FILE``.
"""

from __future__ import annotations

import asyncio
import json
import os
import platform
import signal
from pathlib import Path

from app import bridge, bridge_runtime as runtime, db

TELEMETRY_FILE = Path(os.environ["RC_SIM_TELEMETRY_FILE"]) if os.environ.get("RC_SIM_TELEMETRY_FILE") else None
LAG_INTERVAL_S = 0.05


async def _loop_lag_probe(stop_event: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    all_lags: list[float] = []
    last_flush = loop.time()

    while not stop_event.is_set():
        t0 = loop.time()
        await asyncio.sleep(LAG_INTERVAL_S)
        lag_ms = max(0.0, (loop.time() - t0 - LAG_INTERVAL_S) * 1000.0)
        all_lags.append(round(lag_ms, 3))
        if len(all_lags) > 20000:
            all_lags = all_lags[-20000:]

        now = loop.time()
        if TELEMETRY_FILE is not None and now - last_flush >= 0.5:
            last_flush = now
            recent = all_lags[-40:]
            ordered = sorted(recent)
            p95 = ordered[int(0.95 * (len(ordered) - 1))] if ordered else 0.0
            fd_limit: int | None = None
            if platform.system() == "Linux":
                try:
                    import resource

                    fd_limit = int(resource.getrlimit(resource.RLIMIT_NOFILE)[0])
                except Exception:
                    fd_limit = None
            payload = {
                "asyncio_tasks": len(asyncio.all_tasks()),
                "fd_limit": fd_limit,
                "loop_lag_p95_ms": round(p95, 3),
                "loop_lag_max_ms": round(max(recent), 3) if recent else 0.0,
                "recent_lags_ms": recent[-10:],
                "all_lags_ms": all_lags,
            }
            tmp = TELEMETRY_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
            os.replace(tmp, TELEMETRY_FILE)


async def _run_sut() -> None:
    # Em Linux/CI, tenta elevar soft limit de RLIMIT_NOFILE se possível
    if platform.system() == "Linux":
        try:
            import resource

            soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
            target = min(hard, 16384) if hard != resource.RLIM_INFINITY else 16384
            if soft < target:
                resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
        except Exception:
            pass

    db.init_db()
    stop_event = asyncio.Event()

    if platform.system() != "Windows":
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except NotImplementedError:
                pass

    probe_task = asyncio.create_task(_loop_lag_probe(stop_event), name="sim-lag-probe")
    use_unix = platform.system() != "Windows" and hasattr(asyncio, "start_unix_server")
    if use_unix:
        await bridge.start_control_server()
        await runtime.start_ig4_lab_control_server()

    reconcile_task = asyncio.create_task(runtime.reconcile_reverse_tcp(), name="sim-reconcile")
    try:
        await stop_event.wait()
    finally:
        reconcile_task.cancel()
        try:
            await reconcile_task
        except asyncio.CancelledError:
            pass
        stop_event.set()
        probe_task.cancel()
        try:
            await probe_task
        except asyncio.CancelledError:
            pass
        for item in list(bridge.bridges.values()):
            await item.stop()
        if use_unix:
            await runtime.stop_ig4_lab_control_server()
            await bridge.stop_control_server()


if __name__ == "__main__":
    try:
        asyncio.run(_run_sut())
    except KeyboardInterrupt:
        pass
