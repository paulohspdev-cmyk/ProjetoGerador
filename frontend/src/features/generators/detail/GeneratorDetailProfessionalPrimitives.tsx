import type { MetricLimit } from "@/data/generators";
import { GaugeNeedle } from "../GaugeNeedle";

export type MetricTone = "ok" | "warn" | "err" | "info";

export function metricTone(value: number | null, limit?: MetricLimit): MetricTone {
  if (value == null) return "info";
  if (
    (limit?.criticalLow != null && value <= limit.criticalLow) ||
    (limit?.criticalHigh != null && value >= limit.criticalHigh)
  )
    return "err";
  if (
    (limit?.warningLow != null && value <= limit.warningLow) ||
    (limit?.warningHigh != null && value >= limit.warningHigh)
  )
    return "warn";
  return "ok";
}

export function toneClass(tone: MetricTone) {
  if (tone === "err") return "text-offline";
  if (tone === "warn") return "text-alert";
  if (tone === "ok") return "text-online";
  return "text-chart-2";
}

/** Relógio semicircular com zonas G/Y/R e agulha (estilo console). */
export function NeedleGauge({
  label,
  unit,
  value,
  max,
  digits = 0,
}: {
  label: string;
  unit: string;
  value: number | null;
  max: number | null;
  digits?: number;
}) {
  const known = value != null && Number.isFinite(value);
  const hasScale = max != null && Number.isFinite(max) && max > 0;
  const safeMax = hasScale ? max : 1;
  const fraction = known && hasScale ? Math.min(1, Math.max(0, value / safeMax)) : 0;
  const angle = fraction * 180 - 90;
  const cx = 70;
  const cy = 62;
  const r = 48;
  const arc = `M${cx - r} ${cy} A${r} ${r} 0 0 1 ${cx + r} ${cy}`;
  const valueLabel = known
    ? value.toLocaleString("pt-BR", {
        minimumFractionDigits: digits,
        maximumFractionDigits: digits,
      })
    : "—";
  const maxLabel = hasScale ? Math.round(safeMax).toLocaleString("pt-BR") : "N/D";

  return (
    <div className="gen-needle-gauge min-w-0 text-center">
      <p className="text-[10px] font-bold tracking-wide text-muted-foreground">{label}</p>
      <svg
        viewBox="0 0 140 108"
        className="mx-auto h-[68px] w-full"
        aria-label={`${label} ${valueLabel} ${unit}`}
      >
        <path className="gen-needle-base" pathLength={100} d={arc} />
        {hasScale ? (
          <>
            <path
              className="gen-needle-zone is-green"
              pathLength={100}
              strokeDasharray="70 30"
              d={arc}
            />
            <path
              className="gen-needle-zone is-yellow"
              pathLength={100}
              strokeDasharray="20 80"
              strokeDashoffset={-70}
              d={arc}
            />
            <path
              className="gen-needle-zone is-red"
              pathLength={100}
              strokeDasharray="10 90"
              strokeDashoffset={-90}
              d={arc}
            />
          </>
        ) : null}
        <text x={cx - r} y={cy + 22} textAnchor="middle" className="gen-needle-scale">
          0
        </text>
        <text x={cx + r} y={cy + 22} textAnchor="middle" className="gen-needle-scale">
          {maxLabel}
        </text>
        <GaugeNeedle
          cx={cx}
          cy={cy}
          radius={r}
          angle={angle}
          showPointer={known && hasScale}
          pointerClassName="gen-needle-pointer"
          hubClassName="gen-needle-hub"
        />
        <text x={cx} y={cy - 14} textAnchor="middle" className="gen-needle-unit">
          {unit}
        </text>
        <text x={cx} y={cy + 36} textAnchor="middle" className="gen-needle-value">
          {valueLabel}
        </text>
      </svg>
    </div>
  );
}
