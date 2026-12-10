import { useEffect, useState } from "react";

import type { IndustrialCommandAction } from "@/lib/api";

export const IN_PROGRESS_COOLDOWN_MS = 60_000;
export const COMMAND_COOLDOWN_STORAGE_KEY = "rc:command-cooldown:v1";

export type CommandCooldownEntry = {
  action: IndustrialCommandAction;
  expectedRunning: boolean | null;
  expiresAt: number;
  message: string;
};

const listeners = new Set<() => void>();
const memoryStore = new Map<string, CommandCooldownEntry>();
let hydrated = false;
let expiryTimer: number | null = null;
let unauthorizedBound = false;

function hydrateOnce() {
  if (hydrated) return;
  hydrated = true;
  try {
    if (typeof window === "undefined" || typeof window.sessionStorage === "undefined") return;
    const raw = window.sessionStorage.getItem(COMMAND_COOLDOWN_STORAGE_KEY);
    if (!raw) return;
    const parsed = JSON.parse(raw) as unknown;
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return;
    for (const [id, entry] of Object.entries(parsed as Record<string, CommandCooldownEntry>)) {
      if (entry && typeof entry.expiresAt === "number" && !memoryStore.has(id)) {
        memoryStore.set(id, entry);
      }
    }
  } catch {
    // sessionStorage indisponível ou bloqueado: segue com memoryStore como fonte primária.
  }
}

function mirrorToSessionStorage() {
  try {
    if (typeof window === "undefined" || typeof window.sessionStorage === "undefined") return;
    if (memoryStore.size === 0) {
      window.sessionStorage.removeItem(COMMAND_COOLDOWN_STORAGE_KEY);
    } else {
      const serialized: Record<string, CommandCooldownEntry> = {};
      for (const [id, entry] of memoryStore.entries()) {
        serialized[id] = entry;
      }
      window.sessionStorage.setItem(COMMAND_COOLDOWN_STORAGE_KEY, JSON.stringify(serialized));
    }
  } catch {
    // Espelho best-effort: falha de quota/modo privado nunca apaga memoryStore.
  }
}

function pruneExpired(now = Date.now()): boolean {
  hydrateOnce();
  let changed = false;
  for (const [id, entry] of memoryStore.entries()) {
    if (!entry || typeof entry.expiresAt !== "number" || entry.expiresAt <= now) {
      memoryStore.delete(id);
      changed = true;
    }
  }
  if (changed) mirrorToSessionStorage();
  return changed;
}

function notifyAll() {
  for (const listener of listeners) listener();
}

function scheduleNextExpiry() {
  if (typeof window === "undefined") return;
  if (expiryTimer !== null) {
    window.clearTimeout(expiryTimer);
    expiryTimer = null;
  }
  const now = Date.now();
  pruneExpired(now);
  let earliest = Infinity;
  for (const entry of memoryStore.values()) {
    if (entry.expiresAt < earliest) earliest = entry.expiresAt;
  }
  if (!Number.isFinite(earliest)) return;
  const delay = Math.max(0, earliest - now);
  expiryTimer = window.setTimeout(() => {
    expiryTimer = null;
    const changed = pruneExpired(Date.now());
    if (changed) notifyAll();
    scheduleNextExpiry();
  }, delay);
}

function onUnauthorized() {
  clearAllCommandCooldowns();
}

function ensureUnauthorizedListener() {
  if (unauthorizedBound || typeof window === "undefined") return;
  window.addEventListener("rc:unauthorized", onUnauthorized);
  unauthorizedBound = true;
}

export function getCommandCooldown(
  generatorId: string,
  now = Date.now(),
): CommandCooldownEntry | null {
  pruneExpired(now);
  return memoryStore.get(generatorId) ?? null;
}

export function setCommandCooldown(
  generatorId: string,
  input: Omit<CommandCooldownEntry, "expiresAt">,
  durationMs = IN_PROGRESS_COOLDOWN_MS,
  now = Date.now(),
): CommandCooldownEntry {
  ensureUnauthorizedListener();
  pruneExpired(now);
  const entry: CommandCooldownEntry = {
    action: input.action,
    expectedRunning: input.expectedRunning,
    message: input.message,
    expiresAt: now + durationMs,
  };
  memoryStore.set(generatorId, entry);
  mirrorToSessionStorage();
  scheduleNextExpiry();
  notifyAll();
  return entry;
}

export function clearCommandCooldown(generatorId: string) {
  pruneExpired(Date.now());
  if (!memoryStore.delete(generatorId)) return;
  mirrorToSessionStorage();
  scheduleNextExpiry();
  notifyAll();
}

export function clearAllCommandCooldowns() {
  hydrated = true;
  if (expiryTimer !== null && typeof window !== "undefined") {
    window.clearTimeout(expiryTimer);
    expiryTimer = null;
  }
  memoryStore.clear();
  mirrorToSessionStorage();
  notifyAll();
}

export function reconcileCommandCooldown(
  generatorId: string,
  runningKnown: boolean,
  running: boolean | null,
  now = Date.now(),
): boolean {
  const entry = getCommandCooldown(generatorId, now);
  if (!entry || entry.expectedRunning === null) return false;
  if (runningKnown && running === entry.expectedRunning) {
    clearCommandCooldown(generatorId);
    return true;
  }
  return false;
}

export function useCommandCooldown(
  generatorId: string,
  runningKnown: boolean,
  running: boolean | null,
): CommandCooldownEntry | null {
  const [entry, setEntry] = useState<CommandCooldownEntry | null>(() =>
    getCommandCooldown(generatorId),
  );

  useEffect(() => {
    ensureUnauthorizedListener();
    const sync = () => setEntry(getCommandCooldown(generatorId));
    listeners.add(sync);
    sync();
    scheduleNextExpiry();
    return () => {
      listeners.delete(sync);
    };
  }, [generatorId]);

  useEffect(() => {
    reconcileCommandCooldown(generatorId, runningKnown, running);
  }, [generatorId, running, runningKnown]);

  return entry;
}
