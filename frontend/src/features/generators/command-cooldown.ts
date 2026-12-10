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

type CooldownMap = Record<string, CommandCooldownEntry>;

const listeners = new Set<() => void>();
let expiryTimer: number | null = null;
let unauthorizedBound = false;
let memoryStore: CooldownMap = {};

function hasSessionStorage(): boolean {
  try {
    return typeof window !== "undefined" && typeof window.sessionStorage !== "undefined";
  } catch {
    return false;
  }
}

function readRawStore(): CooldownMap {
  if (!hasSessionStorage()) return { ...memoryStore };
  try {
    const raw = window.sessionStorage.getItem(COMMAND_COOLDOWN_STORAGE_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw) as unknown;
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return {};
    return { ...(parsed as CooldownMap) };
  } catch {
    return { ...memoryStore };
  }
}

function writeRawStore(next: CooldownMap) {
  memoryStore = { ...next };
  if (hasSessionStorage()) {
    try {
      if (Object.keys(next).length === 0) {
        window.sessionStorage.removeItem(COMMAND_COOLDOWN_STORAGE_KEY);
      } else {
        window.sessionStorage.setItem(COMMAND_COOLDOWN_STORAGE_KEY, JSON.stringify(next));
      }
    } catch {
      // sessionStorage pode falhar em modo privado/quota; mantém memória local.
    }
  }
}

function pruneExpired(now = Date.now()): { store: CooldownMap; changed: boolean } {
  const current = readRawStore();
  let changed = false;
  const next: CooldownMap = {};
  for (const [id, entry] of Object.entries(current)) {
    if (entry && typeof entry.expiresAt === "number" && entry.expiresAt > now) {
      next[id] = entry;
    } else {
      changed = true;
    }
  }
  if (changed) writeRawStore(next);
  return { store: next, changed };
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
  const { store } = pruneExpired(now);
  let earliest = Infinity;
  for (const entry of Object.values(store)) {
    if (entry.expiresAt < earliest) earliest = entry.expiresAt;
  }
  if (!Number.isFinite(earliest)) return;
  const delay = Math.max(0, earliest - now);
  expiryTimer = window.setTimeout(() => {
    expiryTimer = null;
    const { changed } = pruneExpired(Date.now());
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
  const { store } = pruneExpired(now);
  return store[generatorId] ?? null;
}

export function setCommandCooldown(
  generatorId: string,
  input: Omit<CommandCooldownEntry, "expiresAt">,
  durationMs = IN_PROGRESS_COOLDOWN_MS,
  now = Date.now(),
): CommandCooldownEntry {
  ensureUnauthorizedListener();
  const { store } = pruneExpired(now);
  const entry: CommandCooldownEntry = {
    action: input.action,
    expectedRunning: input.expectedRunning,
    message: input.message,
    expiresAt: now + durationMs,
  };
  store[generatorId] = entry;
  writeRawStore(store);
  scheduleNextExpiry();
  notifyAll();
  return entry;
}

export function clearCommandCooldown(generatorId: string) {
  const { store } = pruneExpired(Date.now());
  if (!(generatorId in store)) return;
  delete store[generatorId];
  writeRawStore(store);
  scheduleNextExpiry();
  notifyAll();
}

export function clearAllCommandCooldowns() {
  if (expiryTimer !== null && typeof window !== "undefined") {
    window.clearTimeout(expiryTimer);
    expiryTimer = null;
  }
  writeRawStore({});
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
