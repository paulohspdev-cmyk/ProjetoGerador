import type { ReactNode } from "react";
import { Link } from "@tanstack/react-router";
import {
  Battery,
  Bell,
  CircleAlert,
  Clock3,
  Fuel,
  Gauge,
  Info,
  Settings2,
  Thermometer,
  Wrench,
  Zap,
} from "lucide-react";

import { Pill } from "@/features/scada/kit";
import type { EventItemApi } from "@/lib/api";
import type { MaintenancePlan } from "@/lib/industrial-api";
import { userMessage } from "@/data/generators";
import { cn } from "@/lib/utils";

import { dseAlarmRows } from "../dse-alarm-display";
import { detailAlarmPanel, maintenancePlanBadge } from "./detail-status-badges";
import { detailAlarmEvents, type GeneratorDetailModel } from "./generator-detail-model";
import { NeedleGauge } from "./GeneratorDetailProfessionalPrimitives";
import {
  HistoryPanel,
  MiniTrendCard,
  type TrendSeriesSpec,
  unitText,
} from "./GeneratorDetailTrendPanels";
import type { GeneratorDetailTrendMap } from "./useGeneratorDetailData";

type Props = {
  model: GeneratorDetailModel;
  events: EventItemApi[];
  eventError: string;
  plans: MaintenancePlan[];
  maintenanceError: string;
  trends: GeneratorDetailTrendMap;
  trendErrors: Record<string, string>;
  trendsLoading: boolean;
  configuredTrendMetrics: Set<string>;
};

function powerGaugeMax(value: number | null, nominal: number | null) {
  if (nominal != null && Number.isFinite(nominal) && nominal > 0) return nominal;
  if (value == null || !Number.isFinite(value)) return null;
  const safe = Math.max(0, value);
  if (safe <= 50) return 50;
  if (safe <= 100) return 100;
  if (safe <= 250) return 250;
  if (safe <= 500) return 500;
  if (safe <= 1000) return 1000;
  return Math.ceil(safe / 500) * 500;
}

function EngineRow({ icon, label, value }: { icon: ReactNode; label: string; value: string }) {
  return (
    <div className="flex items-center gap-1.5 border-b border-border/35 py-px text-[10px] leading-[13px] last:border-b-0">
      <span className="grid size-3.5 shrink-0 place-items-center text-muted-foreground">
        {icon}
      </span>
      <span className="min-w-0 flex-1 truncate text-muted-foreground">{label}</span>
      <b className="num shrink-0">{value}</b>
    </div>
  );
}

export function GeneratorDetailProfessionalLower({
  model,
  events,
  eventError,
  plans,
  maintenanceError,
  trends,
  trendErrors,
  trendsLoading,
  configuredTrendMetrics,
}: Props) {
  const visiblePlans = plans.slice(0, 2).map((plan) => ({
    name: plan.name,
    next:
      [
        plan.hour_remaining != null ? "Em " + plan.hour_remaining.toFixed(0) + " h" : "",
        plan.day_remaining != null ? "Em " + plan.day_remaining.toFixed(0) + " d" : "",
      ]
        .filter(Boolean)
        .join(" · ") || "N/D",
    badge: maintenancePlanBadge(plan.state),
  }));

  // FAB-0126 (1): o quadro ALARMES mostra só eventos DESTE gerador e só de nível de alarme
  // (aviso/falha). Evento informativo (ex.: "Gerador G-213 cadastrado", que guarda a TAG do
  // momento do cadastro) não é alarme. Data + hora, nunca só a hora.
  const eventRows = detailAlarmEvents(events, model.alarmGen.id)
    .slice(0, 3)
    .map((event) => ({
      time: new Date(event.created_at * 1000).toLocaleString("pt-BR", {
        day: "2-digit",
        month: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
      }),
      message: userMessage(event.message),
      tone:
        event.level === "FAULT" || event.level === "ERROR"
          ? ("err" as const)
          : event.level === "WARN" || event.level === "WARNING"
            ? ("warn" as const)
            : ("info" as const),
    }));

  // FAB-0123: alarme DSE explicado pelo backend (page 154 quando lida; senão a classe do bitfield).
  const dseStatusRows = dseAlarmRows(model.alarmGen, model.controllerStatusFlagsRaw, "dse").map(
    (row) => ({
      time: "ATIVO",
      message: row.message,
      tone: row.severity === "warning" ? ("warn" as const) : ("err" as const),
    }),
  );
  const alarmRows = [...dseStatusRows, ...eventRows].slice(0, 3);
  const alarmPanel = detailAlarmPanel(alarmRows.length, model.alarms);
  const alarmsOk = alarmPanel === "ok";

  const paramSkip = new Set([
    "modo de operação",
    "modo atual",
    "frequência",
    "frequência da rede",
    "tensão",
    "fonte selecionada",
    "gcb",
    "mcb",
    "potência nominal",
  ]);
  const uniqueParams = model.parameters
    .filter((row) => !paramSkip.has(row.label.toLowerCase()))
    .slice(0, 6);

  const showMainsHistory =
    model.hasMainsSource &&
    [
      "mains_voltage_l1",
      "mains_voltage_l2",
      "mains_voltage_l3",
      "mains_frequency",
      "mains_power_kw",
    ].some((key) => configuredTrendMetrics.has(key));

  const historyPanels: Array<{
    title: string;
    subtitle?: string;
    series: TrendSeriesSpec[];
  }> = [
    {
      title: "Tensão do gerador · L1 L2 L3",
      series: [
        { key: "voltage_l1", label: "L1", unit: "V", current: model.genL1, tone: "var(--info)" },
        { key: "voltage_l2", label: "L2", unit: "V", current: model.genL2, tone: "var(--online)" },
        { key: "voltage_l3", label: "L3", unit: "V", current: model.genL3, tone: "var(--primary)" },
      ],
    },
    {
      title: "Corrente do gerador · I1 I2 I3",
      series: [
        { key: "current_l1", label: "I1", unit: "A", current: model.genI1, tone: "var(--info)" },
        { key: "current_l2", label: "I2", unit: "A", current: model.genI2, tone: "var(--online)" },
        { key: "current_l3", label: "I3", unit: "A", current: model.genI3, tone: "var(--primary)" },
      ],
    },
    {
      title: "Potência ativa",
      series: [
        {
          key: "power_kw",
          label: "Potência",
          unit: "kW",
          current: model.load,
          tone: "var(--online)",
        },
      ],
    },
    {
      title: "Frequência do gerador",
      series: [
        {
          key: "frequency",
          label: "Frequência",
          unit: "Hz",
          current: model.frequency,
          digits: 1,
          tone: "var(--chart-2)",
        },
      ],
    },
  ];

  if (showMainsHistory) {
    historyPanels.push(
      {
        title: "Tensão da rede · L1 L2 L3",
        subtitle: "Histórico real da concessionária · 24 horas",
        series: [
          {
            key: "mains_voltage_l1",
            label: "L1",
            unit: "V",
            current: model.mainsL1,
            tone: "var(--info)",
          },
          {
            key: "mains_voltage_l2",
            label: "L2",
            unit: "V",
            current: model.mainsL2,
            tone: "var(--online)",
          },
          {
            key: "mains_voltage_l3",
            label: "L3",
            unit: "V",
            current: model.mainsL3,
            tone: "var(--primary)",
          },
        ],
      },
      {
        title: "Frequência / potência da rede",
        subtitle: "Histórico real da concessionária · 24 horas",
        series: [
          {
            key: "mains_frequency",
            label: "Hz",
            unit: "Hz",
            current: model.mainsFrequency,
            digits: 1,
            tone: "var(--chart-2)",
          },
          {
            key: "mains_power_kw",
            label: "kW",
            unit: "kW",
            current: model.mainsPower,
            tone: "var(--online)",
          },
        ],
      },
    );
  }

  return (
    <div className="gen-detail-lower grid min-h-0 flex-1 grid-rows-[auto_minmax(178px,1fr)_82px_auto] gap-1.5 overflow-hidden">
      <div className="grid min-h-0 gap-1.5 xl:grid-cols-12">
        <section className="gen-detail-section min-h-0 overflow-hidden rounded-xl p-1.5 xl:col-span-7">
          <h2 className="mb-0.5 flex items-center gap-1.5 text-[11px] font-extrabold">
            <Gauge className="size-3 text-primary" /> Instantâneo
          </h2>
          <div className="grid grid-cols-4 gap-1">
            <NeedleGauge
              label="KW"
              unit="kW"
              value={model.load}
              max={powerGaugeMax(model.load, model.nominalPower)}
            />
            <NeedleGauge label="RPM" unit="rpm" value={model.rpm} max={model.rpmGaugeMax} />
            <NeedleGauge
              label="Óleo"
              unit={model.oilUnit}
              value={model.oil}
              max={model.oilGaugeMax}
              digits={1}
            />
            <NeedleGauge
              label="Temp."
              unit={model.tempUnit}
              value={model.temp}
              max={model.tempGaugeMax}
            />
          </div>
        </section>

        <section className="gen-detail-section min-h-0 overflow-hidden rounded-xl p-1.5 xl:col-span-5">
          <div className="mb-0.5 flex items-center justify-between gap-2">
            <h2 className="text-[11px] font-extrabold">ESTADO DO MOTOR</h2>
            <span
              className={cn(
                "rounded-sm border px-1.5 py-0.5 text-[9px] font-bold tracking-wider",
                model.running
                  ? "border-online/40 bg-online/15 text-online"
                  : "border-border bg-muted text-muted-foreground",
              )}
            >
              {model.runningKnown ? (model.running ? "EM FUNCIONAMENTO" : "PARADO") : "N/D"}
            </span>
          </div>
          <EngineRow
            icon={<Gauge className="size-3" />}
            label="Pressão do óleo"
            value={unitText(model.oil, model.oilUnit, 1)}
          />
          <EngineRow
            icon={<Thermometer className="size-3" />}
            label="Temperatura da água"
            value={unitText(model.temp, model.tempUnit, 0)}
          />
          <EngineRow
            icon={<Fuel className="size-3" />}
            label={
              model.lastKnown.fuel
                ? "Nível de combustível (última leitura)"
                : "Nível de combustível"
            }
            value={unitText(model.fuel, model.fuelUnit, 0)}
          />
          <EngineRow
            icon={<Battery className="size-3" />}
            label="Bateria"
            value={unitText(model.batt, "V", 1)}
          />
          <EngineRow
            icon={<Zap className="size-3" />}
            label="Alternador de carga (D+)"
            value={unitText(model.alt, "V", 1)}
          />
          <EngineRow
            icon={<Clock3 className="size-3" />}
            label={model.lastKnown.runHours ? "Horímetro (última leitura)" : "Horímetro"}
            value={unitText(model.runHours, "h", 1)}
          />
          <EngineRow
            icon={<Wrench className="size-3" />}
            label={model.lastKnown.maintenance ? "Manutenção (última leitura)" : "Manutenção"}
            value={
              model.maintenance != null &&
              Number.isFinite(model.maintenance) &&
              model.maintenance < 0
                ? "Vencida"
                : unitText(model.maintenance, "h", 0)
            }
          />
          <EngineRow
            icon={<Fuel className="size-3" />}
            label="Autonomia"
            value={model.autonomyLabel || "N/D"}
          />
        </section>
      </div>

      <div
        className={cn(
          "grid min-h-0 gap-1.5",
          historyPanels.length > 4 ? "xl:grid-cols-3" : "xl:grid-cols-4",
        )}
        aria-label="Tendências elétricas 24h"
      >
        {historyPanels.map((panel) => (
          <HistoryPanel
            key={panel.title}
            title={panel.title}
            subtitle={panel.subtitle}
            series={panel.series}
            trends={trends}
            configuredTrendMetrics={configuredTrendMetrics}
            trendErrors={trendErrors}
            loading={trendsLoading}
            unavailableReason={model.historyUnavailable}
          />
        ))}
      </div>

      <div className="grid min-h-0 grid-cols-3 gap-1.5" aria-label="Tendências do motor 24h">
        <MiniTrendCard
          title={model.lastKnown.fuel ? "Combustível (última leitura)" : "Combustível"}
          metric="fuel_level"
          unit={model.fuelUnit}
          value={model.fuel}
          tone={model.lastKnown.fuel ? "var(--muted-foreground)" : "var(--online)"}
          trends={trends}
          configuredTrendMetrics={configuredTrendMetrics}
          loading={trendsLoading}
        />
        <MiniTrendCard
          title="Bateria"
          metric="battery_voltage"
          unit="V"
          value={model.batt}
          digits={1}
          tone="var(--alert)"
          trends={trends}
          configuredTrendMetrics={configuredTrendMetrics}
          loading={trendsLoading}
        />
        <MiniTrendCard
          title="Carga do motor"
          metric="engine_load"
          unit="%"
          value={model.engineLoad}
          tone="var(--online)"
          trends={trends}
          configuredTrendMetrics={configuredTrendMetrics}
          loading={trendsLoading}
        />
      </div>

      <div className="grid min-h-0 gap-1.5 xl:grid-cols-12">
        <section className="gen-detail-section min-h-0 overflow-hidden rounded-xl p-1.5 xl:col-span-3">
          <div className="mb-0.5 flex items-center justify-between">
            <h2 className="flex items-center gap-1.5 text-[11px] font-extrabold">
              <Bell className="size-3 text-primary" /> ALARMES
            </h2>
            {alarmsOk ? (
              <span className="rounded-sm border border-online/40 bg-online/15 px-1.5 py-0.5 text-[9px] font-bold text-online">
                OK
              </span>
            ) : null}
          </div>
          {eventError && !alarmRows.length ? (
            <p className="text-[10px] text-offline">{eventError}</p>
          ) : null}
          {alarmsOk ? (
            <p className="text-[11px] text-muted-foreground">Sem alarmes ativos</p>
          ) : alarmPanel === "nd" ? (
            <p className="text-[11px] text-muted-foreground">
              Alarmes: N/D (sem leitura comprovada)
            </p>
          ) : alarmPanel === "count" ? (
            <p className="text-[11px] text-alert">
              {model.alarms} alarme(s) ativo(s) na controladora, sem detalhe
            </p>
          ) : (
            <ul className="space-y-0.5 overflow-hidden">
              {alarmRows.map((event) => (
                <li
                  key={event.time + "-" + event.message}
                  className="flex items-start gap-1 text-[10px]"
                >
                  <span
                    className={
                      event.tone === "err"
                        ? "mt-0.5 text-offline"
                        : event.tone === "warn"
                          ? "mt-0.5 text-alert"
                          : "mt-0.5 text-online"
                    }
                  >
                    {event.tone === "err" ? (
                      <CircleAlert className="size-3" />
                    ) : event.tone === "warn" ? (
                      <Info className="size-3" />
                    ) : (
                      <Bell className="size-3" />
                    )}
                  </span>
                  <span className="num shrink-0 text-muted-foreground">{event.time}</span>
                  <span className="min-w-0 flex-1 truncate">{event.message}</span>
                </li>
              ))}
            </ul>
          )}
        </section>

        <section className="gen-detail-section min-h-0 overflow-hidden rounded-xl p-1.5 xl:col-span-3">
          <h2 className="mb-0.5 flex items-center gap-1.5 text-[11px] font-extrabold">
            <Wrench className="size-3 text-primary" /> Manutenção
          </h2>
          {maintenanceError && !visiblePlans.length ? (
            <p className="text-[10px] text-offline">{maintenanceError}</p>
          ) : visiblePlans.length ? (
            <div className="space-y-0.5">
              {visiblePlans.map((plan) => (
                <div
                  key={plan.name}
                  className="flex items-center justify-between gap-2 text-[11px]"
                >
                  <span className="min-w-0 truncate font-semibold">{plan.name}</span>
                  <span className="shrink-0 text-muted-foreground">{plan.next}</span>
                  <Pill tone={plan.badge.tone}>{plan.badge.label}</Pill>
                </div>
              ))}
            </div>
          ) : (
            <p className="text-[11px] text-muted-foreground">Nenhum plano vinculado.</p>
          )}
          <Link
            to="/p/$slug"
            params={{ slug: "manutencao" }}
            className="mt-0.5 inline-block text-[10px] font-semibold text-primary hover:underline"
          >
            Ver plano
          </Link>
        </section>

        <section className="gen-detail-section min-h-0 overflow-hidden rounded-xl p-1.5 xl:col-span-6">
          <h2 className="mb-0.5 flex items-center gap-1.5 text-[11px] font-extrabold">
            <Settings2 className="size-3 text-primary" /> Parâmetros e acumulados
          </h2>
          {uniqueParams.length ? (
            <div className="grid gap-x-3 overflow-hidden sm:grid-cols-3">
              {uniqueParams.map(({ label, value }) => (
                <div
                  key={label}
                  className="flex items-center justify-between gap-2 border-b border-border/45 py-0.5 text-[10px]"
                >
                  <span className="truncate text-muted-foreground">{label}</span>
                  <b className="num shrink-0 text-right">{value}</b>
                </div>
              ))}
            </div>
          ) : (
            <p className="text-[11px] text-muted-foreground">
              Nominal {unitText(model.nominalPower, "kW")}
            </p>
          )}
        </section>
      </div>
    </div>
  );
}
