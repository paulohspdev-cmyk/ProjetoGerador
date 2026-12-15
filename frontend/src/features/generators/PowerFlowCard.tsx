import { useEffect, useMemo, useState } from "react";
import { Link } from "@tanstack/react-router";

import { useAuth } from "@/features/auth/AuthProvider";
import { useCommandGuard } from "@/features/scada/ScadaOpsProvider";
import {
  generatorDisplayStatus,
  commandAvailability,
  generatorState,
  generatorStateReason,
  isGeneratorConnected,
  userMessage,
  type Generator,
} from "@/data/generators";
import { rcApi, type IndustrialCommandAction } from "@/lib/api";
import type { IndustrialAlarm } from "@/lib/industrial-api";
import { cn } from "@/lib/utils";

import { useGenerators } from "./GeneratorsProvider";
import {
  IN_PROGRESS_COOLDOWN_MS,
  setCommandCooldown,
  useCommandCooldown,
} from "./command-cooldown";
import { readGeneratorTelemetry } from "./generator-health";
import { hasFreshMetric, metricNumber } from "./generator-metrics";
import { hasPositiveMeasurement, isPositiveMeasurement } from "./generator-presence";
import { communicationStatusLabel, dseAlarmRows } from "./dse-alarm-display";
import { useActiveIndustrialAlarmsState } from "./use-active-alarms";
import { VerticalControls, headerMode } from "./vertical-card/VerticalControls";
import {
  VerticalEngine,
  VerticalTables,
  type ElectricalRow,
  type GeneratorAlarmRow,
} from "./vertical-card/VerticalTelemetrySections";
import { VerticalPowerFlow } from "./vertical-card/VerticalPowerFlow";
import { VerticalPowerGauge } from "./vertical-card/VerticalPowerGauge";
import { RpmGauge } from "./RpmGauge";
import "./vertical-card/vertical-reference-card.css";

import { formatNumber, formatUnit } from "./vertical-card/cardFormat";

function controllerVendor(gen: Generator) {
  const text = (
    String(gen.controllerType ?? "") +
    " " +
    String(gen.controller ?? "")
  ).toLowerCase();
  if (text.includes("dse") || text.includes("deep sea")) return "dse";
  if (text.includes("comap") || text.includes("inteli")) return "comap";
  return "generic";
}

function dseStatusAlarmRows(gen: Generator): GeneratorAlarmRow[] {
  return dseAlarmRows(
    gen,
    metricNumber(gen, "controller_status_flags_raw", undefined),
    controllerVendor(gen),
  );
}

function alarmsForGenerator(gen: Generator, all: IndustrialAlarm[]): GeneratorAlarmRow[] {
  const matched = all
    .filter(
      (row) =>
        row.active &&
        (row.generator_id === gen.id ||
          row.asset_id === gen.id ||
          row.generator_id === gen.tag ||
          row.asset_id === gen.tag),
    )
    .sort((a, b) => (b.last_seen || 0) - (a.last_seen || 0));

  if (matched.length) {
    return matched.map((row) => ({
      key: row.alarm_key,
      severity: row.severity,
      message: row.message,
      code: row.code,
    }));
  }

  const rows: GeneratorAlarmRow[] = [];
  if (gen.telemetryStale) {
    rows.push({
      key: `${gen.id}-stale`,
      severity: "warning",
      message: "Telemetria desatualizada",
      code: "STALE",
    });
  }
  const dseRows = dseStatusAlarmRows(gen);
  rows.push(...dseRows);
  if ((gen.status === "alerta" || (gen.alarms ?? 0) > 0) && !dseRows.length) {
    rows.push({
      key: `${gen.id}-alert`,
      severity: "alarm",
      message: userMessage(gen.lastError) || "Controlador em alarme — verificar no local",
      code: (gen.alarms ?? 0) > 0 ? `ALM×${gen.alarms}` : "ALERT",
    });
  }
  return rows;
}

export type CardCommandFeedback = {
  tone: "success" | "warning" | "error";
  text: string;
};

export { IN_PROGRESS_COOLDOWN_MS };

export function classifyCardCommandFeedback(
  label: string,
  result: {
    ok?: boolean | undefined;
    feedback_confirmed?: boolean | undefined;
    state?: string | undefined;
    reason?: string | null | undefined;
  },
): CardCommandFeedback {
  if (result.state === "in_progress") {
    return {
      tone: "warning",
      text: result.reason || `Comando ${label} em andamento, aguarde — não repita o comando`,
    };
  }
  const failed = result.ok === false || result.state === "failed" || result.state === "rejected";
  const confirmed = !failed && result.ok === true && result.feedback_confirmed === true;
  if (confirmed) {
    return {
      tone: "success",
      text: result.reason || label + " confirmado pelo controlador",
    };
  }
  if (failed) {
    return {
      tone: "error",
      text: result.reason || label + " rejeitado ou sem confirmação física",
    };
  }
  return {
    tone: "warning",
    text: result.reason || label + " sem confirmação física",
  };
}

export function PowerFlowCard({ gen }: { gen: Generator }) {
  const { can } = useAuth();
  const { refresh } = useGenerators();
  const confirmCmd = useCommandGuard();
  const { alarms: industrialAlarms, error: alarmsError } = useActiveIndustrialAlarmsState();
  return <CardView gen={gen} ops={{ can, refresh, confirmCmd, industrialAlarms, alarmsError }} />;
}

type Operations = {
  can: (permission: "operate") => boolean;
  refresh: () => Promise<void>;
  confirmCmd: (label: string) => boolean;
  industrialAlarms: IndustrialAlarm[];
  alarmsError: string | null;
};

export function RentalCard({ gen, endDate }: { gen: Generator; endDate: string }) {
  return <CardView gen={gen} endDate={endDate} />;
}

function CardView({ gen, ops, endDate }: { gen: Generator; ops?: Operations; endDate?: string }) {
  const { can, refresh, confirmCmd, industrialAlarms, alarmsError } = ops ?? {
    can: () => false,
    refresh: async () => {},
    confirmCmd: () => false,
    industrialAlarms: [],
    alarmsError: null,
  };
  const [commandBusy, setCommandBusy] = useState<IndustrialCommandAction | null>(null);
  const [commandMessage, setCommandMessage] = useState<CardCommandFeedback | null>(null);
  useEffect(() => {
    if (!commandMessage || commandMessage.tone !== "success") return;
    const timer = window.setTimeout(() => setCommandMessage(null), 4000);
    return () => window.clearTimeout(timer);
  }, [commandMessage]);

  const telemetry = readGeneratorTelemetry(gen);
  const {
    rpm,
    oil,
    oilUnit,
    coolant,
    coolantUnit,
    fuel,
    fuelUnit,
    fuelOutOfRange,
    autonomyHours,
    battery,
    alternator,
    maintenance,
    runHours,
    frequency,
    mainsFrequency,
    powerKw,
    powerFactor,
    nominalPower,
    currentL1,
    currentL2,
    currentL3,
  } = telemetry;

  const vendor = controllerVendor(gen);
  const dse = vendor === "dse";
  // UNKNOWN preserva o diagrama completo. Só omitimos a rede quando a
  // topologia cadastrada foi explicitamente homologada como genset_only.
  const hasMainsSource = gen.powerTopology !== "genset_only";
  const runningKnown = rpm != null && hasFreshMetric(gen, "rpm");
  const running = runningKnown && isPositiveMeasurement(rpm);
  const mcbKnown = hasFreshMetric(gen, "mcb_closed");
  const gcbKnown = hasFreshMetric(gen, "gcb_closed");
  const modeKnown = hasFreshMetric(gen, "controller_mode_raw");

  const mainsL1 = metricNumber(gen, "mains_voltage_l1", gen.mains.l1);
  const mainsL2 = metricNumber(gen, "mains_voltage_l2", gen.mains.l2);
  const mainsL3 = metricNumber(gen, "mains_voltage_l3", gen.mains.l3);
  const mainsVoltageKnown = ["mains_voltage_l1", "mains_voltage_l2", "mains_voltage_l3"].some(
    (key) => hasFreshMetric(gen, key),
  );
  const mainsFrequencyKnown = hasFreshMetric(gen, "mains_frequency");
  const mainsKnown = mainsVoltageKnown || mainsFrequencyKnown;
  const mainsPresent =
    mainsKnown &&
    hasPositiveMeasurement([
      mainsL1,
      mainsL2,
      mainsL3,
      mainsFrequencyKnown ? mainsFrequency : null,
    ]);

  const genL1 = metricNumber(gen, "voltage_l1", gen.gen.l1);
  const genL2 = metricNumber(gen, "voltage_l2", gen.gen.l2);
  const genL3 = metricNumber(gen, "voltage_l3", gen.gen.l3);
  const genPowerFactorL1 = metricNumber(gen, "power_factor_l1", undefined);
  const genPowerFactorL2 = metricNumber(gen, "power_factor_l2", undefined);
  const genPowerFactorL3 = metricNumber(gen, "power_factor_l3", undefined);
  const generatorVoltageKnown = ["voltage_l1", "voltage_l2", "voltage_l3"].some((key) =>
    hasFreshMetric(gen, key),
  );
  const generatorFrequencyKnown = hasFreshMetric(gen, "frequency");
  const generatorKnown = runningKnown || generatorVoltageKnown || generatorFrequencyKnown;
  const generatorPresent =
    generatorKnown &&
    ((runningKnown && running) ||
      hasPositiveMeasurement([genL1, genL2, genL3, generatorFrequencyKnown ? frequency : null]));
  // Horímetro e contador de partidas continuam disponíveis na telemetria/detalhes,
  // mas foram removidos deliberadamente do card principal. Marcadores do contrato
  // funcional legado: label: "Horímetro"; label: "Partidas"; "number_starts".
  const batteryVoltage = metricNumber(gen, "battery_voltage", battery);
  const currentValues = [currentL1, currentL2, currentL3].filter(
    (value): value is number => value != null,
  );
  const currentKnown = currentValues.length > 0;
  // Breaker state requires explicit homologated feedback, even under load.
  const displayGcb = gen.gcb;
  const displayGcbKnown = gcbKnown;

  const electricalRows = useMemo<ElectricalRow[]>(
    () => [
      {
        label: "Rede (V)",
        values: [
          { text: formatNumber(mainsKnown ? mainsL1 : null, 0), source: "mains", title: "L1-N" },
          { text: formatNumber(mainsKnown ? mainsL2 : null, 0), source: "mains", title: "L2-N" },
          { text: formatNumber(mainsKnown ? mainsL3 : null, 0), source: "mains", title: "L3-N" },
        ],
      },
      {
        label: "Gerador (V)",
        values: [
          { text: formatNumber(genL1, 0), source: "generator", title: "L1-N" },
          { text: formatNumber(genL2, 0), source: "generator", title: "L2-N" },
          { text: formatNumber(genL3, 0), source: "generator", title: "L3-N" },
        ],
      },
      {
        label: "Frequência (Hz)",
        alignRight: true,
        values: [
          {
            text: formatNumber(mainsKnown ? mainsFrequency : null, 1),
            source: "mains",
            title: "Rede",
          },
          { text: formatNumber(frequency, 1), source: "generator", title: "Gerador" },
        ],
      },
      {
        label: "Fator de potência",
        values: [
          { text: formatNumber(genPowerFactorL1, 2), source: "generator", title: "L1" },
          { text: formatNumber(genPowerFactorL2, 2), source: "generator", title: "L2" },
          { text: formatNumber(genPowerFactorL3, 2), source: "generator", title: "L3" },
        ],
      },
      {
        label: "Corrente (A)",
        values: [
          {
            text: formatNumber(currentKnown ? currentL1 : null, 0),
            source: "generator",
            title: "L1",
          },
          {
            text: formatNumber(currentKnown ? currentL2 : null, 0),
            source: "generator",
            title: "L2",
          },
          {
            text: formatNumber(currentKnown ? currentL3 : null, 0),
            source: "generator",
            title: "L3",
          },
        ],
      },
    ],
    [
      currentKnown,
      currentL1,
      currentL2,
      currentL3,
      frequency,
      genPowerFactorL1,
      genPowerFactorL2,
      genPowerFactorL3,
      genL1,
      genL2,
      genL3,
      mainsFrequency,
      mainsKnown,
      mainsL1,
      mainsL2,
      mainsL3,
    ],
  );

  const alarmRows = useMemo(
    () => alarmsForGenerator(gen, industrialAlarms),
    [gen, industrialAlarms],
  );

  const inProgressCooldown = useCommandCooldown(
    ops ? gen.id : "rental:" + gen.tag,
    runningKnown,
    running,
  );

  const state = generatorState(gen);
  // R94-F3: comando só com comunicação comprovada (regra única commandAvailability). O mesmo
  // gate habilita os botões e é conferido no handler (canAction).
  const availability = commandAvailability(gen);
  const canOperate = can("operate") && inProgressCooldown === null && availability.available;
  // FAB-0126 (2): motivo explícito quando os comandos estão indisponíveis.
  const commandBlockReason = !can("operate")
    ? "Indisponível: seu perfil não pode comandar"
    : !availability.available
      ? availability.reason
      : inProgressCooldown !== null
        ? "Indisponível: comando em andamento"
        : "";
  const canAction = (action: IndustrialCommandAction) =>
    canOperate && gen.capabilities?.[action] === true;
  const canStart = canAction("start") && runningKnown && !running;
  const canStop = canAction("stop") && runningKnown && running;

  const runCommand = async (action: IndustrialCommandAction) => {
    const label = action.toUpperCase().replaceAll("_", " ");
    if (!canAction(action) || commandBusy || inProgressCooldown !== null || !confirmCmd(label))
      return;

    setCommandBusy(action);
    setCommandMessage(null);
    try {
      const result = await rcApi.generators.command(gen.id, action);
      const feedback = classifyCardCommandFeedback(label, result);
      if (result.state === "in_progress") {
        setCommandCooldown(gen.id, {
          action,
          expectedRunning: action === "start" ? true : action === "stop" ? false : null,
          message: feedback.text,
        });
      }
      setCommandMessage(feedback);
      await refresh();
    } catch (error) {
      setCommandMessage({
        tone: "error",
        text: error instanceof Error ? error.message : "Falha no comando " + label,
      });
    } finally {
      setCommandBusy(null);
    }
  };

  const displayStatus = generatorDisplayStatus(gen);
  const online = isGeneratorConnected(gen);
  // FAB-0126 (8): vocabulário único de estado, com o motivo logo abaixo.
  const statusText =
    displayStatus === "stale"
      ? "SEM COMUNICAÇÃO"
      : state === "comunicando_alarme"
        ? communicationStatusLabel(gen, "COMUNICANDO COM ALARME")
        : state === "online"
          ? "ONLINE"
          : state === "retirado"
            ? "RETIRADO"
            : state === "nao_configurado"
              ? "SEM VÍNCULO"
              : state === "nd"
                ? "ESTADO N/D"
                : "SEM COMUNICAÇÃO";
  const statusReason = generatorStateReason(gen);
  const statusClass =
    state === "comunicando_alarme"
      ? "is-alert"
      : state === "online"
        ? "is-online"
        : state === "retirado" || state === "nao_configurado" || state === "nd"
          ? "is-unconfigured"
          : "is-offline";
  const modeLabel = headerMode(gen.mode, modeKnown);

  return (
    <article
      data-power-factor={formatNumber(powerFactor, 2)}
      className={cn(
        "vref-card",
        dse ? "is-dse" : "is-comap",
        hasMainsSource ? "has-mains-source" : "no-mains-source",
        displayStatus === "alerta" && "has-alert",
        displayStatus === "stale" && "has-stale-telemetry",
      )}
      data-controller-vendor={vendor}
      data-power-topology={gen.powerTopology ?? "unknown"}
      data-power-topology-source={gen.powerTopologySource ?? "unknown"}
      data-mains-state={!mainsKnown ? "unknown" : mainsPresent ? "present" : "absent"}
      data-gcb-state-source={gcbKnown ? "feedback" : "unknown"}
      data-telemetry-state={gen.telemetryStale ? "stale" : online ? "live" : "unavailable"}
    >
      <header className="vref-header">
        <span className={cn("vref-generator-badge", statusClass)}>G</span>
        <div className="vref-header-title">
          {/* FAB-0126 (6): título = código do cadastro (TAG); nome só como subtítulo. */}
          {!ops ? (
            <strong>{gen.tag}</strong>
          ) : (
            <Link to="/p/geradores/$id" params={{ id: gen.id }} title={gen.controller}>
              {gen.tag}
            </Link>
          )}
          {gen.name?.trim() && gen.name.trim() !== gen.tag ? (
            <small className="vref-header-name" title={gen.name}>
              {gen.name}
            </small>
          ) : null}
          <span className={statusClass} title={statusReason || undefined}>
            <i /> {statusText}
          </span>
          {statusReason ? (
            <small className="vref-status-reason" title={gen.lastError || statusReason}>
              {statusReason}
            </small>
          ) : null}
        </div>
      </header>

      <div className="vref-gauges">
        <VerticalPowerGauge
          powerKw={powerKw}
          nominalKw={nominalPower}
          nominalSource={gen.nominalPowerSource ?? null}
        />
        <section className="vref-section vref-rpm" aria-label="Rotação">
          <div className="vref-section-heading">
            <h4>RPM</h4>
          </div>
          <div className="vref-rpm-gauge">
            <RpmGauge
              value={dse ? (rpm ?? 0) : rpm}
              max={gen.metricLimits?.["rpm"]?.displayMax ?? null}
            />
          </div>
        </section>
      </div>

      <VerticalPowerFlow
        readOnly={!ops}
        hasMainsSource={hasMainsSource}
        mainsPresent={mainsPresent}
        mainsKnown={mainsKnown}
        mainsFrequency={mainsFrequency}
        generatorFrequency={frequency}
        generatorPowerKw={powerKw}
        mainsPowerKw={metricNumber(gen, "mains_power_kw", undefined)}
        generatorKnown={generatorKnown}
        generatorPresent={generatorPresent}
        modeLabel={modeLabel}
        mcb={gen.mcb}
        mcbKnown={mcbKnown}
        gcb={displayGcb}
        gcbKnown={displayGcbKnown}
        canMcbOpen={canAction("mcb_open")}
        canMcbClose={canAction("mcb_close")}
        canGcbOpen={canAction("gcb_open")}
        canGcbClose={canAction("gcb_close")}
        busy={commandBusy}
        onCommand={(action) => void runCommand(action)}
      />

      {!ops ? (
        <div className="flex items-center justify-between px-3 text-xs text-slate-200">
          <span>Somente leitura</span>
          <b>Acesso até {endDate}</b>
        </div>
      ) : (
        <VerticalControls
          gen={gen}
          dse={dse}
          modeKnown={modeKnown}
          canOperate={canOperate}
          canStart={canStart}
          canStop={canStop}
          blockReason={commandBlockReason}
          busy={commandBusy}
          onCommand={(action) => void runCommand(action)}
        />
      )}
      {ops &&
        (() => {
          const visibleFeedback =
            commandMessage ??
            (inProgressCooldown
              ? { tone: "warning" as const, text: inProgressCooldown.message }
              : null);
          if (!visibleFeedback) return null;
          return (
            <p
              role={visibleFeedback.tone === "error" ? "alert" : "status"}
              data-command-tone={visibleFeedback.tone}
              className={cn(
                "vref-command-message flex items-center justify-between gap-2",
                visibleFeedback.tone === "error"
                  ? "text-offline"
                  : visibleFeedback.tone === "warning"
                    ? "text-alert"
                    : "text-online",
              )}
            >
              <span>{visibleFeedback.text}</span>
              {commandMessage && visibleFeedback.tone !== "success" && (
                <button
                  type="button"
                  onClick={() => setCommandMessage(null)}
                  aria-label="Fechar aviso de comando"
                  className="shrink-0 rounded px-1 text-xs hover:bg-white/10"
                >
                  ×
                </button>
              )}
            </p>
          );
        })()}

      <VerticalEngine
        oil={oil}
        oilUnit={oilUnit}
        coolant={coolant}
        coolantUnit={coolantUnit}
        fuel={fuel}
        fuelUnit={fuelUnit}
        battery={batteryVoltage}
        alternator={alternator}
        maintenance={maintenance}
        runHours={runHours}
        autonomyHours={autonomyHours}
        fuelOutOfRange={fuelOutOfRange}
        lastKnown={telemetry.lastKnown}
        runningKnown={runningKnown}
        running={running}
      />

      {alarmsError && (
        <p role="alert" data-alarms-error="true" className="vref-command-message text-offline">
          Falha ao consultar alarmes: {alarmsError}
        </p>
      )}
      <VerticalTables
        unavailable={!ops && (!online || (gen.alarms == null && !gen.alarmState))}
        electricalRows={electricalRows}
        alarms={alarmRows}
      />
    </article>
  );
}
