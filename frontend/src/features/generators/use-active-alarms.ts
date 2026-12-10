import { useEffect, useState } from "react";

import { useAuth } from "@/features/auth/AuthProvider";
import { industrialApi, type IndustrialAlarm } from "@/lib/industrial-api";

export type ActiveAlarmsSnapshot = {
  alarms: IndustrialAlarm[];
  error: string | null;
};

let cachedAlarms: IndustrialAlarm[] | null = null;
let cachedError: string | null = null;
let cacheGeneration = 0;
let activeSessionUserId: string | null = null;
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
  cacheGeneration += 1;
  cachedAlarms = null;
  cachedError = null;
  inflight = null;
  notifyAll();
}

export function syncActiveAlarmsSession(userId: string | null) {
  if (userId === activeSessionUserId) return;
  activeSessionUserId = userId;
  resetActiveAlarmsCache();
}

export async function loadActiveAlarms(force = false): Promise<ActiveAlarmsSnapshot> {
  if (!force && cachedAlarms !== null && cachedError === null) return currentSnapshot();
  if (!inflight) {
    const gen = cacheGeneration;
    const req = industrialApi.alarms
      .list(true)
      .then((rows) => {
        if (gen !== cacheGeneration) return currentSnapshot();
        cachedAlarms = rows.filter((row) => row.active);
        cachedError = null;
        const snap = currentSnapshot();
        notifyAll();
        return snap;
      })
      .catch((err) => {
        if (gen !== cacheGeneration) return currentSnapshot();
        cachedError =
          err instanceof Error ? err.message : "Falha ao consultar alarmes industriais ativos.";
        const snap = currentSnapshot();
        notifyAll();
        return snap;
      })
      .finally(() => {
        if (inflight === req) inflight = null;
      });
    inflight = req;
  }
  return inflight;
}

function onUnauthorized() {
  activeSessionUserId = null;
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
  resetActiveAlarmsCache();
}

/** Shared active industrial alarms state (single timer and single fetch across all mounted cards). */
export function useActiveIndustrialAlarmsState(pollMs = 15000): ActiveAlarmsSnapshot {
  const { user } = useAuth();
  const userId = user?.id ?? null;
  const [snapshot, setSnapshot] = useState<ActiveAlarmsSnapshot>(currentSnapshot);

  useEffect(() => {
    syncActiveAlarmsSession(userId);
  }, [userId]);

  useEffect(() => {
    let alive = true;
    const onUpdate = (next: ActiveAlarmsSnapshot) => {
      if (alive) setSnapshot(next);
    };
    listeners.add(onUpdate);
    if (userId) {
      syncActiveAlarmsSession(userId);
      startSharedPolling(pollMs);
      void loadActiveAlarms();
    }

    return () => {
      alive = false;
      listeners.delete(onUpdate);
      stopSharedPollingIfIdle();
    };
  }, [pollMs, userId]);

  return snapshot;
}

/** Shared active industrial alarms list (backward-compatible wrapper). */
export function useActiveIndustrialAlarms(pollMs = 15000): IndustrialAlarm[] {
  return useActiveIndustrialAlarmsState(pollMs).alarms;
}
