"""Formatador de resumos Markdown e comparador baseline vs candidato (RCG-07)."""

from __future__ import annotations

import json
from pathlib import Path


def render_summary_markdown(result: dict) -> str:
    """Gera resumo legível em Markdown a partir do JSON de qualquer modo do simulador."""
    mode = result.get("scenario") or result.get("mode") or "sim"
    lines = [f"# Resumo Simulador Bridge — `{mode}`", ""]
    if "git_sha" in result:
        lines.append(f"- **SHA medido:** `{result['git_sha']}`")
    if "platform" in result:
        lines.append(f"- **Plataforma:** {result['platform']} · Python {result.get('python', '?')}")
    if result.get("unix_control_socket_skipped"):
        lines.append("- **Observação Windows:** `AF_UNIX` control socket pulado (`start_unix_server` indisponível no Windows).")
    lines.append("")

    # Modo H01-H12
    if "criteria" in result:
        lines.append("## Matriz H01–H12 (FAB-0092)")
        lines.append("")
        lines.append("| Critério | Status | Limiar | Observado |")
        lines.append("|---|---|---|---|")
        for item in result["criteria"]:
            obs = item.get("observed_summary") or json.dumps(item.get("observed", {}), ensure_ascii=False)
            lines.append(
                f"| **{item['id']}** | **{item['status']}** | {item['threshold']} | {obs} |"
            )
        lines.append("")
        counts = result.get("summary_counts", {})
        lines.append(
            f"**Totais:** PASSOU={counts.get('PASSOU', 0)} · "
            f"FALHOU={counts.get('FALHOU', 0)} · "
            f"NAO_MEDIDO={counts.get('NAO_MEDIDO', 0)}"
        )
        return "\n".join(lines) + "\n"

    # Modo scale / multi-instance / soak
    if "generators" in result:
        rl = result.get("read_latency", {})
        pm = result.get("process_metrics", {})
        lag = pm.get("event_loop_lag", {})
        lines.append("| Indicador | Valor medido |")
        lines.append("|---|---|")
        lines.append(f"| Geradores / Portas / Instâncias | {result['generators']}g / {result['ports']}p / {result.get('instances', 1)} inst |")
        lines.append(f"| Sucesso / Throughput | {result.get('responses_ok')}/{result.get('requests_total')} ({result.get('success_rate_pct')}%) · {result.get('throughput_req_per_s')} req/s |")
        lines.append(f"| Violações Zero-Swap | **{result.get('integrity_violations')}** |")
        lines.append(f"| Latência leitura (p50 / p95 / p99 / max) | {rl.get('p50_ms')} / {rl.get('p95_ms')} / {rl.get('p99_ms')} / {rl.get('max_ms')} ms |")
        lines.append(f"| Event Loop Lag (p50 / p95 / p99 / max) | {lag.get('p50_ms')} / {lag.get('p95_ms')} / {lag.get('p99_ms')} / {lag.get('max_ms')} ms |")
        lines.append(f"| CPU (avg / max) | {pm.get('cpu_pct_avg')}% / {pm.get('cpu_pct_max')}% |")
        lines.append(f"| RSS (ini -> fim / max) | {pm.get('rss_mb_start')} -> {pm.get('rss_mb_end')} MB (max {pm.get('rss_mb_max')} MB) |")
        lines.append(f"| {pm.get('fds_or_handles_label', 'fds')} (ini -> fim / max) | {pm.get('fds_or_handles_start')} -> {pm.get('fds_or_handles_end')} (max {pm.get('fds_or_handles_max')}) |")
        lines.append(f"| Tarefas asyncio max | {pm.get('asyncio_tasks_max')} |")
        if "rss_growth_pct" in result:
            lines.append(f"| Crescimento RSS (1ª vs última janela) | {result['rss_growth_pct']}% (meta < 5%) |")
        return "\n".join(lines) + "\n"

    # Modo compare
    if "comparisons" in result:
        lines.append(f"- **Baseline:** `{result.get('baseline_label')}`")
        lines.append(f"- **Candidato:** `{result.get('candidate_label')}`")
        lines.append("")
        lines.append("| Métrica | Baseline | Candidato | Delta |")
        lines.append("|---|---:|---:|---:|")
        for row in result["comparisons"]:
            lines.append(f"| {row['metric']} | {row['baseline']} | {row['candidate']} | {row['delta']} |")
        return "\n".join(lines) + "\n"

    return "\n".join(lines) + "```json\n" + json.dumps(result, indent=2, ensure_ascii=False) + "\n```\n"


def _fmt_delta(base_val: float | int | None, cand_val: float | int | None, unit: str = "") -> str:
    if base_val is None or cand_val is None:
        return "N/A"
    diff = cand_val - base_val
    sign = "+" if diff > 0 else ""
    if base_val != 0:
        pct = (diff / base_val) * 100.0
        return f"{sign}{diff:.2f}{unit} ({sign}{pct:.1f}%)"
    return f"{sign}{diff:.2f}{unit}"


def compare_reports(baseline_path: Path, candidate_path: Path) -> dict:
    """Compara dois JSONs gerados pelo simulador (baseline c8bd070 vs branch candidata)."""
    base = json.loads(baseline_path.read_text(encoding="utf-8"))
    cand = json.loads(candidate_path.read_text(encoding="utf-8"))

    def _get(d: dict, *keys):
        cur = d
        for k in keys:
            if not isinstance(cur, dict):
                return None
            cur = cur.get(k)
        return cur

    metrics_spec = [
        ("Sucesso (%)", ("success_rate_pct",), "%"),
        ("Throughput (req/s)", ("throughput_req_per_s",), " req/s"),
        ("Violações Zero-Swap", ("integrity_violations",), ""),
        ("Latência p50 (ms)", ("read_latency", "p50_ms"), " ms"),
        ("Latência p95 (ms)", ("read_latency", "p95_ms"), " ms"),
        ("Latência p99 (ms)", ("read_latency", "p99_ms"), " ms"),
        ("Latência max (ms)", ("read_latency", "max_ms"), " ms"),
        ("Event Loop Lag p95 (ms)", ("process_metrics", "event_loop_lag", "p95_ms"), " ms"),
        ("Event Loop Lag p99 (ms)", ("process_metrics", "event_loop_lag", "p99_ms"), " ms"),
        ("Event Loop Lag max (ms)", ("process_metrics", "event_loop_lag", "max_ms"), " ms"),
        ("CPU avg (%)", ("process_metrics", "cpu_pct_avg"), "%"),
        ("CPU max (%)", ("process_metrics", "cpu_pct_max"), "%"),
        ("RSS max (MB)", ("process_metrics", "rss_mb_max"), " MB"),
        ("FDs/Handles max", ("process_metrics", "fds_or_handles_max"), ""),
        ("Tarefas asyncio max", ("process_metrics", "asyncio_tasks_max"), ""),
    ]

    rows = []
    for label, path_keys, unit in metrics_spec:
        b = _get(base, *path_keys)
        c = _get(cand, *path_keys)
        rows.append(
            {
                "metric": label,
                "baseline": b,
                "candidate": c,
                "delta": _fmt_delta(b, c, unit),
            }
        )

    return {
        "scenario": "compare",
        "baseline_label": f"{baseline_path.name} ({base.get('scenario', '?')})",
        "candidate_label": f"{candidate_path.name} ({cand.get('scenario', '?')})",
        "comparisons": rows,
    }
