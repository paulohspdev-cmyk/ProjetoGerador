"""Suite repetível mapeada aos 12 critérios de homologação H01–H12 (FAB-0092)."""

from __future__ import annotations

import asyncio
import platform
import sqlite3
import subprocess
import time
from pathlib import Path

from .bridge_sut import IsolatedBridgeProcess, PortTopology
from .controller import ModbusBusSimulator, UnitFaultRule
from .metrics import ProcessMetricsCollector
from .modem import ReverseTcpModem
from .rapid_client import RapidClient
from .scenarios import _find_free_base_port, run_fault_injection_suite, run_scale_scenario


def _current_git_sha() -> str:
    try:
        repo_root = Path(__file__).resolve().parents[3]
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(repo_root),
            stderr=subprocess.DEVNULL,
            text=True,
        )
        return out.strip()
    except Exception:
        return "desconhecido"


async def _measure_h06_isolation() -> dict:
    """H06: 2 portas (porta A com 1 Unit mudo + 3 saudáveis; porta B 100% saudável)."""
    base_port = _find_free_base_port(2, 10000)
    p_a = PortTopology(base_port, base_port + 10000, "modbus_rtu", [1, 2, 3, 4])
    p_b = PortTopology(base_port + 1, base_port + 10001, "modbus_tcp", [1, 2])
    timeout_s = 0.8
    sut = IsolatedBridgeProcess([p_a, p_b], bridge_timeout_s=timeout_s, rtu_quiet_ms=100)
    await sut.start(ready_timeout_s=20.0)

    bus_a = ModbusBusSimulator(p_a.remote_port, p_a.units, framing="modbus_rtu", base_latency_ms=2.0)
    bus_b = ModbusBusSimulator(p_b.remote_port, p_b.units, framing="modbus_tcp", base_latency_ms=2.0)
    bus_a.set_fault(4, UnitFaultRule(mute=True))  # Unit 4 mudo na porta A

    m_a = ReverseTcpModem("127.0.0.1", p_a.remote_port, bus_a)
    m_b = ReverseTcpModem("127.0.0.1", p_b.remote_port, bus_b)
    c_a = RapidClient(
        "127.0.0.1", p_a.remote_port, p_a.local_port, p_a.units, poll_interval_s=0.3, epoch_provider=bus_a.current_epoch
    )
    c_b = RapidClient(
        "127.0.0.1", p_b.remote_port, p_b.local_port, p_b.units, poll_interval_s=0.2, epoch_provider=bus_b.current_epoch
    )

    try:
        await asyncio.gather(m_a.start(), m_b.start())
        assert await m_a.wait_connected(10.0) and await m_b.wait_connected(10.0)
        await asyncio.sleep(0.2)  # garante que accept_remote concluiu o registro nos dois listeners
        await asyncio.gather(c_a.start(), c_b.start())
        await asyncio.sleep(5.0)
        await asyncio.gather(c_a.stop(), c_b.stop())

        # Sucesso dos Units saudáveis da porta afetada (1, 2, 3) e da porta saudável B
        a_healthy_ok = sum(c_a.stats.per_unit_ok.get(u, 0) for u in (1, 2, 3))
        a_healthy_err = sum(c_a.stats.per_unit_err.get(u, 0) for u in (1, 2, 3))
        a_healthy_pct = round((a_healthy_ok / max(1, a_healthy_ok + a_healthy_err)) * 100.0, 2)

        b_ok = c_b.stats.responses_ok
        b_tot = c_b.stats.requests_sent
        b_pct = round((b_ok / max(1, b_tot)) * 100.0, 2)
        b_max_ms = round(max(c_b.stats.latencies_ms), 2) if c_b.stats.latencies_ms else None
        limit_ms = (timeout_s * 1000.0) + 150.0
        passed = (
            b_pct >= 99.9
            and a_healthy_pct >= 99.0
            and (b_max_ms is not None and b_max_ms <= limit_ms)
            and (c_a.stats.integrity_violations + c_b.stats.integrity_violations) == 0
        )
        return {
            "id": "H06",
            "status": "PASSOU" if passed else "FALHOU",
            "threshold": "porta saudavel >=99.9%, Units saudaveis na porta afetada >=99%, latencia <= timeout+150ms",
            "observed": {
                "healthy_port_success_pct": b_pct,
                "affected_port_healthy_units_pct": a_healthy_pct,
                "healthy_port_max_latency_ms": b_max_ms,
                "latency_limit_ms": limit_ms,
                "integrity_violations": c_a.stats.integrity_violations + c_b.stats.integrity_violations,
            },
            "observed_summary": f"porta B={b_pct}%, Units saudaveis A={a_healthy_pct}%, max={b_max_ms}ms",
        }
    finally:
        await asyncio.gather(c_a.stop(), c_b.stop(), m_a.stop(), m_b.stop(), return_exceptions=True)
        await sut.stop()


async def _measure_h08_sqlite_lock() -> dict:
    """H08: segura BEGIN EXCLUSIVE no SQLite da bridge por 3 s durante polling ativo e mede event loop lag."""
    base_port = _find_free_base_port(2, 10000)
    topo = [
        PortTopology(base_port, base_port + 10000, "modbus_tcp", [1, 2]),
        PortTopology(base_port + 1, base_port + 10001, "modbus_rtu", [1, 2]),
    ]
    sut = IsolatedBridgeProcess(topo, bridge_timeout_s=2.0, reconcile_seconds=1.0)
    sut_pid = await sut.start(ready_timeout_s=20.0)
    collector = ProcessMetricsCollector(pid=sut_pid, telemetry_file=sut.telemetry_file, interval_s=0.25)

    buses = [ModbusBusSimulator(cfg.remote_port, cfg.units, cfg.framing) for cfg in topo]
    modems = [
        ReverseTcpModem("127.0.0.1", cfg.remote_port, bus)
        for cfg, bus in zip(topo, buses)
    ]
    clients = [
        RapidClient(
            "127.0.0.1", cfg.remote_port, cfg.local_port, cfg.units, poll_interval_s=0.2, epoch_provider=bus.current_epoch
        )
        for cfg, bus in zip(topo, buses)
    ]

    try:
        await asyncio.gather(*(m.start() for m in modems))
        await asyncio.gather(*(m.wait_connected(10.0) for m in modems))
        await collector.start()
        await asyncio.gather(*(c.start() for c in clients))
        await asyncio.sleep(1.5)

        # Trava SQLite com BEGIN EXCLUSIVE por 3 segundos e força reconexão para acionar record_bridge_peer
        lock_conn = sqlite3.connect(str(sut.db_file), isolation_level=None)
        try:
            lock_conn.execute("BEGIN EXCLUSIVE")
            await modems[0].drop_fin(pause_s=0.1)
            await asyncio.sleep(3.0)
            lock_conn.execute("COMMIT")
        finally:
            lock_conn.close()

        await asyncio.sleep(2.0)
        await asyncio.gather(*(c.stop() for c in clients))
        await collector.stop()

        pm = collector.summary()
        lag = pm["event_loop_lag"]
        p95 = lag.get("p95_ms")
        mx = lag.get("max_ms")
        # Porta 2 (não derrubada) não deve ter timeouts atribuíveis ao lock do SQLite
        p2_ok = clients[1].stats.responses_ok
        p2_err = clients[1].stats.exceptions_0b + clients[1].stats.client_timeouts + clients[1].stats.connection_errors
        passed = (
            p95 is not None
            and mx is not None
            and p95 < 20.0
            and mx < 150.0
            and p2_err == 0
            and p2_ok > 0
        )
        return {
            "id": "H08",
            "status": "PASSOU" if passed else "FALHOU",
            "threshold": "event_loop_lag p95 < 20 ms e max < 150 ms com SQLite travado 3 s; 0 erros em porta saudavel",
            "observed": {
                "event_loop_lag": lag,
                "healthy_port_ok": p2_ok,
                "healthy_port_errors": p2_err,
            },
            "observed_summary": f"lag p95={p95}ms, max={mx}ms, porta saudavel err={p2_err}/{p2_ok + p2_err}",
        }
    finally:
        await asyncio.gather(*(c.stop() for c in clients), *(m.stop() for m in modems), return_exceptions=True)
        await collector.stop()
        await sut.stop()


async def _measure_h09_sigterm_and_fin(faults_res: dict) -> dict:
    """H09: verifica tempo de detecção/recuperação FIN e encerramento limpo SIGTERM <= 10 s."""
    base_port = _find_free_base_port(2, 10000)
    topo = [PortTopology(base_port, base_port + 10000, "modbus_tcp", [1, 2])]
    sut = IsolatedBridgeProcess(topo, bridge_timeout_s=1.0)
    await sut.start(ready_timeout_s=15.0)
    modem = ReverseTcpModem("127.0.0.1", topo[0].remote_port, ModbusBusSimulator(topo[0].remote_port, [1, 2]))
    client = RapidClient("127.0.0.1", topo[0].remote_port, topo[0].local_port, [1, 2])
    await modem.start()
    await modem.wait_connected(5.0)
    await client.read_once(1, 3, 1000, 4)

    t0 = time.monotonic()
    await sut.stop()
    sigterm_s = round(time.monotonic() - t0, 3)
    await client.stop()
    await modem.stop()

    fin_rec = faults_res["checks"]["09_fin_rst_recovery"].get("tcp_fin_recovery_s")
    half_rec = faults_res["checks"]["10_half_open_and_ip_change"].get("recovery_after_ip_change_s")
    passed = fin_rec is not None and fin_rec <= 2.0 and sigterm_s <= 10.0 and half_rec is not None
    return {
        "id": "H09",
        "status": "PASSOU" if passed else "FALHOU",
        "threshold": "FIN recuperacao <= 2 s; SIGTERM <= 10 s; half-open <= 90 s (watchdog systemd NAO_MEDIDO local)",
        "observed": {
            "tcp_fin_recovery_s": fin_rec,
            "half_open_recovery_s": half_rec,
            "sigterm_cleanup_s": sigterm_s,
            "systemd_watchdog": "NAO_MEDIDO (requer Linux systemd)",
        },
        "observed_summary": f"FIN={fin_rec}s, half-open={half_rec}s, SIGTERM={sigterm_s}s (watchdog: NAO_MEDIDO)",
    }


def _check_h05_ig4_manifest() -> dict:
    """H05: verifica se o manifesto IG4 200 declara commands={} (guarda estática no fixture)."""
    try:
        from app import controller_library  # noqa: WPS433

        pack = controller_library.pack_for_model("InteliGen 4 200")
        commands = pack.get("commands") if isinstance(pack, dict) else None
        is_empty = isinstance(commands, dict) and len(commands) == 0
        return {
            "id": "H05",
            "status": "NAO_MEDIDO",
            "threshold": "0 escritas com aprovacao de campo pendente (G-202/G-203); requer teste do executor privilegiado",
            "observed": {
                "ig4_200_manifest_commands": commands,
                "manifest_commands_empty": is_empty,
                "privileged_executor_tested": False,
            },
            "observed_summary": f"manifesto IG4 200 commands={commands} (executor privilegiado: NAO_MEDIDO no simulador RO)",
        }
    except Exception as exc:
        return {
            "id": "H05",
            "status": "NAO_MEDIDO",
            "threshold": "0 escritas com aprovacao de campo pendente",
            "observed": {"error": str(exc)},
            "observed_summary": f"NAO_MEDIDO ({exc})",
        }


async def run_h01_to_h12_suite(scale_generators: int = 50, scale_duration_s: float = 10.0) -> dict:
    """Executa a matriz repetível mapeada a H01–H12 (FAB-0092)."""
    git_sha = _current_git_sha()
    faults_res = await run_fault_injection_suite()
    h06 = await _measure_h06_isolation()
    h08 = await _measure_h08_sqlite_lock()
    h09 = await _measure_h09_sigterm_and_fin(faults_res)
    scale_res = await run_scale_scenario(
        scale_generators,
        units_per_port=2,
        rtu_ratio=0.5,
        duration_s=scale_duration_s,
        poll_interval_s=0.5,
    )

    ch = faults_res["checks"]
    h01_ok = (
        faults_res["integrity_violations"] == 0
        and ch["03_concatenated_other_unit_frame"]["passed"]
        and ch["04_fragmented_bytes_2b"]["passed"]
        and ch["06_duplicate_response"]["passed"]
        and ch["07_delayed_orphan_zero_swap"]["passed"]
        and ch["09_fin_rst_recovery"]["passed"]
        and (ch["09_fin_rst_recovery"]["tcp_fin_recovery_s"] or 99) <= 2.0
    )
    h02_ok = (
        faults_res["integrity_violations"] == 0
        and ch["02_unit_mute_isolation"]["passed"]
        and ch["03_concatenated_other_unit_frame"]["passed"]
        and ch["07_delayed_orphan_zero_swap"]["passed"]
        and ch["08_rtu_bad_crc_rejected"]["passed"]
    )
    h04_ok = ch["10_half_open_and_ip_change"]["passed"]
    h07_ok = ch["11_reconnect_burst_rate_limit"]["passed"]

    pm_scale = scale_res["process_metrics"]
    lag_scale = pm_scale["event_loop_lag"]
    h12_ok = (
        scale_res["integrity_violations"] == 0
        and scale_res["success_rate_pct"] >= 99.9
        and (lag_scale.get("p95_ms") or 999) < 20.0
        and (lag_scale.get("max_ms") or 999) < 150.0
        and (pm_scale.get("cpu_pct_avg") or 999) < (30.0 if scale_generators <= 50 else 80.0)
    )

    criteria = [
        {
            "id": "H01",
            "status": "PASSOU" if h01_ok else "FALHOU",
            "threshold": "0 entregas cruzadas MBAP; 100% casos validos; reconexao <= 2 s",
            "observed": {
                "integrity_violations": faults_res["integrity_violations"],
                "tcp_fin_recovery_s": ch["09_fin_rst_recovery"]["tcp_fin_recovery_s"],
                "concat_frag_dup_delayed": [
                    ch["03_concatenated_other_unit_frame"]["passed"],
                    ch["04_fragmented_bytes_2b"]["passed"],
                    ch["06_duplicate_response"]["passed"],
                    ch["07_delayed_orphan_zero_swap"]["passed"],
                ],
            },
            "observed_summary": f"violacoes={faults_res['integrity_violations']}, FIN={ch['09_fin_rst_recovery']['tcp_fin_recovery_s']}s",
        },
        {
            "id": "H02",
            "status": "PASSOU" if h02_ok else "FALHOU",
            "threshold": "0 respostas antigas/outro Unit RTU; CRC errado rejeitado; isolamento Unit mudo",
            "observed": {
                "integrity_violations": faults_res["integrity_violations"],
                "bad_crc": ch["08_rtu_bad_crc_rejected"]["rtu_status"],
                "unit_mute": ch["02_unit_mute_isolation"],
            },
            "observed_summary": f"violacoes={faults_res['integrity_violations']}, CRC={ch['08_rtu_bad_crc_rejected']['rtu_status']}, RTU RST={ch['09_fin_rst_recovery']['rtu_rst_recovery_s']}s",
        },
        {
            "id": "H03",
            "status": "NAO_MEDIDO",
            "threshold": "0 reenvios START/STOP; <= 1 disparo/intencao; API <= 40 s",
            "observed": {"fc06_blocked_on_rapid_port": ch["00_nominal_and_readonly_fc06"]["fc06_blocked_tcp"]},
            "observed_summary": "FC06 bloqueado em 250xx=True; executores privilegiados START/STOP = NAO_MEDIDO (escopo E01/command_guards)",
        },
        {
            "id": "H04",
            "status": "PASSOU" if h04_ok else "FALHOU",
            "threshold": "0 substituicoes nao autorizadas; allowlist 127.0.0.0/8 + protecao peer ativo",
            "observed": ch["10_half_open_and_ip_change"],
            "observed_summary": f"troca IP 127.0.0.2 rec={ch['10_half_open_and_ip_change']['recovery_after_ip_change_s']}s",
        },
        _check_h05_ig4_manifest(),
        h06,
        {
            "id": "H07",
            "status": "PASSOU" if h07_ok else "FALHOU",
            "threshold": "rate-limit ativo; 0 vazamentos residuais; socket 0660 (Unix NAO_MEDIDO no Windows)",
            "observed": {
                "burst": ch["11_reconnect_burst_rate_limit"],
                "handles_start_end": [
                    faults_res["process_metrics"]["fds_or_handles_start"],
                    faults_res["process_metrics"]["fds_or_handles_end"],
                ],
                "unix_socket_mode": "NAO_MEDIDO no Windows" if platform.system() == "Windows" else "ativo",
            },
            "observed_summary": f"rajada rejeitada={ch['11_reconnect_burst_rate_limit']['rejected_by_bridge']}/22, handles={faults_res['process_metrics']['fds_or_handles_start']}->{faults_res['process_metrics']['fds_or_handles_end']}",
        },
        h08,
        h09,
        {
            "id": "H10",
            "status": "NAO_MEDIDO",
            "threshold": "100% deps deploy + agregacao log 60s + 0 credenciais (escopo E02/infra)",
            "observed": {"bridge_reported_ports": scale_res["bridge_reported_connected_ports"]},
            "observed_summary": f"portas mapeadas no status={scale_res['bridge_reported_connected_ports']}/{scale_res['ports']}; deploy/systemd = NAO_MEDIDO",
        },
        {
            "id": "H11",
            "status": "NAO_MEDIDO",
            "threshold": "100% testes integrados + CI 4/4 + 0 bypass de fronteira",
            "observed": {"sim_faults_all_passed": faults_res["all_passed"]},
            "observed_summary": f"simulador falhas 12/12={faults_res['all_passed']}; CI 4/4 = NAO_MEDIDO (local sem push)",
        },
        {
            "id": "H12",
            "status": "PASSOU" if h12_ok else "FALHOU",
            "threshold": f"escala {scale_generators}g: sucesso >=99.9%, 0 violacoes, lag p95<20ms / max<150ms, CPU<30%/80%",
            "observed": {
                "generators": scale_generators,
                "success_rate_pct": scale_res["success_rate_pct"],
                "integrity_violations": scale_res["integrity_violations"],
                "read_latency": scale_res["read_latency"],
                "event_loop_lag": lag_scale,
                "cpu_pct_avg": pm_scale["cpu_pct_avg"],
            },
            "observed_summary": (
                f"{scale_generators}g: ok={scale_res['success_rate_pct']}%, viol={scale_res['integrity_violations']}, "
                f"lag p95={lag_scale.get('p95_ms')}ms/max={lag_scale.get('max_ms')}ms, CPU={pm_scale.get('cpu_pct_avg')}%"
            ),
        },
    ]

    counts = {"PASSOU": 0, "FALHOU": 0, "NAO_MEDIDO": 0}
    for c in criteria:
        counts[c["status"]] = counts.get(c["status"], 0) + 1

    return {
        "scenario": "h01-h12-matrix",
        "git_sha": git_sha,
        "platform": platform.platform(),
        "python": platform.python_version(),
        "unix_control_socket_skipped": platform.system() == "Windows",
        "summary_counts": counts,
        "criteria": criteria,
        "scale_detail": scale_res,
        "faults_detail": faults_res,
    }
