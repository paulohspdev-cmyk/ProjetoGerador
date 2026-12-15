import { cn } from "@/lib/utils";
import {
  Battery,
  Bell,
  Clock3,
  Fuel,
  Gauge,
  Thermometer,
  TriangleAlert,
  Wrench,
  Zap,
} from "lucide-react";

// FAB-0126 (10): horas até a manutenção. Negativo ou zero nunca vira "-0 h".
export function maintenanceText(value: number | null) {
  if (value == null || !Number.isFinite(value)) return "—";
  if (value < 0) return "Vencida";
  return valueText(Math.round(value), "h", 0);
}

function valueText(value: number | null, unit: string, digits = 0) {
  if (value == null || !Number.isFinite(value)) return "—";
  return (
    value.toLocaleString("pt-BR", {
      minimumFractionDigits: digits,
      maximumFractionDigits: digits,
    }) + (unit ? " " + unit : "")
  );
}

function autonomyText(hours: number | null) {
  if (hours == null || !Number.isFinite(hours) || hours < 0) return "N/D";
  const totalMinutes = Math.round(hours * 60);
  const h = Math.floor(totalMinutes / 60);
  const m = totalMinutes % 60;
  if (h <= 0) return `${m} min`;
  return `${h} h ${String(m).padStart(2, "0")} min`;
}

export function VerticalEngine({
  oil,
  oilUnit,
  coolant,
  coolantUnit,
  fuel,
  fuelUnit,
  battery,
  alternator,
  maintenance,
  runHours,
  autonomyHours,
  fuelOutOfRange,
  lastKnown,
  runningKnown,
  running,
}: {
  oil: number | null;
  oilUnit: string;
  coolant: number | null;
  coolantUnit: string;
  fuel: number | null;
  fuelUnit: string;
  battery: number | null;
  alternator: number | null;
  maintenance: number | null;
  runHours: number | null;
  autonomyHours: number | null;
  fuelOutOfRange: boolean;
  lastKnown: { fuel: boolean; maintenance: boolean; runHours: boolean };
  runningKnown: boolean;
  running: boolean;
}) {
  return (
    <section className="vref-section vref-engine">
      <div className="vref-engine-heading">
        <h4
          title={Object.values(lastKnown).some(Boolean) ? "* Última leitura disponível" : undefined}
        >
          ESTADO DO MOTOR
        </h4>
        <span className={cn(!runningKnown ? "is-unknown" : running ? "is-running" : "is-stopped")}>
          {!runningKnown ? "N/D" : running ? "EM FUNCIONAMENTO" : "PARADO"}
        </span>
      </div>
      <div className="vref-engine-row">
        <Gauge />
        <span>Pressão do óleo</span>
        <b>{valueText(oil, oilUnit, 1)}</b>
      </div>
      <div className="vref-engine-row">
        <Thermometer />
        <span>Temperatura da água</span>
        <b>{valueText(coolant, coolantUnit, 0)}</b>
      </div>
      <div className="vref-engine-row" data-quality={fuelOutOfRange ? "out-of-range" : "normal"}>
        <Fuel />
        <span>Nível de combustível</span>
        <b title={lastKnown.fuel ? "Última leitura disponível" : undefined}>
          {valueText(fuel, fuelUnit, 0)}
          {lastKnown.fuel ? "*" : ""}
        </b>
      </div>
      <div className="vref-engine-row">
        <Battery />
        <span>Bateria</span>
        <b>{valueText(battery, "V", 1)}</b>
      </div>
      <div className="vref-engine-row">
        <Zap />
        <span title="Tensão do alternador de carga (terminal D+), não a tensão gerada">
          Alternador de carga (D+)
        </span>
        <b>{valueText(alternator, "V", 1)}</b>
      </div>
      <div className="vref-engine-row">
        <Clock3 />
        <span>Horímetro</span>
        <b title={lastKnown.runHours ? "Última leitura disponível" : undefined}>
          {valueText(runHours, "h", 1)}
          {lastKnown.runHours ? "*" : ""}
        </b>
      </div>
      <div className="vref-engine-row">
        <Wrench />
        <span>Manutenção</span>
        <b title={lastKnown.maintenance ? "Última leitura disponível" : undefined}>
          {maintenanceText(maintenance)}
          {lastKnown.maintenance ? "*" : ""}
        </b>
      </div>
      <div className="vref-engine-row">
        <Fuel />
        <span>Autonomia</span>
        <b>{autonomyText(autonomyHours)}</b>
      </div>
    </section>
  );
}

export type ElectricalRow = {
  label: string;
  values: Array<{
    text: string;
    source: "mains" | "generator";
    title?: string;
  }>;
  alignRight?: boolean;
};

export type GeneratorAlarmRow = {
  key: string;
  severity: "fault" | "alarm" | "warning" | "info" | string;
  message: string;
  code?: string;
};

export function VerticalTables({
  unavailable = false,
  electricalRows,
  alarms,
}: {
  unavailable?: boolean;
  electricalRows: ElectricalRow[];
  alarms: GeneratorAlarmRow[];
}) {
  const visible = alarms.slice(0, 5);
  const extra = Math.max(0, alarms.length - visible.length);

  return (
    <div className="vref-measurements">
      <div className="vref-table-heading">
        <h4>ELÉTRICA</h4>
      </div>
      <div className="vref-data-table">
        {electricalRows.map((row) => (
          <div key={row.label} className="vref-data-row">
            <span>{row.label}</span>
            <div className={cn("vref-data-values", row.alignRight && "is-right")}>
              {row.values.map((value, index) => (
                <b
                  key={`${row.label}-${index}`}
                  className={value.source === "generator" ? "generator" : undefined}
                  title={value.title}
                >
                  {value.text}
                </b>
              ))}
            </div>
          </div>
        ))}
      </div>
      <div className="vref-alarms" aria-label="Alarmes do gerador">
        <div className="vref-alarms-heading">
          <h4>ALARMES</h4>
          <span className={alarms.length ? "is-active" : unavailable ? "" : "is-clear"}>
            {alarms.length ? String(alarms.length) : unavailable ? "N/D" : "OK"}
          </span>
        </div>
        {visible.length === 0 ? (
          <div className="vref-alarm-empty">
            {unavailable ? "Alarmes indisponíveis" : "Sem alarmes ativos"}
          </div>
        ) : (
          visible.map((alarm) => (
            <div
              key={alarm.key}
              className={cn(
                "vref-alarm-row",
                alarm.severity === "fault" || alarm.severity === "alarm"
                  ? "is-fault"
                  : alarm.severity === "warning"
                    ? "is-warn"
                    : "is-info",
              )}
            >
              <TriangleAlert />
              <span title={alarm.message}>{alarm.message}</span>
              <b>{(alarm.code || alarm.severity || "ALM").toUpperCase()}</b>
            </div>
          ))
        )}
        {extra > 0 ? (
          <div className="vref-alarm-more">
            <Bell />
            <span>+{extra} alarme(s)</span>
          </div>
        ) : null}
      </div>
    </div>
  );
}
