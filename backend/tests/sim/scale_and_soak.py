"""Cenários avançados: multi-instância (ex.: 1000g em 1 ou N instâncias) e Soak 24h (H12)."""

from __future__ import annotations

import asyncio
import json
import platform
import random
import statistics
import time
from pathlib import Path

from .bridge_sut import IsolatedBridgeProcess
from .controller import ModbusBusSimulator, UnitFaultRule
from .metrics import ProcessMetricsCollector, summarize_ms
from .modem import ReverseTcpModem
from .rapid_client import RapidClient
from .scenarios import _classify_startup_error, build_topology, evaluate_scale_thresholds


async def run_multi_instance_scale(
    generators: int = 1000,
    *,
    instances: int = 1,
    units_per_port: int = 4,
    rtu_ratio: float = 0.5,
    duration_s: float = 15.0,
    poll_interval_s: float = 1.0,
    base_port_start: int = 35001,
    local_offset: int = 10000,
    admission_ports_per_instance: int = 4,
) -> dict:
    """Executa ``generators`` (ex.: 1000) particionados em ``instances`` (1 ou N) processos da bridge.

    Cada instância recebe uma faixa disjunta de portas, banco SQLite próprio e coleta
    independente de CPU/RSS/FDs/tasks/event_loop_lag, além do consolidado global.
    """
    instances = max(1, int(instances))
    base_gens = generators // instances
    remainder = generators % instances

    suts: list[IsolatedBridgeProcess] = []
    collectors: list[ProcessMetricsCollector] = []
    all_modems: list[ReverseTcpModem] = []
    all_clients: list[RapidClient] = []
    per_instance_meta: list[dict] = []

    next_port = base_port_start
    total_ports = 0

    try:
        # 1. Monta e inicia todas as instâncias com faixas de portas disjuntas
        for idx in range(instances):
            n_gens = base_gens + (1 if idx < remainder else 0)
            if n_gens <= 0:
                continue
            topo = build_topology(
                n_gens,
                units_per_port=units_per_port,
                rtu_ratio=rtu_ratio,
                local_offset=local_offset,
                base_port=next_port,
            )
            max_remote = max(cfg.remote_port for cfg in topo)
            adm_ports = [max_remote + 1 + i for i in range(max(0, int(admission_ports_per_instance)))]
            next_port = max_remote + 1 + len(adm_ports) + 10
            total_ports += len(topo)

            sut = IsolatedBridgeProcess(
                topo,
                local_offset=local_offset,
                bridge_timeout_s=2.0,
                admission_ports=adm_ports,
            )
            suts.append(sut)
            per_instance_meta.append(
                {
                    "index": idx,
                    "generators": n_gens,
                    "ports": len(topo),
                    "admission_ports": len(adm_ports),
                    "topology": topo,
                }
            )

        t0 = time.monotonic()
        try:
            pids = await asyncio.gather(*(s.start(ready_timeout_s=max(30.0, len(s.topology) * 0.25)) for s in suts))
        except (RuntimeError, TimeoutError, OSError) as exc:
            err_text = str(exc)
            err_code = _classify_startup_error(err_text)
            err_last = err_text.strip().splitlines()[-1] if err_text.strip() else err_code
            failed_result = {
                "scenario": f"scale-{generators}g-{total_ports}p-{len(suts)}inst",
                "platform": platform.platform(),
                "python": platform.python_version(),
                "unix_control_socket_skipped": any(s.unix_control_socket_skipped for s in suts),
                "generators": generators,
                "ports": total_ports,
                "instances": len(suts),
                "admission_ports_configured": sum(m["admission_ports"] for m in per_instance_meta),
                "admission_ports_active": 0,
                "startup_failed": True,
                "startup_error_code": err_code,
                "startup_error_summary": err_last,
                "startup_error_detail": err_text[-1200:],
                "requests_total": 0,
                "responses_ok": 0,
                "integrity_violations": 0,
                "read_latency": summarize_ms([]),
                "process_metrics": {},
            }
            passed, failures, missing, status = evaluate_scale_thresholds(failed_result)
            failed_result["thresholds_passed"] = passed
            failed_result["threshold_failures"] = failures
            failed_result["missing_metrics"] = missing
            failed_result["evaluation_status"] = status
            return failed_result
        startup_s = round(time.monotonic() - t0, 3)

        for sut, pid in zip(suts, pids):
            collectors.append(ProcessMetricsCollector(pid=pid, telemetry_file=sut.telemetry_file, interval_s=0.5))
            for cfg in sut.topology:
                bus = ModbusBusSimulator(cfg.remote_port, cfg.units, framing=cfg.framing, base_latency_ms=2.0)
                all_modems.append(ReverseTcpModem("127.0.0.1", cfg.remote_port, bus))
                all_clients.append(
                    RapidClient(
                        "127.0.0.1",
                        cfg.remote_port,
                        cfg.local_port,
                        cfg.units,
                        poll_interval_s=poll_interval_s,
                        bus=bus,
                    )
                )

        await asyncio.gather(*(m.start() for m in all_modems))
        conn_flags = await asyncio.gather(*(m.wait_connected(timeout=20.0) for m in all_modems))
        connected_count = sum(1 for ok in conn_flags if ok)

        await asyncio.gather(*(col.start() for col in collectors))
        await asyncio.gather(*(c.start() for c in all_clients))
        await asyncio.sleep(duration_s)

        await asyncio.gather(*(c.stop() for c in all_clients))
        await asyncio.gather(*(col.stop() for col in collectors))

        all_latencies: list[float] = []
        total_reqs = total_ok = total_0b = total_tout = total_err = total_viol = 0
        total_cancel_before = total_cancel_after = total_cancel_in_flight = 0
        violation_samples: list[str] = []
        for c in all_clients:
            all_latencies.extend(c.stats.latencies_ms)
            total_reqs += c.stats.requests_sent
            total_ok += c.stats.responses_ok
            total_0b += c.stats.exceptions_0b
            total_tout += c.stats.client_timeouts
            total_err += c.stats.connection_errors
            total_cancel_before += c.stats.cancelled_before_write
            total_cancel_after += c.stats.cancelled_after_write
            total_cancel_in_flight += c.stats.cancelled_in_flight
            total_viol += c.stats.integrity_violations
            for s in c.stats.violation_samples:
                if len(violation_samples) < 20:
                    violation_samples.append(s)

        inst_summaries = []
        all_lags: list[float] = []
        cpu_avgs = []
        cpu_maxs = []
        rss_max_sum = 0.0
        fds_max_sum = 0
        tasks_max_sum = 0
        for meta, col in zip(per_instance_meta, collectors):
            pm = col.summary()
            inst_summaries.append(
                {
                    "instance": meta["index"],
                    "generators": meta["generators"],
                    "ports": meta["ports"],
                    "process_metrics": pm,
                }
            )
            if pm["cpu_pct_avg"] is not None:
                cpu_avgs.append(pm["cpu_pct_avg"])
            if pm["cpu_pct_max"] is not None:
                cpu_maxs.append(pm["cpu_pct_max"])
            if pm["rss_mb_max"] is not None:
                rss_max_sum += pm["rss_mb_max"]
            if pm["fds_or_handles_max"] is not None:
                fds_max_sum += pm["fds_or_handles_max"]
            if pm["asyncio_tasks_max"] is not None:
                tasks_max_sum += pm["asyncio_tasks_max"]
            lag_mx = pm["event_loop_lag"].get("max_ms")
            if lag_mx is not None:
                all_lags.append(lag_mx)

        # Consolida métricas no mesmo formato do modo scale para compatibilidade com compare_reports
        worst_lag = max(
            (s["process_metrics"]["event_loop_lag"] for s in inst_summaries),
            key=lambda x: x.get("max_ms") or 0.0,
            default=summarize_ms([]),
        )
        adm_cfg_total = sum(m["admission_ports"] for m in per_instance_meta)
        adm_act_total = sum(len(s.read_status().get("admissionPorts", [])) for s in suts)
        offered_target = round(generators / poll_interval_s, 2) if poll_interval_s > 0 else 0.0
        result = {
            "scenario": f"scale-{generators}g-{total_ports}p-{len(suts)}inst",
            "platform": platform.platform(),
            "python": platform.python_version(),
            "unix_control_socket_skipped": any(s.unix_control_socket_skipped for s in suts),
            "generators": generators,
            "ports": total_ports,
            "instances": len(suts),
            "admission_ports_configured": adm_cfg_total,
            "admission_ports_active": adm_act_total,
            "units_per_port": units_per_port,
            "duration_s": duration_s,
            "poll_interval_s": poll_interval_s,
            "base_latency_ms": 2.0,
            "offered_rate_target_req_s": offered_target,
            "sut_startup_s": startup_s,
            "modems_connected": connected_count,
            "requests_total": total_reqs,
            "responses_ok": total_ok,
            "cancelled_before_write": total_cancel_before,
            "cancelled_after_write": total_cancel_after,
            "cancelled_in_flight": total_cancel_in_flight,
            "success_rate_pct": round((total_ok / total_reqs) * 100.0, 2) if total_reqs else 0.0,
            "throughput_req_per_s": round(total_reqs / duration_s, 2) if duration_s > 0 else 0.0,
            "goodput_ok_per_s": round(total_ok / duration_s, 2) if duration_s > 0 else 0.0,
            "exceptions_0b": total_0b,
            "client_timeouts": total_tout,
            "client_conn_errors": total_err,
            "cancelled_before_write": total_cancel_before,
            "cancelled_after_write": total_cancel_after,
            "cancelled_in_flight": total_cancel_in_flight,
            "integrity_violations": total_viol,
            "violation_samples": violation_samples,
            "read_latency": summarize_ms(all_latencies),
            "process_metrics": {
                "cpu_pct_avg": round(sum(cpu_avgs), 2) if cpu_avgs else None,
                "cpu_pct_max": round(max(cpu_maxs), 2) if cpu_maxs else None,
                "rss_mb_start": round(
                    sum(s["process_metrics"]["rss_mb_start"] or 0.0 for s in inst_summaries), 2
                ),
                "rss_mb_end": round(
                    sum(s["process_metrics"]["rss_mb_end"] or 0.0 for s in inst_summaries), 2
                ),
                "rss_mb_max": round(rss_max_sum, 2),
                "fds_or_handles_label": inst_summaries[0]["process_metrics"]["fds_or_handles_label"]
                if inst_summaries
                else "fds",
                "fds_or_handles_start": sum(
                    s["process_metrics"]["fds_or_handles_start"] or 0 for s in inst_summaries
                ),
                "fds_or_handles_end": sum(
                    s["process_metrics"]["fds_or_handles_end"] or 0 for s in inst_summaries
                ),
                "fds_or_handles_max": fds_max_sum,
                "asyncio_tasks_max": tasks_max_sum,
                "event_loop_lag": worst_lag,
            },
            "per_instance": inst_summaries,
        }
        thresholds_passed, threshold_failures, missing_metrics, eval_status = evaluate_scale_thresholds(result)
        result["thresholds_passed"] = thresholds_passed
        result["threshold_failures"] = threshold_failures
        result["missing_metrics"] = missing_metrics
        result["evaluation_status"] = eval_status
        return result
    finally:
        await asyncio.gather(*(c.stop() for c in all_clients), return_exceptions=True)
        await asyncio.gather(*(m.stop() for m in all_modems), return_exceptions=True)
        await asyncio.gather(*(col.stop() for col in collectors), return_exceptions=True)
        await asyncio.gather(*(s.stop() for s in suts), return_exceptions=True)


async def run_soak_test(
    generators: int = 500,
    *,
    units_per_port: int = 4,
    rtu_ratio: float = 0.5,
    duration_s: float = 86400.0,
    warmup_s: float = 300.0,
    checkpoint_interval_s: float = 60.0,
    fault_interval_s: float = 30.0,
    poll_interval_s: float = 1.0,
    seed: int = 20261210,
    checkpoint_file: Path | None = None,
    admission_port_count: int | None = None,
) -> dict:
    """Soak de longa duração (preparado para 24 h = 86.400 s; suporta dry-run curto).

    Amostra CPU/RSS/FDs/tarefas em 1 Hz, injeta falhas recorrentes determinísticas (seed fixa),
    grava checkpoints em JSONL e verifica o critério H12:
    crescimento de mediana RSS (1ª janela pós-warmup vs última janela) < 5% e 0 violações.
    """
    rng = random.Random(seed)
    # Em dry-run curto (< 600 s), ajusta automaticamente warmup/checkpoint para serem proporcionais
    effective_warmup_s = min(warmup_s, duration_s * 0.15)
    effective_ckpt_s = min(checkpoint_interval_s, max(2.0, duration_s / 5.0))
    effective_fault_s = min(fault_interval_s, max(2.0, duration_s / 4.0))

    topology = build_topology(generators, units_per_port=units_per_port, rtu_ratio=rtu_ratio)
    max_remote = max(cfg.remote_port for cfg in topology)
    # Por padrão, H12 exige número de portas de admissão igual ao número de portas do cenário (ex.: 500)
    effective_adm_count = len(topology) if admission_port_count is None else max(0, int(admission_port_count))
    adm_ports = [max_remote + 1 + i for i in range(effective_adm_count)]
    sut = IsolatedBridgeProcess(topology, bridge_timeout_s=2.0, admission_ports=adm_ports)
    try:
        sut_pid = await sut.start(ready_timeout_s=max(30.0, len(topology) * 0.25))
    except (RuntimeError, TimeoutError, OSError) as exc:
        err_text = str(exc)
        err_code = _classify_startup_error(err_text)
        err_last = err_text.strip().splitlines()[-1] if err_text.strip() else err_code
        await sut.stop()
        failed_result = {
            "scenario": f"soak-{generators}g-{int(duration_s)}s",
            "is_soak": True,
            "platform": platform.platform(),
            "python": platform.python_version(),
            "unix_control_socket_skipped": sut.unix_control_socket_skipped,
            "generators": generators,
            "ports": len(topology),
            "instances": 1,
            "admission_ports_configured": len(adm_ports),
            "admission_ports_active": 0,
            "duration_s": duration_s,
            "startup_failed": True,
            "startup_error_code": err_code,
            "startup_error_summary": err_last,
            "startup_error_detail": err_text[-1200:],
            "requests_total": 0,
            "responses_ok": 0,
            "integrity_violations": 0,
            "read_latency": summarize_ms([]),
            "process_metrics": {},
        }
        passed, failures, missing, eval_status = evaluate_scale_thresholds(failed_result)
        failed_result["thresholds_passed"] = passed
        failed_result["threshold_failures"] = failures
        failed_result["missing_metrics"] = missing
        failed_result["evaluation_status"] = eval_status
        return failed_result
    collector = ProcessMetricsCollector(pid=sut_pid, telemetry_file=sut.telemetry_file, interval_s=1.0)

    buses: list[ModbusBusSimulator] = []
    modems: list[ReverseTcpModem] = []
    clients: list[RapidClient] = []
    fault_events = 0

    try:
        for cfg in topology:
            bus = ModbusBusSimulator(cfg.remote_port, cfg.units, framing=cfg.framing, base_latency_ms=2.0)
            buses.append(bus)
            modems.append(ReverseTcpModem("127.0.0.1", cfg.remote_port, bus))
            clients.append(
                RapidClient(
                    "127.0.0.1",
                    cfg.remote_port,
                    cfg.local_port,
                    cfg.units,
                    poll_interval_s=poll_interval_s,
                    bus=bus,
                )
            )

        await asyncio.gather(*(m.start() for m in modems))
        await asyncio.gather(*(m.wait_connected(timeout=20.0) for m in modems))
        await collector.start()
        await asyncio.gather(*(c.start() for c in clients))

        start_mono = time.monotonic()
        end_mono = start_mono + duration_s
        next_ckpt = start_mono + effective_ckpt_s
        next_fault = start_mono + effective_fault_s

        while time.monotonic() < end_mono:
            now = time.monotonic()
            if now >= next_fault and modems:
                next_fault = now + effective_fault_s
                fault_events += 1
                idx = rng.randrange(len(modems))
                kind = fault_events % 3
                if kind == 0:
                    await modems[idx].drop_fin(pause_s=0.15)
                elif kind == 1:
                    unit = rng.choice(buses[idx].units)
                    buses[idx].set_fault(unit, UnitFaultRule(slow_ms=200.0, one_shot=True))
                else:
                    await modems[idx].drop_rst(pause_s=0.15)

            if now >= next_ckpt:
                next_ckpt = now + effective_ckpt_s
                if checkpoint_file is not None:
                    checkpoint_file.parent.mkdir(parents=True, exist_ok=True)
                    pm_now = collector.summary()
                    ckpt = {
                        "elapsed_s": round(now - start_mono, 1),
                        "requests_total": sum(c.stats.requests_sent for c in clients),
                        "responses_ok": sum(c.stats.responses_ok for c in clients),
                        "integrity_violations": sum(c.stats.integrity_violations for c in clients),
                        "fault_events": fault_events,
                        "rss_mb_end": pm_now["rss_mb_end"],
                        "fds_or_handles_end": pm_now["fds_or_handles_end"],
                        "asyncio_tasks_end": pm_now["asyncio_tasks_end"],
                    }
                    with open(checkpoint_file, "a", encoding="utf-8") as fh:
                        fh.write(json.dumps(ckpt, separators=(",", ":")) + "\n")

            await asyncio.sleep(0.5)

        await asyncio.gather(*(c.stop() for c in clients))
        await collector.stop()

        # Cálculo H12: mediana RSS da 1ª janela pós-warmup vs última janela
        post_warmup_rss = [
            s["rss_mb"]
            for s in collector.samples
            if s["rss_mb"] is not None and (s["ts"] - start_mono) >= effective_warmup_s
        ]
        rss_growth_pct: float | None = None
        if len(post_warmup_rss) >= 4:
            # 1ª hora vs última hora em 24h; em dry-run curto, 1º quarto vs último quarto
            win = max(2, min(3600, len(post_warmup_rss) // 4))
            first_med = statistics.median(post_warmup_rss[:win])
            last_med = statistics.median(post_warmup_rss[-win:])
            if first_med > 0:
                rss_growth_pct = round(((last_med - first_med) / first_med) * 100.0, 2)

        all_latencies = [lat for c in clients for lat in c.stats.latencies_ms]
        total_reqs = sum(c.stats.requests_sent for c in clients)
        total_ok = sum(c.stats.responses_ok for c in clients)
        total_viol = sum(c.stats.integrity_violations for c in clients)
        total_cancel_before = sum(c.stats.cancelled_before_write for c in clients)
        total_cancel_after = sum(c.stats.cancelled_after_write for c in clients)
        total_cancel_in_flight = sum(c.stats.cancelled_in_flight for c in clients)
        status_snapshot = sut.read_status()
        adm_act = len(status_snapshot.get("admissionPorts", []))
        offered_target = round(generators / poll_interval_s, 2) if poll_interval_s > 0 else 0.0

        result = {
            "scenario": f"soak-{generators}g-{int(duration_s)}s",
            "is_soak": True,
            "platform": platform.platform(),
            "python": platform.python_version(),
            "unix_control_socket_skipped": sut.unix_control_socket_skipped,
            "generators": generators,
            "ports": len(topology),
            "instances": 1,
            "admission_ports_configured": len(adm_ports),
            "admission_ports_active": adm_act,
            "duration_s": duration_s,
            "warmup_s": effective_warmup_s,
            "poll_interval_s": poll_interval_s,
            "base_latency_ms": 2.0,
            "offered_rate_target_req_s": offered_target,
            "seed": seed,
            "fault_events_injected": fault_events,
            "requests_total": total_reqs,
            "responses_ok": total_ok,
            "cancelled_before_write": total_cancel_before,
            "cancelled_after_write": total_cancel_after,
            "cancelled_in_flight": total_cancel_in_flight,
            "success_rate_pct": round((total_ok / total_reqs) * 100.0, 2) if total_reqs else 0.0,
            "throughput_req_per_s": round(total_reqs / duration_s, 2) if duration_s > 0 else 0.0,
            "offered_vs_achieved_ratio": round(
                ((total_reqs / duration_s) / offered_target), 4
            )
            if duration_s > 0 and offered_target > 0
            else 0.0,
            "integrity_violations": total_viol,
            "rss_growth_pct": rss_growth_pct,
            "rss_growth_passed": rss_growth_pct is not None and rss_growth_pct < 5.0,
            "h12_full_24h_compliant": duration_s >= 86400.0,
            "read_latency": summarize_ms(all_latencies),
            "process_metrics": collector.summary(),
        }
        passed, failures, missing, eval_status = evaluate_scale_thresholds(result)
        result["thresholds_passed"] = passed
        result["threshold_failures"] = failures
        result["missing_metrics"] = missing
        result["evaluation_status"] = eval_status
        return result
    finally:
        await asyncio.gather(*(c.stop() for c in clients), return_exceptions=True)
        await asyncio.gather(*(m.stop() for m in modems), return_exceptions=True)
        await collector.stop()
        await sut.stop()
