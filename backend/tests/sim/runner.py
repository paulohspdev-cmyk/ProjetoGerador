"""CLI do simulador da bridge reverse TCP (RCG-07).

Exemplos:
  python -m tests.sim.runner --mode faults
  python -m tests.sim.runner --mode scale --generators 22 --units-per-port 2 --duration 15
  python -m tests.sim.runner --mode scale --generators 50 --units-per-port 2 --duration 15
  python -m tests.sim.runner --mode scale --generators 200 --units-per-port 2 --duration 15
  python -m tests.sim.runner --mode scale --generators 500 --units-per-port 4 --duration 15
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from .scenarios import run_fault_injection_suite, run_scale_scenario


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Simulador da bridge reverse TCP (RCG-07)")
    parser.add_argument(
        "--mode",
        choices=("faults", "scale", "self-test"),
        default="self-test",
        help="Modo de execução: faults (Etapa 2), scale (Etapas 1/3), self-test (CI rápido)",
    )
    parser.add_argument("--generators", type=int, default=22, help="Quantidade de geradores (modo scale)")
    parser.add_argument("--units-per-port", type=int, default=2, help="Units por porta reverse TCP")
    parser.add_argument("--rtu-ratio", type=float, default=0.4, help="Proporção de portas em Modbus RTU (0..1)")
    parser.add_argument("--duration", type=float, default=15.0, help="Duração em segundos (modo scale)")
    parser.add_argument("--poll-interval", type=float, default=0.5, help="Intervalo de polling por ciclo (s)")
    parser.add_argument("--output", type=str, default="", help="Caminho opcional para gravar relatório JSON")
    return parser


async def _run(args: argparse.Namespace) -> tuple[int, dict]:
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
        )
        rc = 0 if result["integrity_violations"] == 0 and result["responses_ok"] > 0 else 1
        return rc, result

    # self-test: escala pequena (8 geradores, 4s) + bateria completa de falhas
    scale_res = await run_scale_scenario(
        8,
        units_per_port=2,
        rtu_ratio=0.5,
        duration_s=4.0,
        poll_interval_s=0.25,
    )
    faults_res = await run_fault_injection_suite()
    ok = (
        scale_res["integrity_violations"] == 0
        and scale_res["responses_ok"] > 0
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
    return rc


if __name__ == "__main__":
    sys.exit(main())
