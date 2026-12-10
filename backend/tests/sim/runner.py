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

from .h_criteria import run_h01_to_h12_suite
from .protocol import verify_oracle_epoch_contract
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
    parser.add_argument("--admission-ports", type=int, default=4, help="Portas de admissão ativas (default 4)")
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
        result = await run_scale_scenario(
            args.generators,
            units_per_port=args.units_per_port,
            rtu_ratio=args.rtu_ratio,
            duration_s=args.duration,
            poll_interval_s=args.poll_interval,
            admission_port_count=args.admission_ports,
        )
        rc = 0 if result["thresholds_passed"] else 1
        return rc, result

    if args.mode == "multi":
        result = await run_multi_instance_scale(
            args.generators,
            instances=args.instances,
            units_per_port=args.units_per_port,
            rtu_ratio=args.rtu_ratio,
            duration_s=args.duration,
            poll_interval_s=args.poll_interval,
            admission_ports_per_instance=args.admission_ports,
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
        )
        ok = result["integrity_violations"] == 0 and result["rss_growth_passed"] and result["responses_ok"] > 0
        return (0 if ok else 1), result

    # self-test: contrato do oráculo EXATO 1:1 + avaliador H12 rejeita métricas ausentes + smoke + falhas
    verify_oracle_epoch_contract()
    passed_missing, _f, missing_list, status_missing = evaluate_scale_thresholds(
        {"generators": 50, "requests_total": 100, "integrity_violations": 0, "success_rate_pct": 100.0,
         "offered_rate_target_req_s": 50.0, "throughput_req_per_s": 50.0, "read_latency": {}, "process_metrics": {}}
    )
    assert not passed_missing and status_missing == "NAO_MEDIDO" and len(missing_list) >= 5, (
        passed_missing, status_missing, missing_list
    )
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
