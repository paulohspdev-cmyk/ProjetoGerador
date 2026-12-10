import { useCallback, useEffect, useMemo, useRef, useState } from "react";

import { useGenerators } from "@/features/generators/GeneratorsProvider";
import { readGeneratorTelemetry } from "@/features/generators/generator-health";
import { generatorDisplayStatus, isGeneratorAlert, isGeneratorOnline } from "@/data/generators";
import { industrialApi, type IndustrialAlarm, type MaintenancePlan } from "@/lib/industrial-api";
import { rcApi, type SystemDiagnostics } from "@/lib/api";
import { useScadaOps } from "./ScadaOpsProvider";

export type TrafficPort = {
  remotePort: number;
  todayRx: number;
  todayTx: number;
  todayBytes: number;
  monthRx: number;
  monthTx: number;
  monthBytes: number;
};

export type TrafficSummary = {
  day: string;
  month: string;
  todayRx: number;
  todayTx: number;
  todayBytes: number;
  monthRx: number;
  monthTx: number;
  monthBytes: number;
  todaySeries?: number[];
  monthSeries?: number[];
  todayQuota?: number | null;
  monthQuota?: number | null;
  ports: TrafficPort[];
  updatedAt: number;
};

type ProductDiagnostics = SystemDiagnostics & {
  bridge: SystemDiagnostics["bridge"] & { traffic?: TrafficSummary };
};

export type GeneratorStatusSummary = {
  online: number;
  alert: number;
  offline: number;
  unconfigured: number;
};

export type SiteDecisionRow = {
  site: string;
  total: number;
  online: number;
  alert: number;
  offline: number;
};

export type LowFuelRow = {
  tag: string;
  site: string;
  value: number;
};

export type FuelSummary = {
  count: number;
  totalGenerators: number;
  average: number | null;
  min: number | null;
  max: number | null;
  unit: string | null;
  mixedUnits: boolean;
};

export type ModemDecisionRow = {
  remotePort: number;
  label: string;
  connected: boolean;
  today: number;
  month: number;
};

export type WorkSummary = {
  open: number;
  urgent: number;
  running: number;
  planned: number;
  error: boolean;
};

export type MaintenanceSummary = {
  due: number;
  warning: number;
  ok: number;
  error: string | null;
};

export type SeverityBucket = {
  label: string;
  value: number;
  tone: "critical" | "alarm" | "warning" | "info";
};

export function formatBytes(value: number | null | undefined) {
  const bytes = Math.max(0, Number(value || 0));
  if (bytes < 1024) return `${bytes.toFixed(0)} B`;
  if (bytes < 1024 ** 2) return `${(bytes / 1024).toFixed(1)} KB`;
  if (bytes < 1024 ** 3) return `${(bytes / 1024 ** 2).toFixed(1)} MB`;
  return `${(bytes / 1024 ** 3).toFixed(2)} GB`;
}

export function pct(value: number, total: number) {
  if (total <= 0) return 0;
  return Math.min(100, Math.max(0, (value / total) * 100));
}

export function alarmTone(severity: string) {
  if (severity === "fault") return "err" as const;
  if (severity === "alarm" || severity === "warning") return "warn" as const;
  return "info" as const;
}

export function alarmLabel(severity: string) {
  if (severity === "fault") return "Crítico";
  if (severity === "alarm") return "Alto";
  if (severity === "warning") return "Médio";
  return "Baixo";
}

export function friendlyAlarmMessage(alarm: IndustrialAlarm) {
  if (alarm.code === "COMM_LOSS") return "Falha de comunicação com equipamento em campo.";
  if (/rapid|scada|binding|modbus|device|controller pack|canal/i.test(alarm.message)) {
    return "Ocorrência de comunicação requer verificação.";
  }
  return alarm.message || "Ocorrência ativa requer verificação.";
}

function isOpenWorkOrder(status: string) {
  return !/conclu|cancel|fechad/i.test(status);
}

export function useOverviewDecisionModel() {
  const {
    generators,
    ready: generatorsReady,
    error: generatorsError,
    refresh: refreshGenerators,
  } = useGenerators();
  const { workOrders, error: opsError, refresh: refreshOps } = useScadaOps();
  const [diag, setDiag] = useState<ProductDiagnostics | null>(null);
  const [alarms, setAlarms] = useState<IndustrialAlarm[]>([]);
  const [maintenance, setMaintenance] = useState<MaintenancePlan[]>([]);
  const [diagError, setDiagError] = useState<string | null>(null);
  const [alarmError, setAlarmError] = useState<string | null>(null);
  const [maintenanceError, setMaintenanceError] = useState<string | null>(null);
  const [updatedAt, setUpdatedAt] = useState<Date | null>(null);
  const inFlightRef = useRef<Promise<void> | null>(null);
  const alarmsInFlightRef = useRef<Promise<void> | null>(null);
  const consecutiveErrorsRef = useRef(0);
  const alarmErrorsRef = useRef(0);
  const mountedRef = useRef(true);

  const refreshAlarms = useCallback(async () => {
    if (alarmsInFlightRef.current) return alarmsInFlightRef.current;
    const task = (async () => {
      try {
        const rows = await industrialApi.alarms.list(true);
        if (!mountedRef.current) return;
        alarmErrorsRef.current = 0;
        setAlarms(rows);
        setAlarmError(null);
        setUpdatedAt(new Date());
      } catch (err) {
        if (!mountedRef.current) return;
        alarmErrorsRef.current += 1;
        setAlarmError(err instanceof Error ? err.message : "Falha ao consultar alarmes.");
      }
    })();
    alarmsInFlightRef.current = task.finally(() => {
      alarmsInFlightRef.current = null;
    });
    return alarmsInFlightRef.current;
  }, []);

  const refreshOperational = useCallback(async () => {
    if (inFlightRef.current) return inFlightRef.current;
    const task = (async () => {
      const [healthResult, alarmResult, maintenanceResult] = await Promise.allSettled([
        rcApi.system.health(),
        industrialApi.alarms.list(true),
        industrialApi.maintenance.list(),
      ]);
      if (!mountedRef.current) return;

      const anyFailed =
        healthResult.status === "rejected" ||
        alarmResult.status === "rejected" ||
        maintenanceResult.status === "rejected";
      const anySucceeded =
        healthResult.status === "fulfilled" ||
        alarmResult.status === "fulfilled" ||
        maintenanceResult.status === "fulfilled";
      consecutiveErrorsRef.current = anyFailed ? consecutiveErrorsRef.current + 1 : 0;

      if (healthResult.status === "fulfilled") {
        setDiag(healthResult.value as ProductDiagnostics);
        setDiagError(null);
      } else {
        setDiagError(
          healthResult.reason instanceof Error
            ? healthResult.reason.message
            : "Falha ao consultar comunicação.",
        );
      }

      if (alarmResult.status === "fulfilled") {
        alarmErrorsRef.current = 0;
        setAlarms(alarmResult.value);
        setAlarmError(null);
      } else {
        alarmErrorsRef.current += 1;
        setAlarmError(
          alarmResult.reason instanceof Error
            ? alarmResult.reason.message
            : "Falha ao consultar alarmes.",
        );
      }

      if (maintenanceResult.status === "fulfilled") {
        setMaintenance(maintenanceResult.value);
        setMaintenanceError(null);
      } else {
        setMaintenanceError(
          maintenanceResult.reason instanceof Error
            ? maintenanceResult.reason.message
            : "Falha ao consultar manutenção.",
        );
      }
      if (anySucceeded) {
        setUpdatedAt(new Date());
      }
    })();
    inFlightRef.current = task.finally(() => {
      inFlightRef.current = null;
    });
    return inFlightRef.current;
  }, []);

  useEffect(() => {
    mountedRef.current = true;
    let stopped = false;
    let timer: number | null = null;
    let alarmTimer: number | null = null;

    const clearTimers = () => {
      if (timer !== null) {
        window.clearTimeout(timer);
        timer = null;
      }
      if (alarmTimer !== null) {
        window.clearTimeout(alarmTimer);
        alarmTimer = null;
      }
    };

    const schedule = () => {
      if (stopped || document.hidden) return;
      if (timer !== null) window.clearTimeout(timer);
      const delay = Math.min(30_000 * 2 ** Math.min(consecutiveErrorsRef.current, 1), 60_000);
      timer = window.setTimeout(async () => {
        timer = null;
        if (stopped || document.hidden) return;
        await refreshOperational();
        schedule();
      }, delay);
    };

    const scheduleAlarms = () => {
      if (stopped || document.hidden) return;
      if (alarmTimer !== null) window.clearTimeout(alarmTimer);
      // Alarmes no overview mantêm cadência efetiva <= 30 s (15 s normal, teto 30 s em backoff).
      const delay = Math.min(15_000 * 2 ** Math.min(alarmErrorsRef.current, 1), 30_000);
      alarmTimer = window.setTimeout(async () => {
        alarmTimer = null;
        if (stopped || document.hidden) return;
        await refreshAlarms();
        scheduleAlarms();
      }, delay);
    };

    const onVisibility = () => {
      if (stopped) return;
      if (document.hidden) {
        clearTimers();
      } else {
        clearTimers();
        void refreshOperational().finally(() => {
          schedule();
          scheduleAlarms();
        });
      }
    };

    document.addEventListener("visibilitychange", onVisibility);
    if (!document.hidden) {
      void refreshOperational().finally(() => {
        schedule();
        scheduleAlarms();
      });
    }
    return () => {
      stopped = true;
      mountedRef.current = false;
      clearTimers();
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [refreshAlarms, refreshOperational]);

  const fleet = generators;

  const activeAlarms = useMemo(
    () =>
      [...alarms]
        .filter((alarm) => alarm.active)
        .sort((a, b) => Number(b.last_seen || 0) - Number(a.last_seen || 0)),
    [alarms],
  );

  const generatorStatus = useMemo<GeneratorStatusSummary>(
    () => ({
      online: fleet.filter(isGeneratorOnline).length,
      alert: fleet.filter(isGeneratorAlert).length,
      offline: fleet.filter((generator) =>
        ["offline", "stale"].includes(generatorDisplayStatus(generator)),
      ).length,
      unconfigured: fleet.filter((generator) => generator.status === "nao_configurado").length,
    }),
    [fleet],
  );

  const fuel = useMemo<FuelSummary>(() => {
    const measured = fleet
      .map((generator) => {
        const telemetry = readGeneratorTelemetry(generator);
        return telemetry.fuel == null || !telemetry.fuelUnit
          ? null
          : { value: telemetry.fuel, unit: telemetry.fuelUnit };
      })
      .filter((row): row is { value: number; unit: string } => row != null);
    const units = new Set(measured.map((row) => row.unit));
    const mixedUnits = units.size > 1;
    const unit = units.size === 1 ? ([...units][0] ?? null) : null;
    const readings =
      unit == null ? [] : measured.filter((row) => row.unit === unit).map((row) => row.value);
    return {
      count: measured.length,
      totalGenerators: fleet.length,
      average:
        readings.length && !mixedUnits
          ? readings.reduce((sum, value) => sum + value, 0) / readings.length
          : null,
      min: readings.length && !mixedUnits ? Math.min(...readings) : null,
      max: readings.length && !mixedUnits ? Math.max(...readings) : null,
      unit,
      mixedUnits,
    };
  }, [fleet]);

  const bridgeFresh = diag?.bridge.statusFresh === true;
  const sessions = useMemo(
    () => [...(diag?.bridge.sessions ?? [])].sort((a, b) => a.remotePort - b.remotePort),
    [diag],
  );
  const connectedModems = bridgeFresh ? sessions.filter((session) => session.connected).length : 0;
  const traffic = diag?.bridge.traffic;
  const trafficByPort = useMemo(
    () => new Map((traffic?.ports ?? []).map((item) => [item.remotePort, item])),
    [traffic],
  );
  const modemRows = useMemo<ModemDecisionRow[]>(
    () =>
      sessions.map((session, index) => {
        const usage = trafficByPort.get(session.remotePort);
        return {
          remotePort: session.remotePort,
          label: `Modem ${String(index + 1).padStart(2, "0")}`,
          connected: session.connected,
          today: usage?.todayBytes ?? 0,
          month: usage?.monthBytes ?? 0,
        };
      }),
    [sessions, trafficByPort],
  );
  const maxMonthTraffic = Math.max(1, ...modemRows.map((item) => item.month));

  const openWorkOrders = useMemo(
    () => workOrders.filter((workOrder) => isOpenWorkOrder(workOrder.status)),
    [workOrders],
  );
  const work: WorkSummary = {
    open: openWorkOrders.length,
    urgent: openWorkOrders.filter((item) => /urgente/i.test(item.status)).length,
    running: openWorkOrders.filter((item) => /andamento/i.test(item.status)).length,
    planned: openWorkOrders.filter((item) => /planejada/i.test(item.status)).length,
    error: Boolean(opsError),
  };

  const maintenanceSummary: MaintenanceSummary = {
    due: maintenance.filter((item) => item.enabled && item.state === "due").length,
    warning: maintenance.filter((item) => item.enabled && item.state === "warning").length,
    ok: maintenance.filter((item) => item.enabled && item.state === "ok").length,
    error: maintenanceError,
  };

  const severity: SeverityBucket[] = [
    {
      label: "Crítico",
      value: activeAlarms.filter((item) => item.severity === "fault").length,
      tone: "critical",
    },
    {
      label: "Alto",
      value: activeAlarms.filter((item) => item.severity === "alarm").length,
      tone: "alarm",
    },
    {
      label: "Médio",
      value: activeAlarms.filter((item) => item.severity === "warning").length,
      tone: "warning",
    },
    {
      label: "Baixo",
      value: activeAlarms.filter((item) => !["fault", "alarm", "warning"].includes(item.severity))
        .length,
      tone: "info",
    },
  ];
  const severityMax = Math.max(1, ...severity.map((item) => item.value));

  const sites = useMemo<SiteDecisionRow[]>(() => {
    const grouped = new Map<string, SiteDecisionRow>();
    for (const generator of fleet) {
      const current = grouped.get(generator.site) ?? {
        site: generator.site,
        total: 0,
        online: 0,
        alert: 0,
        offline: 0,
      };
      current.total += 1;
      const state = generatorDisplayStatus(generator);
      if (state === "online") current.online += 1;
      if (state === "alerta") current.alert += 1;
      if (state === "offline" || state === "stale") current.offline += 1;
      grouped.set(generator.site, current);
    }
    return [...grouped.values()].sort((a, b) => b.total - a.total || a.site.localeCompare(b.site));
  }, [fleet]);

  const lowFuel = useMemo<LowFuelRow[]>(
    () =>
      fleet
        .map((generator) => {
          const telemetry = readGeneratorTelemetry(generator);
          if (telemetry.fuel == null || telemetry.fuelUnit !== "%") return null;
          return { tag: generator.tag, site: generator.site, value: telemetry.fuel };
        })
        .filter((row): row is LowFuelRow => row != null)
        .sort((a, b) => a.value - b.value)
        .slice(0, 6),
    [fleet],
  );

  const siteByGenerator = useMemo(
    () => Object.fromEntries(fleet.map((generator) => [generator.id, generator.site])),
    [fleet],
  );

  const sitesWithAttention = useMemo(() => {
    const generatorSite = new Map(fleet.map((generator) => [generator.id, generator.site]));
    return new Set(
      activeAlarms
        .map((alarm) => (alarm.generator_id ? generatorSite.get(alarm.generator_id) : undefined))
        .filter((site): site is string => Boolean(site)),
    ).size;
  }, [activeAlarms, fleet]);

  const retryAll = () => {
    void refreshGenerators();
    void refreshOps();
    void refreshOperational();
  };

  return {
    demo: false,
    updatedAt,
    retryAll,
    hasAnyError: Boolean(
      generatorsError || diagError || alarmError || maintenanceError || opsError,
    ),
    generatorsReady,
    generatorsError,
    totalGenerators: fleet.length,
    generatorStatus,
    fuel,
    bridgeFresh,
    modemCount: sessions.length,
    connectedModems,
    traffic,
    modemRows,
    maxMonthTraffic,
    communicationLoading: !diag && !diagError,
    activeAlarms,
    alarmError,
    sites,
    lowFuel,
    siteByGenerator,
    sitesWithAttention,
    work,
    maintenance: maintenanceSummary,
    severity,
    severityMax,
  };
}
