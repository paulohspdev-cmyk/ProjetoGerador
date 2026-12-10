"""CLI unificada do simulador da bridge reverse TCP (RCG-07).

Modos disponíveis (comando único, saída JSON + resumo Markdown opcional):
  --mode h-matrix   : Suite repetível mapeada a H01–H12 (FAB-0092)
  --mode faults     : Bateria determinística de 12 falhas em TCP/RTU real
  --mode scale      : Rampa 1 instância (22 / 50 / 200 / 500 / 1000 geradores)
  --mode multi      : Escala particionada em N instâncias (ex.: 1000g em 4 instâncias)
  --mode soak       : Soak de longa duração (default 24h = --hours 24; --duration-s para dry-run)
  --mode compare    : Compara baseline.json vs candidate.json (gera deltas + resumo MD)
  --mode self-test  : Validação rápida determinística (< 25 s) para CI
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from .controller import ModbusBusSimulator
from .h_criteria import run_h01_to_h12_suite
from .protocol import encode_mbap, verify_oracle_epoch_contract
from .rapid_client import RapidClient
from .report_fmt import compare_reports, render_summary_markdown
from .scale_and_soak import run_multi_instance_scale, run_soak_test
from .scenarios import evaluate_scale_thresholds, run_fault_injection_suite, run_scale_scenario


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Simulador da bridge reverse TCP (RCG-07)")
    parser.add_argument(
        "--mode",
        choices=("h-matrix", "faults", "scale", "multi", "soak", "compare", "self-test"),
        default="self-test",
    )
    parser.add_argument("--generators", type=int, default=22, help="Quantidade de geradores")
    parser.add_argument("--instances", type=int, default=1, help="Número de instâncias (modo multi)")
    parser.add_argument("--units-per-port", type=int, default=2, help="Units por porta reverse TCP")
    parser.add_argument(
        "--admission-ports",
        type=int,
        default=None,
        help="Portas de admissão ativas (default no soak: igual ao número de portas do cenário; em scale/multi: 4 se omitido)",
    )
    parser.add_argument("--rtu-ratio", type=float, default=0.5, help="Proporção de portas em Modbus RTU (0..1)")
    parser.add_argument("--duration", type=float, default=15.0, help="Duração em segundos (scale/multi/soak dry-run)")
    parser.add_argument("--hours", type=float, default=0.0, help="Duração em horas (modo soak; ex.: 24)")
    parser.add_argument("--poll-interval", type=float, default=0.5, help="Intervalo de polling por ciclo (s)")
    parser.add_argument("--seed", type=int, default=20261210, help="Seed determinística (modo soak)")
    parser.add_argument("--checkpoint-file", type=str, default="", help="Arquivo JSONL de checkpoint (modo soak)")
    parser.add_argument("--baseline", type=str, default="", help="JSON baseline (modo compare)")
    parser.add_argument("--candidate", type=str, default="", help="JSON candidato (modo compare)")
    parser.add_argument("--output", type=str, default="", help="Caminho para gravar saída JSON")
    parser.add_argument("--summary-md", type=str, default="", help="Caminho opcional para gravar resumo Markdown")
    return parser


async def verify_stale_a_in_b_envelope_detected() -> None:
    """Regressão Q01 R7: pedido A expira sem resposta; B idêntico entra; só A é servido
    e a resposta de A chega no envelope MBAP de B -> cliente DEVE acusar violação 'STALE/DELAYED EPOCH'.
    """
    import struct

    bus = ModbusBusSimulator(15999, [1], framing="modbus_tcp", base_latency_ms=0.0)
    stale_pdu_holder: list[bytes] = []
    call_count = 0

    async def buggy_bridge(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal call_count
        try:
            header = await reader.readexactly(7)
            tid, _proto, length, unit = struct.unpack(">HHHB", header)
            pdu = await reader.readexactly(length - 1)
            call_count += 1
            if call_count == 1:
                # Pedido A: serve A na controladora, guarda PDU de A, mas NÃO responde ao cliente (A expira!)
                def capture(frame: bytes) -> None:
                    stale_pdu_holder.append(frame[7:])

                await bus.handle_request(tid, unit, pdu, capture)
                await asyncio.sleep(0.5)
            else:
                # Pedido B (idêntico): NÃO serve B na controladora; devolve PDU de A no envelope MBAP de B!
                writer.write(encode_mbap(tid, unit, stale_pdu_holder[0]))
                await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(buggy_bridge, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    client = RapidClient("127.0.0.1", 15999, port, [1], request_timeout_s=0.15, bus=bus)
    try:
        st_a, _, _ = await client.read_once(1, 3, 1000, 4)
        assert st_a == "timeout", f"esperado timeout em A, obtido {st_a}"
        assert len(stale_pdu_holder) == 1, "A deveria ter sido servido na controladora"
        st_b, _, _ = await client.read_once(1, 3, 1000, 4)
        assert st_b == "integrity_violation", f"B com resposta de A deveria dar integrity_violation, obtido {st_b}"
        assert client.stats.integrity_violations == 1, client.stats.integrity_violations
        assert any("STALE/DELAYED EPOCH" in s for s in client.stats.violation_samples), client.stats.violation_samples
    finally:
        await client.stop()
        server.close()
        await server.wait_closed()


async def verify_stale_a_after_0x0b_in_b_envelope_detected() -> None:
    """Regressão Q01 R9: A recebe Exception 0x0B enquanto ainda não alcançou a controladora;
    B idêntico entra; só A é entregue à controladora e sua resposta volta no envelope de B ->
    A deve consumir sua própria época expirada (NÃO a de B) e B DEVE acusar 'STALE/DELAYED EPOCH'.
    """
    import struct

    bus = ModbusBusSimulator(15998, [1], framing="modbus_tcp", base_latency_ms=0.0)
    saved_a: list[tuple[int, int, bytes]] = []
    call_count = 0

    async def buggy_bridge_0x0b(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal call_count
        try:
            while not reader.at_eof():
                header = await reader.readexactly(7)
                tid, _proto, length, unit = struct.unpack(">HHHB", header)
                pdu = await reader.readexactly(length - 1)
                call_count += 1
                if call_count == 1:
                    # Pedido A: devolve 0x0B imediatamente ANTES de A alcançar a controladora!
                    saved_a.append((tid, unit, pdu))
                    writer.write(encode_mbap(tid, unit, bytes([0x83, 0x0B])))
                    await writer.drain()
                else:
                    # Pedido B (idêntico) em voo: entrega SOMENTE A atrasado à controladora
                    # e devolve a resposta de A no envelope MBAP de B!
                    a_tid, a_unit, a_pdu = saved_a[0]
                    resp_a_holder: list[bytes] = []

                    def capture(frame: bytes) -> None:
                        resp_a_holder.append(frame[7:])

                    await bus.handle_request(a_tid, a_unit, a_pdu, capture)
                    writer.write(encode_mbap(tid, unit, resp_a_holder[0]))
                    await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(buggy_bridge_0x0b, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    client = RapidClient("127.0.0.1", 15998, port, [1], request_timeout_s=2.0, bus=bus)
    try:
        st_a, _, _ = await client.read_once(1, 3, 1000, 4)
        assert st_a == "exception:0x0b", f"esperado exception:0x0b em A, obtido {st_a}"
        st_b, _, _ = await client.read_once(1, 3, 1000, 4)
        assert st_b == "integrity_violation", f"B com resposta atrasada de A apos 0x0B deveria dar integrity_violation, obtido {st_b}"
        assert client.stats.integrity_violations == 1, client.stats.integrity_violations
        assert any("STALE/DELAYED EPOCH" in s for s in client.stats.violation_samples), client.stats.violation_samples
    finally:
        await client.stop()
        server.close()
        await server.wait_closed()


async def verify_dropped_a_after_0x0b_allows_b_and_c_clean() -> None:
    """Regressão Q01 R10: A recebe 0x0B e NUNCA chega à controladora; B e C são atendidos de verdade ->
    B e C devem retornar 'ok' com ZERO violações falsas (sem desalinhamento de fila FIFO!).
    """
    import struct

    bus = ModbusBusSimulator(15997, [1], framing="modbus_tcp", base_latency_ms=0.0)
    call_count = 0

    async def bridge_drop_a_serve_bc(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        nonlocal call_count
        try:
            while not reader.at_eof():
                header = await reader.readexactly(7)
                tid, _proto, length, unit = struct.unpack(">HHHB", header)
                pdu = await reader.readexactly(length - 1)
                call_count += 1
                if call_count == 1:
                    # Pedido A: devolve 0x0B e NUNCA encaminha A para a controladora!
                    writer.write(encode_mbap(tid, unit, bytes([0x83, 0x0B])))
                    await writer.drain()
                else:
                    # Pedidos B e C: atendidos normalmente na controladora
                    resp_holder: list[bytes] = []

                    def capture(frame: bytes) -> None:
                        resp_holder.append(frame[7:])

                    await bus.handle_request(tid, unit, pdu, capture)
                    writer.write(encode_mbap(tid, unit, resp_holder[0]))
                    await writer.drain()
        except Exception:
            pass
        finally:
            writer.close()

    server = await asyncio.start_server(bridge_drop_a_serve_bc, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    client = RapidClient("127.0.0.1", 15997, port, [1], request_timeout_s=2.0, bus=bus)
    try:
        st_a, _, _ = await client.read_once(1, 3, 1000, 4)
        st_b, _, _ = await client.read_once(1, 3, 1000, 4)
        st_c, _, _ = await client.read_once(1, 3, 1000, 4)
        assert st_a == "exception:0x0b", f"esperado 0x0B em A, obtido {st_a}"
        assert st_b == "ok", f"esperado ok em B (A nunca chegou), obtido {st_b}"
        assert st_c == "ok", f"esperado ok em C (A nunca chegou), obtido {st_c}"
        assert client.stats.integrity_violations == 0, (
            f"violacoes falsas detectadas: {client.stats.violation_samples}"
        )
    finally:
        await client.stop()
        server.close()
        await server.wait_closed()


async def _run(args: argparse.Namespace) -> tuple[int, dict]:
    if args.mode == "compare":
        if not args.baseline or not args.candidate:
            raise SystemExit("--mode compare exige --baseline e --candidate")
        result = compare_reports(Path(args.baseline), Path(args.candidate))
        return 0, result

    if args.mode == "h-matrix":
        result = await run_h01_to_h12_suite(
            scale_generators=args.generators,
            scale_duration_s=args.duration,
        )
        rc = 0 if result["summary_counts"]["FALHOU"] == 0 else 1
        return rc, result

    if args.mode == "faults":
        result = await run_fault_injection_suite()
        rc = 0 if result["all_passed"] and result["integrity_violations"] == 0 else 1
        return rc, result

    if args.mode == "scale":
        adm_count = 4 if args.admission_ports is None else args.admission_ports
        result = await run_scale_scenario(
            args.generators,
            units_per_port=args.units_per_port,
            rtu_ratio=args.rtu_ratio,
            duration_s=args.duration,
            poll_interval_s=args.poll_interval,
            admission_port_count=adm_count,
        )
        rc = 0 if result["thresholds_passed"] else 1
        return rc, result

    if args.mode == "multi":
        adm_count = 4 if args.admission_ports is None else args.admission_ports
        result = await run_multi_instance_scale(
            args.generators,
            instances=args.instances,
            units_per_port=args.units_per_port,
            rtu_ratio=args.rtu_ratio,
            duration_s=args.duration,
            poll_interval_s=args.poll_interval,
            admission_ports_per_instance=adm_count,
        )
        rc = 0 if result["thresholds_passed"] else 1
        return rc, result

    if args.mode == "soak":
        duration_s = args.hours * 3600.0 if args.hours > 0 else args.duration
        ckpt = Path(args.checkpoint_file) if args.checkpoint_file else None
        result = await run_soak_test(
            args.generators,
            units_per_port=args.units_per_port,
            rtu_ratio=args.rtu_ratio,
            duration_s=duration_s,
            poll_interval_s=args.poll_interval,
            seed=args.seed,
            checkpoint_file=ckpt,
            admission_port_count=args.admission_ports,
        )
        rc = 0 if result["thresholds_passed"] else 1
        return rc, result

    # self-test: contrato 32-bit + Q01 R7 (timeout A/B) + Q01 R9 (0x0B A tardio/B) + Q01 R10 (A perdido, B/C ok)
    verify_oracle_epoch_contract()
    await verify_stale_a_in_b_envelope_detected()
    await verify_stale_a_after_0x0b_in_b_envelope_detected()
    await verify_dropped_a_after_0x0b_allows_b_and_c_clean()

    # 1. Fixture Q01 R3: 500g, 475 req/s para alvo 500/s, sem fd_limit, sem admissão -> DEVE REPROVAR
    p_q01, f_q01, m_q01, st_q01 = evaluate_scale_thresholds(
        {
            "generators": 500,
            "requests_total": 4750,
            "integrity_violations": 0,
            "success_rate_pct": 100.0,
            "offered_rate_target_req_s": 500.0,
            "throughput_req_per_s": 475.0,
            "base_latency_ms": 2.0,
            "read_latency": {"p95_ms": 20.0, "p99_ms": 50.0},
            "process_metrics": {
                "cpu_pct_avg": 25.0,
                "fds_or_handles_max": 2000,
                "event_loop_lag": {"p95_ms": 5.0, "max_ms": 20.0},
            },
        }
    )
    assert not p_q01 and st_q01 == "FALHOU" and any("475" in x for x in f_q01), (p_q01, f_q01, m_q01, st_q01)
    assert any("fd_limit" in x for x in m_q01) and any("admission" in x for x in m_q01), m_q01

    # 2. Sem fd_limit (mesmo com 500/s e 500 admissões ativas) -> DEVE SER NAO_MEDIDO, nunca PASSOU
    p_nofd, f_nofd, m_nofd, st_nofd = evaluate_scale_thresholds(
        {
            "generators": 500,
            "ports": 500,
            "requests_total": 5000,
            "integrity_violations": 0,
            "success_rate_pct": 100.0,
            "offered_rate_target_req_s": 500.0,
            "throughput_req_per_s": 500.0,
            "admission_ports_configured": 500,
            "admission_ports_active": 500,
            "base_latency_ms": 2.0,
            "read_latency": {"p95_ms": 20.0, "p99_ms": 50.0},
            "process_metrics": {
                "cpu_pct_avg": 25.0,
                "fds_or_handles_max": 2000,
                "event_loop_lag": {"p95_ms": 5.0, "max_ms": 20.0},
            },
        }
    )
    assert not p_nofd and st_nofd == "NAO_MEDIDO" and any("fd_limit" in x for x in m_nofd), (p_nofd, f_nofd, m_nofd, st_nofd)

    # 3. Q01 R4: 500 portas com só 4 admissões -> DEVE FALHAR (exige admissões == ports do cenário)
    p_adm4, f_adm4, _m_adm4, st_adm4 = evaluate_scale_thresholds(
        {
            "generators": 500,
            "ports": 500,
            "requests_total": 5000,
            "integrity_violations": 0,
            "success_rate_pct": 100.0,
            "offered_rate_target_req_s": 500.0,
            "throughput_req_per_s": 500.0,
            "admission_ports_configured": 4,
            "admission_ports_active": 4,
            "base_latency_ms": 2.0,
            "read_latency": {"p95_ms": 20.0, "p99_ms": 50.0},
            "process_metrics": {
                "cpu_pct_avg": 25.0,
                "fds_or_handles_max": 2000,
                "fd_limit": 16384,
                "event_loop_lag": {"p95_ms": 5.0, "max_ms": 20.0},
            },
        }
    )
    assert not p_adm4 and st_adm4 == "FALHOU" and any("ports do cenario=500" in x for x in f_adm4), (p_adm4, f_adm4, st_adm4)

    # 4. Q01 R4: Soak unificado (dry-run < 24h -> NAO_MEDIDO; 24h com RSS >= 5% -> FALHOU; 24h completo -> PASSOU)
    soak_base = {
        "is_soak": True,
        "generators": 500,
        "ports": 500,
        "requests_total": 43_200_000,
        "integrity_violations": 0,
        "success_rate_pct": 100.0,
        "offered_rate_target_req_s": 500.0,
        "throughput_req_per_s": 500.0,
        "admission_ports_configured": 500,
        "admission_ports_active": 500,
        "base_latency_ms": 2.0,
        "read_latency": {"p95_ms": 20.0, "p99_ms": 50.0},
        "process_metrics": {
            "cpu_pct_avg": 25.0,
            "fds_or_handles_max": 2000,
            "fd_limit": 16384,
            "event_loop_lag": {"p95_ms": 5.0, "max_ms": 20.0},
        },
    }
    p_sk_short, _, m_sk_short, st_sk_short = evaluate_scale_thresholds({**soak_base, "duration_s": 12.0, "rss_growth_pct": 0.5})
    assert not p_sk_short and st_sk_short == "NAO_MEDIDO" and any("86400s" in x for x in m_sk_short), (p_sk_short, st_sk_short, m_sk_short)
    p_sk_leak, f_sk_leak, _, st_sk_leak = evaluate_scale_thresholds({**soak_base, "duration_s": 86400.0, "rss_growth_pct": 6.2})
    assert not p_sk_leak and st_sk_leak == "FALHOU" and any("rss_growth_pct" in x for x in f_sk_leak), (p_sk_leak, st_sk_leak, f_sk_leak)
    p_sk_ok, f_sk_ok, m_sk_ok, st_sk_ok = evaluate_scale_thresholds({**soak_base, "duration_s": 86400.0, "rss_growth_pct": 1.2})
    assert p_sk_ok and st_sk_ok == "PASSOU" and not f_sk_ok and not m_sk_ok, (p_sk_ok, st_sk_ok, f_sk_ok, m_sk_ok)

    # 5. Perfil completo 500g / 500p / 500 admissões dentro de todos os limiares H12 -> PASSOU
    p_ok, f_ok, m_ok, st_ok = evaluate_scale_thresholds(
        {
            "generators": 500,
            "ports": 500,
            "requests_total": 5000,
            "integrity_violations": 0,
            "success_rate_pct": 100.0,
            "offered_rate_target_req_s": 500.0,
            "throughput_req_per_s": 500.0,
            "admission_ports_configured": 500,
            "admission_ports_active": 500,
            "base_latency_ms": 2.0,
            "read_latency": {"p95_ms": 20.0, "p99_ms": 50.0},
            "process_metrics": {
                "cpu_pct_avg": 25.0,
                "fds_or_handles_max": 2000,
                "fd_limit": 16384,
                "event_loop_lag": {"p95_ms": 5.0, "max_ms": 20.0},
            },
        }
    )
    assert p_ok and st_ok == "PASSOU" and not f_ok and not m_ok, (p_ok, f_ok, m_ok, st_ok)

    scale_res = await run_scale_scenario(
        8,
        units_per_port=2,
        rtu_ratio=0.5,
        duration_s=4.0,
        poll_interval_s=0.25,
        admission_port_count=2,
    )
    faults_res = await run_fault_injection_suite()
    ok = (
        scale_res["integrity_violations"] == 0
        and scale_res["responses_ok"] > 0
        and scale_res["admission_ports_active"] == 2
        and faults_res["all_passed"]
        and faults_res["integrity_violations"] == 0
    )
    return (0 if ok else 1), {"scale_smoke": scale_res, "faults": faults_res}


def main() -> int:
    args = _build_parser().parse_args()
    rc, result = asyncio.run(_run(args))
    text = json.dumps(result, indent=2, ensure_ascii=False)
    print(text)
    if args.output:
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text + "\n", encoding="utf-8")
    if args.summary_md:
        md_out = Path(args.summary_md)
        md_out.parent.mkdir(parents=True, exist_ok=True)
        md_out.write_text(render_summary_markdown(result), encoding="utf-8")
    return rc


if __name__ == "__main__":
    sys.exit(main())
