"""Cenários determinísticos do simulador da bridge (Etapas 1, 2 e 3)."""

from __future__ import annotations

import asyncio
import platform
import socket
import time

from .bridge_sut import IsolatedBridgeProcess, PortTopology
from .controller import ModbusBusSimulator, UnitFaultRule
from .metrics import ProcessMetricsCollector, summarize_ms
from .modem import ReverseTcpModem
from .rapid_client import RapidClient


def _find_free_base_port(port_count: int, local_offset: int = 10000) -> int:
    """Encontra uma porta base P tal que [P..P+port_count-1] e [P+offset..P+offset+port_count-1] estejam livres."""
    candidates = [35001, 36001, 37001, 38001, 39001, 40001, 41001, 42001]
    for base in candidates:
        if base + local_offset + port_count >= 65500:
            continue
        ok = True
        probe_ports = [base, base + port_count - 1, base + local_offset, base + local_offset + port_count - 1]
        for port in probe_ports:
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    s.bind(("127.0.0.1", port))
            except OSError:
                ok = False
                break
        if ok:
            return base
    raise RuntimeError(f"Sem faixa livre para {port_count} portas com offset {local_offset}")


def build_topology(
    generators: int,
    *,
    units_per_port: int = 2,
    rtu_ratio: float = 0.4,
    local_offset: int = 10000,
    base_port: int | None = None,
) -> list[PortTopology]:
    """Monta topologia determinística dividindo ``generators`` em portas TCP e RTU."""
    units_per_port = max(1, int(units_per_port))
    port_count = (generators + units_per_port - 1) // units_per_port
    start_port = base_port if base_port is not None else _find_free_base_port(port_count, local_offset)
    rtu_ports = int(round(port_count * rtu_ratio))

    topology: list[PortTopology] = []
    remaining = generators
    for idx in range(port_count):
        n_units = min(units_per_port, remaining)
        remaining -= n_units
        framing = "modbus_rtu" if idx < rtu_ports else "modbus_tcp"
        remote_port = start_port + idx
        topology.append(
            PortTopology(
                remote_port=remote_port,
                local_port=remote_port + local_offset,
                framing=framing,
                units=list(range(1, n_units + 1)),
            )
        )
    return topology


def _can_bind_secondary_loopback(ip: str = "127.0.0.2") -> bool:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind((ip, 0))
        return True
    except OSError:
        return False


def _classify_startup_error(message: str) -> str:
    lower = message.lower()
    if "256 portas de admissão" in lower or "ampla demais" in lower:
        return "RK05_ADMISSION_PORT_LIMIT"
    if "too many open files" in lower or "emfile" in lower:
        return "EMFILE_NOFILE_LIMIT"
    return "SUT_STARTUP_FAILED"


def evaluate_scale_thresholds(result: dict) -> tuple[bool, list[str], list[str], str]:
    """Aplica os limiares H08/H12 (FAB-0092) com rigor: métrica obrigatória ausente NUNCA passa.

    Retorna ``(passed, failures, missing_metrics, status)`` onde ``status`` é
    ``"PASSOU"``, ``"FALHOU"`` ou ``"NAO_MEDIDO"``.
    """
    failures: list[str] = []
    missing: list[str] = []

    if result.get("startup_failed"):
        code = result.get("startup_error_code") or "SUT_STARTUP_FAILED"
        failures.append(f"{code}: {result.get('startup_error_summary') or 'falha no boot da bridge'}")
        return False, failures, missing, "FALHOU"

    gens = int(result.get("generators") or 0)
    reqs = int(result.get("requests_total") or 0)
    if reqs <= 0:
        missing.append("requests_total=0 (nenhuma requisicao executada)")

    viol = result.get("integrity_violations")
    if viol is None:
        missing.append("integrity_violations ausente")
    elif int(viol) != 0:
        failures.append(f"integrity_violations={viol} (esperado 0)")

    succ = result.get("success_rate_pct")
    if succ is None:
        missing.append("success_rate_pct ausente")
    elif float(succ) < 99.9:
        failures.append(f"success_rate_pct={succ}% (< 99.9%)")

    offered = float(result.get("offered_rate_target_req_s") or 0.0)
    achieved = float(result.get("throughput_req_per_s") or 0.0)
    if offered <= 0:
        missing.append("offered_rate_target_req_s ausente")
    else:
        # H12 exige atingir a taxa-alvo definida (no patamar 500g: >= 500 req/s; nunca mascarar 475/s como ok!)
        min_required = max(offered, 500.0) if gens >= 500 else offered * 0.98
        if achieved < min_required:
            failures.append(
                f"throughput={achieved} req/s (< alvo={min_required} req/s; oferecido={offered} req/s)"
            )

    pm = result.get("process_metrics") or {}
    lag = pm.get("event_loop_lag") or {}
    lag_p95 = lag.get("p95_ms")
    lag_max = lag.get("max_ms")
    if lag_p95 is None:
        missing.append("event_loop_lag.p95_ms ausente")
    elif lag_p95 >= 20.0:
        failures.append(f"event_loop_lag.p95={lag_p95}ms (>= 20ms)")
    if lag_max is None:
        missing.append("event_loop_lag.max_ms ausente")
    elif lag_max >= 150.0:
        failures.append(f"event_loop_lag.max={lag_max}ms (>= 150ms)")

    rl = result.get("read_latency") or {}
    base_lat = float(result.get("base_latency_ms") or 0.0)
    p95_limit = 25.0 if gens <= 200 else 50.0
    p99_limit = 100.0 if gens <= 200 else 150.0
    if rl.get("p95_ms") is None:
        missing.append("read_latency.p95_ms ausente")
    elif (rl["p95_ms"] - base_lat) >= p95_limit:
        failures.append(f"overhead.p95={round(rl['p95_ms'] - base_lat, 2)}ms (>= {p95_limit}ms)")
    if rl.get("p99_ms") is None:
        missing.append("read_latency.p99_ms ausente")
    elif (rl["p99_ms"] - base_lat) >= p99_limit:
        failures.append(f"overhead.p99={round(rl['p99_ms'] - base_lat, 2)}ms (>= {p99_limit}ms)")

    cpu_limit = 30.0 if gens <= 50 else 80.0
    cpu_avg = pm.get("cpu_pct_avg")
    if cpu_avg is None:
        missing.append("cpu_pct_avg ausente")
    elif cpu_avg >= cpu_limit:
        failures.append(f"cpu_pct_avg={cpu_avg}% (>= {cpu_limit}%)")

    fds_max = pm.get("fds_or_handles_max")
    fd_limit = pm.get("fd_limit")
    if fds_max is None:
        missing.append("fds_or_handles_max ausente")
    if fd_limit is None or int(fd_limit) <= 0:
        if platform.system() == "Windows":
            missing.append("fd_limit ausente (limitacao Windows: sem RLIMIT_NOFILE POSIX)")
        else:
            missing.append("fd_limit ausente ou invalido (H12 exige limite efetivo de FDs positivo)")
    elif fds_max is not None and fds_max > int(int(fd_limit) * 0.75):
        failures.append(f"open_fds={fds_max} (> 75% de fd_limit={fd_limit})")

    ports = result.get("ports")
    adm_cfg = result.get("admission_ports_configured")
    adm_act = result.get("admission_ports_active")
    if ports is None or int(ports) <= 0:
        missing.append("ports ausente ou 0")
    if adm_cfg is None or int(adm_cfg) <= 0:
        missing.append("admission_ports_configured ausente ou 0 (H12 exige admissao ativa)")
    elif adm_act is None:
        missing.append("admission_ports_active ausente")
    else:
        required_adm = int(ports) if ports is not None and int(ports) > 0 else int(adm_cfg)
        if int(adm_cfg) < required_adm:
            failures.append(
                f"admission_ports_configured={adm_cfg} (< ports do cenario={required_adm}; H12 exige admissao plena)"
            )
        if int(adm_act) < required_adm:
            failures.append(
                f"admission_ports_active={adm_act} (< ports do cenario={required_adm})"
            )

    if result.get("is_soak"):
        dur = float(result.get("duration_s") or 0.0)
        if dur < 86400.0:
            missing.append(f"soak duration_s={dur} (< 86400s / 24h exigidos pelo H12)")
        rss_growth = result.get("rss_growth_pct")
        if rss_growth is None:
            missing.append("rss_growth_pct ausente no soak")
        elif float(rss_growth) >= 5.0:
            failures.append(f"rss_growth_pct={rss_growth}% (>= 5.0% no soak)")

    if failures:
        return False, failures, missing, "FALHOU"
    if missing:
        return False, failures, missing, "NAO_MEDIDO"
    return True, failures, missing, "PASSOU"


async def run_scale_scenario(
    generators: int,
    *,
    units_per_port: int = 2,
    rtu_ratio: float = 0.4,
    duration_s: float = 15.0,
    poll_interval_s: float = 0.5,
    base_latency_ms: float = 2.0,
    bridge_timeout_s: float = 2.0,
    admission_port_count: int = 4,
) -> dict:
    """Executa cenário de escala (22, 50, 200 ou 500 geradores) com admissão ativa contra a bridge real."""
    topology = build_topology(
        generators,
        units_per_port=units_per_port,
        rtu_ratio=rtu_ratio,
    )
    max_remote = max(cfg.remote_port for cfg in topology)
    admission_ports = [max_remote + 1 + i for i in range(max(0, int(admission_port_count)))]
    sut = IsolatedBridgeProcess(
        topology,
        bridge_timeout_s=bridge_timeout_s,
        admission_ports=admission_ports,
    )

    started_wall = time.monotonic()
    try:
        sut_pid = await sut.start(ready_timeout_s=max(30.0, len(topology) * 0.25))
    except (RuntimeError, TimeoutError, OSError) as exc:
        err_text = str(exc)
        err_code = _classify_startup_error(err_text)
        err_last_line = err_text.strip().splitlines()[-1] if err_text.strip() else err_code
        await sut.stop()
        failed_result = {
            "scenario": f"scale-{generators}g-{len(topology)}p",
            "platform": platform.platform(),
            "python": platform.python_version(),
            "unix_control_socket_skipped": sut.unix_control_socket_skipped,
            "generators": generators,
            "ports": len(topology),
            "admission_ports_configured": len(admission_ports),
            "admission_ports_active": 0,
            "startup_failed": True,
            "startup_error_code": err_code,
            "startup_error_summary": err_last_line,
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
    startup_s = round(time.monotonic() - started_wall, 3)

    collector = ProcessMetricsCollector(pid=sut_pid, telemetry_file=sut.telemetry_file, interval_s=0.5)
    modems: list[ReverseTcpModem] = []
    clients: list[RapidClient] = []

    try:
        for cfg in topology:
            bus = ModbusBusSimulator(
                cfg.remote_port,
                cfg.units,
                framing=cfg.framing,
                base_latency_ms=base_latency_ms,
            )
            modem = ReverseTcpModem("127.0.0.1", cfg.remote_port, bus)
            client = RapidClient(
                "127.0.0.1",
                cfg.remote_port,
                cfg.local_port,
                cfg.units,
                poll_interval_s=poll_interval_s,
                bus=bus,
            )
            modems.append(modem)
            clients.append(client)

        await asyncio.gather(*(m.start() for m in modems))
        connected_flags = await asyncio.gather(*(m.wait_connected(timeout=15.0) for m in modems))
        connected_count = sum(1 for ok in connected_flags if ok)

        await collector.start()
        await asyncio.gather(*(c.start() for c in clients))
        await asyncio.sleep(duration_s)

        await asyncio.gather(*(c.stop() for c in clients))
        await collector.stop()

        all_latencies: list[float] = []
        total_reqs = 0
        total_ok = 0
        total_0b = 0
        total_other_exc = 0
        total_timeouts = 0
        total_conn_err = 0
        total_cancel_before = 0
        total_cancel_after = 0
        total_cancel_in_flight = 0
        total_violations = 0
        violation_samples: list[str] = []

        for c in clients:
            all_latencies.extend(c.stats.latencies_ms)
            total_reqs += c.stats.requests_sent
            total_ok += c.stats.responses_ok
            total_0b += c.stats.exceptions_0b
            total_other_exc += c.stats.exceptions_other
            total_timeouts += c.stats.client_timeouts
            total_conn_err += c.stats.connection_errors
            total_cancel_before += c.stats.cancelled_before_write
            total_cancel_after += c.stats.cancelled_after_write
            total_cancel_in_flight += c.stats.cancelled_in_flight
            total_violations += c.stats.integrity_violations
            for sample in c.stats.violation_samples:
                if len(violation_samples) < 20:
                    violation_samples.append(sample)

        status_snapshot = sut.read_status()
        ports_status = status_snapshot.get("ports", [])
        admission_status = status_snapshot.get("admissionPorts", [])
        bridge_connected_ports = sum(1 for p in ports_status if p.get("connected"))
        bridge_timeouts = sum(int(p.get("timeouts") or 0) for p in ports_status)
        bridge_errors = sum(int(p.get("errors") or 0) for p in ports_status)
        offered_target = round(generators / poll_interval_s, 2) if poll_interval_s > 0 else 0.0

        result = {
            "scenario": f"scale-{generators}g-{len(topology)}p",
            "platform": platform.platform(),
            "python": platform.python_version(),
            "unix_control_socket_skipped": sut.unix_control_socket_skipped,
            "generators": generators,
            "ports": len(topology),
            "admission_ports_configured": len(admission_ports),
            "admission_ports_active": len(admission_status),
            "units_per_port": units_per_port,
            "rtu_ports": sum(1 for t in topology if t.framing == "modbus_rtu"),
            "tcp_ports": sum(1 for t in topology if t.framing == "modbus_tcp"),
            "duration_s": duration_s,
            "poll_interval_s": poll_interval_s,
            "base_latency_ms": base_latency_ms,
            "offered_rate_target_req_s": offered_target,
            "sut_startup_s": startup_s,
            "modems_connected": connected_count,
            "bridge_reported_connected_ports": bridge_connected_ports,
            "requests_total": total_reqs,
            "responses_ok": total_ok,
            "success_rate_pct": round((total_ok / total_reqs) * 100.0, 2) if total_reqs else 0.0,
            "throughput_req_per_s": round(total_reqs / duration_s, 2) if duration_s > 0 else 0.0,
            "offered_vs_achieved_ratio": round(
                ((total_reqs / duration_s) / offered_target), 4
            )
            if duration_s > 0 and offered_target > 0
            else 0.0,
            "goodput_ok_per_s": round(total_ok / duration_s, 2) if duration_s > 0 else 0.0,
            "exceptions_0b": total_0b,
            "exceptions_other": total_other_exc,
            "client_timeouts": total_timeouts,
            "client_conn_errors": total_conn_err,
            "cancelled_before_write": total_cancel_before,
            "cancelled_after_write": total_cancel_after,
            "cancelled_in_flight": total_cancel_in_flight,
            "bridge_timeouts": bridge_timeouts,
            "bridge_errors": bridge_errors,
            "integrity_violations": total_violations,
            "violation_samples": violation_samples,
            "windows_limitations": (
                [
                    "AF_UNIX control socket pulado (asyncio.start_unix_server indisponivel no Windows)",
                    "fd_limit POSIX (RLIMIT_NOFILE) indisponivel no Windows; validar H12 FDs em Linux",
                ]
                if platform.system() == "Windows"
                else []
            ),
            "read_latency": summarize_ms(all_latencies),
            "process_metrics": collector.summary(),
        }
        thresholds_passed, threshold_failures, missing_metrics, eval_status = evaluate_scale_thresholds(result)
        result["thresholds_passed"] = thresholds_passed
        result["threshold_failures"] = threshold_failures
        result["missing_metrics"] = missing_metrics
        result["evaluation_status"] = eval_status
        return result
    finally:
        await asyncio.gather(*(c.stop() for c in clients), return_exceptions=True)
        await asyncio.gather(*(m.stop() for m in modems), return_exceptions=True)
        await collector.stop()
        await sut.stop()


async def run_fault_injection_suite() -> dict:
    """Etapa 2: bateria determinística de injeção de falhas em TCP real contra a bridge."""
    # 2 portas: 1 Modbus TCP (4 units) + 1 Modbus RTU (4 units)
    base_port = _find_free_base_port(2, 10000)
    tcp_cfg = PortTopology(remote_port=base_port, local_port=base_port + 10000, framing="modbus_tcp", units=[1, 2, 3, 4])
    rtu_cfg = PortTopology(remote_port=base_port + 1, local_port=base_port + 10001, framing="modbus_rtu", units=[1, 2, 3, 4])
    topology = [tcp_cfg, rtu_cfg]

    sut = IsolatedBridgeProcess(
        topology,
        bridge_timeout_s=0.8,
        replace_active_after_s=5,
        connect_rate_limit=15,
        rtu_quiet_ms=100,
        unit_backoff_base_s=0.5,
        admission_ports=[base_port + 2, base_port + 3],
    )
    sut_pid = await sut.start(ready_timeout_s=20.0)
    collector = ProcessMetricsCollector(pid=sut_pid, telemetry_file=sut.telemetry_file, interval_s=0.5)

    tcp_bus = ModbusBusSimulator(tcp_cfg.remote_port, tcp_cfg.units, framing="modbus_tcp", base_latency_ms=2.0)
    rtu_bus = ModbusBusSimulator(rtu_cfg.remote_port, rtu_cfg.units, framing="modbus_rtu", base_latency_ms=2.0)
    tcp_modem = ReverseTcpModem("127.0.0.1", tcp_cfg.remote_port, tcp_bus, reconnect_delay_s=0.15)
    rtu_modem = ReverseTcpModem("127.0.0.1", rtu_cfg.remote_port, rtu_bus, reconnect_delay_s=0.15)
    tcp_client = RapidClient(
        "127.0.0.1",
        tcp_cfg.remote_port,
        tcp_cfg.local_port,
        tcp_cfg.units,
        request_timeout_s=5.0,
        bus=tcp_bus,
    )
    rtu_client = RapidClient(
        "127.0.0.1",
        rtu_cfg.remote_port,
        rtu_cfg.local_port,
        rtu_cfg.units,
        request_timeout_s=5.0,
        bus=rtu_bus,
    )

    checks: dict[str, dict] = {}

    try:
        await asyncio.gather(tcp_modem.start(), rtu_modem.start())
        assert await tcp_modem.wait_connected(10.0), "modem TCP não conectou"
        assert await rtu_modem.wait_connected(10.0), "modem RTU não conectou"
        await collector.start()

        # 0. Sanidade inicial + bloqueio de escrita FC06
        st_tcp, _, _ = await tcp_client.read_once(1, 3, 1000, 4)
        st_rtu, _, _ = await rtu_client.read_once(1, 3, 1000, 4)
        wr_tcp_ok, wr_tcp_pdu = await tcp_client.probe_write_blocked(1)
        wr_rtu_ok, wr_rtu_pdu = await rtu_client.probe_write_blocked(1)
        checks["00_nominal_and_readonly_fc06"] = {
            "passed": st_tcp == "ok" and st_rtu == "ok" and wr_tcp_ok and wr_rtu_ok,
            "tcp_read": st_tcp,
            "rtu_read": st_rtu,
            "fc06_blocked_tcp": wr_tcp_ok,
            "fc06_blocked_rtu": wr_rtu_ok,
            "fc06_pdu_hex": wr_tcp_pdu.hex(),
        }

        # 1. Controladora lenta (abaixo do timeout)
        tcp_bus.set_fault(2, UnitFaultRule(slow_ms=250.0, one_shot=True))
        rtu_bus.set_fault(2, UnitFaultRule(slow_ms=250.0, one_shot=True))
        st_tcp, lat_tcp, _ = await tcp_client.read_once(2, 3, 1000, 4)
        st_rtu, lat_rtu, _ = await rtu_client.read_once(2, 3, 1000, 4)
        checks["01_slow_controller_250ms"] = {
            "passed": st_tcp == "ok" and st_rtu == "ok" and lat_tcp >= 200.0 and lat_rtu >= 200.0,
            "tcp": {"status": st_tcp, "latency_ms": round(lat_tcp, 2)},
            "rtu": {"status": st_rtu, "latency_ms": round(lat_rtu, 2)},
        }

        # 2. Unit mudo: isolamento dos demais Units no mesmo barramento
        tcp_bus.set_fault(4, UnitFaultRule(mute=True))
        rtu_bus.set_fault(4, UnitFaultRule(mute=True))
        st_tcp_mute, _, _ = await tcp_client.read_once(4, 3, 1000, 4)
        st_tcp_ok, _, _ = await tcp_client.read_once(1, 3, 1000, 4)
        st_rtu_mute, _, _ = await rtu_client.read_once(4, 3, 1000, 4)
        st_rtu_ok, _, _ = await rtu_client.read_once(1, 3, 1000, 4)
        tcp_bus.set_fault(4, None)
        rtu_bus.set_fault(4, None)
        checks["02_unit_mute_isolation"] = {
            "passed": (
                st_tcp_mute == "exception:0x0b"
                and st_tcp_ok == "ok"
                and st_rtu_mute == "exception:0x0b"
                and st_rtu_ok == "ok"
            ),
            "tcp_muted_unit": st_tcp_mute,
            "tcp_healthy_unit": st_tcp_ok,
            "rtu_muted_unit": st_rtu_mute,
            "rtu_healthy_unit": st_rtu_ok,
        }

        # 3. Frame concatenado de outro Unit no mesmo write() (A02 em TCP real)
        rtu_bus.set_fault(1, UnitFaultRule(concat_other_unit=3, one_shot=True))
        tcp_bus.set_fault(1, UnitFaultRule(concat_other_unit=3, one_shot=True))
        st_rtu_cat, _, _ = await rtu_client.read_once(1, 3, 1000, 4)
        st_tcp_cat, _, _ = await tcp_client.read_once(1, 3, 1000, 4)
        checks["03_concatenated_other_unit_frame"] = {
            "passed": st_rtu_cat == "ok" and st_tcp_cat == "ok",
            "rtu_status": st_rtu_cat,
            "tcp_status": st_tcp_cat,
        }

        # 4. Frame fragmentado (chunks de 2 bytes com 10 ms de pausa)
        rtu_bus.set_fault(2, UnitFaultRule(fragment_bytes=2, fragment_delay_ms=10.0, one_shot=True))
        tcp_bus.set_fault(2, UnitFaultRule(fragment_bytes=2, fragment_delay_ms=10.0, one_shot=True))
        st_rtu_frag, _, _ = await rtu_client.read_once(2, 3, 1000, 4)
        st_tcp_frag, _, _ = await tcp_client.read_once(2, 3, 1000, 4)
        checks["04_fragmented_bytes_2b"] = {
            "passed": st_rtu_frag == "ok" and st_tcp_frag == "ok",
            "rtu_status": st_rtu_frag,
            "tcp_status": st_tcp_frag,
        }

        # 5. Exceção Modbus legítima (0x83 / 0x02) repassada sem derrubar sessão
        tcp_bus.set_fault(3, UnitFaultRule(modbus_exception=0x02, one_shot=True))
        rtu_bus.set_fault(3, UnitFaultRule(modbus_exception=0x02, one_shot=True))
        st_tcp_exc, _, _ = await tcp_client.read_once(3, 3, 1000, 4)
        st_rtu_exc, _, _ = await rtu_client.read_once(3, 3, 1000, 4)
        st_tcp_after, _, _ = await tcp_client.read_once(3, 3, 1000, 4)
        st_rtu_after, _, _ = await rtu_client.read_once(3, 3, 1000, 4)
        checks["05_modbus_exception_passthrough"] = {
            "passed": (
                st_tcp_exc == "exception:0x02"
                and st_rtu_exc == "exception:0x02"
                and st_tcp_after == "ok"
                and st_rtu_after == "ok"
            ),
            "tcp": [st_tcp_exc, st_tcp_after],
            "rtu": [st_rtu_exc, st_rtu_after],
        }

        # 6. Resposta duplicada no MESMO Unit e MESMO endereço (oráculo de época 1:1 detectaria duplicata entregue!)
        tcp_bus.set_fault(1, UnitFaultRule(duplicate=True, one_shot=True))
        rtu_bus.set_fault(1, UnitFaultRule(duplicate=True, one_shot=True))
        st_tcp_d1, _, _ = await tcp_client.read_once(1, 3, 1000, 4)
        st_rtu_d1, _, _ = await rtu_client.read_once(1, 3, 1000, 4)
        await asyncio.sleep(0.05)
        # Mesmo Unit 1 e mesmo endereço 1000: só passa se época for estritamente NOVA!
        st_tcp_d2, _, _ = await tcp_client.read_once(1, 3, 1000, 4)
        st_rtu_d2, _, _ = await rtu_client.read_once(1, 3, 1000, 4)
        checks["06_duplicate_response"] = {
            "passed": (
                st_tcp_d1 == "ok"
                and st_tcp_d2 == "ok"
                and st_rtu_d1 == "ok"
                and st_rtu_d2 == "ok"
                and tcp_client.stats.integrity_violations == 0
                and rtu_client.stats.integrity_violations == 0
            ),
            "tcp": [st_tcp_d1, st_tcp_d2],
            "rtu": [st_rtu_d1, st_rtu_d2],
        }

        # 7. Resposta atrasada / órfã após timeout (A01/H01/H02: exige RECUPERAÇÃO REAL "ok" com época nova!)
        # Injeta atraso > bridge_timeout (0.8s); a resposta atrasada chega com a época antiga
        tcp_bus.set_fault(2, UnitFaultRule(delayed_ms=1050.0, one_shot=True))
        rtu_bus.set_fault(2, UnitFaultRule(delayed_ms=1050.0, one_shot=True))
        st_tcp_t1, _, _ = await tcp_client.read_once(2, 3, 1000, 4)
        st_rtu_t1, _, _ = await rtu_client.read_once(2, 3, 1000, 4)
        await asyncio.sleep(0.6)  # resposta atrasada chega no buffer TCP e backoff de 0.5s expira
        # Aguarda recuperação real (com 0 violações de época antiga): nunca aprova duas exceções 0x0B!
        tcp_recovered = False
        rtu_recovered = False
        tcp_seq_states = [st_tcp_t1]
        rtu_seq_states = [st_rtu_t1]
        rec_deadline = time.monotonic() + 6.0
        while time.monotonic() < rec_deadline and (not tcp_recovered or not rtu_recovered):
            if not tcp_recovered:
                st, _, _ = await tcp_client.read_once(2, 3, 1000, 4)
                tcp_seq_states.append(st)
                if st == "ok":
                    tcp_recovered = True
            if not rtu_recovered:
                st, _, _ = await rtu_client.read_once(2, 3, 1000, 4)
                rtu_seq_states.append(st)
                if st == "ok":
                    rtu_recovered = True
            if not tcp_recovered or not rtu_recovered:
                await asyncio.sleep(0.25)
        checks["07_delayed_orphan_zero_swap"] = {
            "passed": (
                st_tcp_t1 == "exception:0x0b"
                and st_rtu_t1 == "exception:0x0b"
                and tcp_recovered
                and rtu_recovered
                and tcp_client.stats.integrity_violations == 0
                and rtu_client.stats.integrity_violations == 0
            ),
            "tcp_sequence": tcp_seq_states,
            "rtu_sequence": rtu_seq_states,
            "tcp_recovered_new_epoch": tcp_recovered,
            "rtu_recovered_new_epoch": rtu_recovered,
            "integrity_violations": tcp_client.stats.integrity_violations + rtu_client.stats.integrity_violations,
        }

        # 8. CRC errado no RTU (nunca entrega dado corrompido)
        rtu_bus.set_fault(3, UnitFaultRule(bad_crc=True, one_shot=True))
        st_rtu_crc, _, _ = await rtu_client.read_once(3, 3, 1000, 4)
        checks["08_rtu_bad_crc_rejected"] = {
            "passed": st_rtu_crc == "exception:0x0b" and rtu_client.stats.integrity_violations == 0,
            "rtu_status": st_rtu_crc,
            "integrity_violations": rtu_client.stats.integrity_violations,
        }

        # 9. Queda FIN e RST + medição de recuperação (evidencia L01 se existir)
        await tcp_modem.drop_fin(pause_s=0.15)
        await rtu_modem.drop_rst(pause_s=0.15)
        t_drop = time.monotonic()
        # Aguarda reconexão dos modems e conclusão de accept_remote na bridge
        await asyncio.gather(tcp_modem.wait_connected(5.0), rtu_modem.wait_connected(5.0))
        await asyncio.sleep(0.08)
        t_reconn = time.monotonic()
        # Mede tempo até 1ª leitura OK após reconexão (máx 6 s)
        tcp_rec_s: float | None = None
        rtu_rec_s: float | None = None
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline and (tcp_rec_s is None or rtu_rec_s is None):
            if tcp_rec_s is None:
                st, _, _ = await tcp_client.read_once(1, 3, 1000, 4)
                if st == "ok":
                    tcp_rec_s = round(time.monotonic() - t_reconn, 3)
            if rtu_rec_s is None:
                st, _, _ = await rtu_client.read_once(1, 3, 1000, 4)
                if st == "ok":
                    rtu_rec_s = round(time.monotonic() - t_reconn, 3)
            await asyncio.sleep(0.1)
        checks["09_fin_rst_recovery"] = {
            "passed": tcp_rec_s is not None and rtu_rec_s is not None,
            "tcp_fin_recovery_s": tcp_rec_s,
            "rtu_rst_recovery_s": rtu_rec_s,
            "reconnect_elapsed_s": round(t_reconn - t_drop, 3),
        }

        # 10. Half-open TCP + troca de IP (testa RK45 e REPLACE_ACTIVE_AFTER=5s)
        can_127_2 = _can_bind_secondary_loopback("127.0.0.2")
        await tcp_modem.enter_half_open()
        # Dispara 1 leitura na sessão morta -> deve dar timeout (0x0B)
        st_half, _, _ = await tcp_client.read_once(1, 3, 1000, 4)
        half_ip_recovery_s: float | None = None
        if can_127_2:
            # Usa intervalo de 0.8s para não estourar CONNECT_RATE_LIMIT durante a janela REPLACE_ACTIVE_AFTER=5s
            prev_delay = tcp_modem.reconnect_delay_s
            tcp_modem.reconnect_delay_s = 0.8
            await tcp_modem.reconnect_from_ip("127.0.0.2")
            t_ip = time.monotonic()
            deadline = t_ip + 9.0
            while time.monotonic() < deadline:
                st, _, _ = await tcp_client.read_once(1, 3, 1000, 4)
                if st == "ok":
                    half_ip_recovery_s = round(time.monotonic() - t_ip, 3)
                    break
                await asyncio.sleep(0.25)
            tcp_modem.reconnect_delay_s = prev_delay
            await tcp_modem.reconnect_from_ip("127.0.0.1")
        else:
            await tcp_modem.release_half_open()
        checks["10_half_open_and_ip_change"] = {
            "passed": st_half == "exception:0x0b" and (half_ip_recovery_s is not None or not can_127_2),
            "half_open_read_status": st_half,
            "secondary_loopback_127_0_0_2_supported": can_127_2,
            "recovery_after_ip_change_s": half_ip_recovery_s,
        }

        # 11. Rajada de reconexão (testa CONNECT_RATE_LIMIT=15/min)
        accepted, rejected = await tcp_modem.reconnect_burst(count=22, interval_s=0.01)
        checks["11_reconnect_burst_rate_limit"] = {
            "passed": rejected > 0,
            "burst_attempts": 22,
            "accepted": accepted,
            "rejected_by_bridge": rejected,
        }

        await collector.stop()
        total_violations = tcp_client.stats.integrity_violations + rtu_client.stats.integrity_violations
        return {
            "scenario": "fault-injection-suite",
            "platform": platform.platform(),
            "python": platform.python_version(),
            "unix_control_socket_skipped": sut.unix_control_socket_skipped,
            "all_passed": all(c["passed"] for c in checks.values()) and total_violations == 0,
            "integrity_violations": total_violations,
            "violation_samples": tcp_client.stats.violation_samples + rtu_client.stats.violation_samples,
            "checks": checks,
            "process_metrics": collector.summary(),
        }
    finally:
        await asyncio.gather(tcp_client.stop(), rtu_client.stop(), return_exceptions=True)
        await asyncio.gather(tcp_modem.stop(), rtu_modem.stop(), return_exceptions=True)
        await collector.stop()
        await sut.stop()
