import { useEffect, useState } from "react";

import { industrialApi, type IndustrialAlarm } from "@/lib/industrial-api";

export type ActiveAlarmsSnapshot = {
  alarms: IndustrialAlarm[];
  error: string | null;
};

let cachedAlarms: IndustrialAlarm[] | null = null;
let cachedError: string | null = null;
let inflight: Promise<ActiveAlarmsSnapshot> | null = null;
let sharedTimer: number | null = null;
let sharedIntervalMs = 15000;
let listenersAttached = false;
const listeners = new Set<(snapshot: ActiveAlarmsSnapshot) => void>();

function currentSnapshot(): ActiveAlarmsSnapshot {
  return { alarms: cachedAlarms ?? [], error: cachedError };
}

function notifyAll() {
  const snap = currentSnapshot();
  for (const listener of listeners) listener(snap);
}

export function resetActiveAlarmsCache() {
  cachedAlarms = null;
  cachedError = null;
  inflight = null;
  notifyAll();
}

async function loadActiveAlarms(force = false): Promise<ActiveAlarmsSnapshot> {
  if (!force && cachedAlarms !== null && cachedError === null) return currentSnapshot();
  if (!inflight) {
    inflight = industrialApi.alarms
      .list(true)
      .then((rows) => {
        cachedAlarms = rows.filter((row) => row.active);
        cachedError = null;
        const snap = currentSnapshot();
        notifyAll();
        return snap;
      })
      .catch((err) => {
        cachedError =
          err instanceof Error ? err.message : "Falha ao consultar alarmes industriais ativos.";
        const snap = currentSnapshot();
        notifyAll();
        return snap;
      })
      .finally(() => {
        inflight = null;
      });
  }
  return inflight;
}

function onUnauthorized() {
  resetActiveAlarmsCache();
}

function onVisibilityChange() {
  if (typeof document !== "undefined" && !document.hidden && listeners.size > 0) {
    void loadActiveAlarms(true);
  }
}

function startSharedPolling(pollMs: number) {
  if (typeof window === "undefined") return;
  if (!listenersAttached) {
    window.addEventListener("rc:unauthorized", onUnauthorized);
    if (typeof document !== "undefined") {
      document.addEventListener("visibilitychange", onVisibilityChange);
    }
    listenersAttached = true;
  }
  if (sharedTimer !== null && pollMs >= sharedIntervalMs) return;
  if (sharedTimer !== null) window.clearInterval(sharedTimer);
  sharedIntervalMs = pollMs;
  sharedTimer = window.setInterval(() => {
    if (typeof document !== "undefined" && document.hidden) return;
    void loadActiveAlarms(true);
  }, sharedIntervalMs);
}

function stopSharedPollingIfIdle() {
  if (listeners.size > 0) return;
  if (sharedTimer !== null && typeof window !== "undefined") {
    window.clearInterval(sharedTimer);
    sharedTimer = null;
  }
  if (listenersAttached && typeof window !== "undefined") {
    window.removeEventListener("rc:unauthorized", onUnauthorized);
    if (typeof document !== "undefined") {
      document.removeEventListener("visibilitychange", onVisibilityChange);
    }
    listenersAttached = false;
  }
}

/** Shared active industrial alarms state (single timer and single fetch across all mounted cards). */
export function useActiveIndustrialAlarmsState(pollMs = 15000): ActiveAlarmsSnapshot {
  const [snapshot, setSnapshot] = useState<ActiveAlarmsSnapshot>(currentSnapshot);

  useEffect(() => {
    let alive = true;
    const onUpdate = (next: ActiveAlarmsSnapshot) => {
      if (alive) setSnapshot(next);
    };
    listeners.add(onUpdate);
    startSharedPolling(pollMs);
    void loadActiveAlarms();

    return () => {
      alive = false;
      listeners.delete(onUpdate);
      stopSharedPollingIfIdle();
    };
  }, [pollMs]);

  return snapshot;
}

/** Shared active industrial alarms list (backward-compatible wrapper). */
export function useActiveIndustrialAlarms(pollMs = 15000): IndustrialAlarm[] {
  return useActiveIndustrialAlarmsState(pollMs).alarms;
}
