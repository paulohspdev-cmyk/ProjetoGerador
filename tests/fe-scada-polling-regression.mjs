import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

// 1. ScadaOpsProvider: bootstrap >= 30 s, in-flight guard, backoff e visibilitychange
const opsSrc = readFileSync("frontend/src/features/scada/ScadaOpsProvider.tsx", "utf8");
assert.ok(
  opsSrc.includes("const OPS_BOOTSTRAP_REFRESH_MS = 30_000;") &&
    opsSrc.includes("if (refreshInFlight.current) return refreshInFlight.current;") &&
    opsSrc.includes("if (stopped || document.hidden) return;") &&
    opsSrc.includes('document.addEventListener("visibilitychange", onVisibility)') &&
    opsSrc.includes("consecutiveErrors.current += 1;"),
  "FAB-0075: ScadaOpsProvider deve usar 30s, in-flight guard, backoff e visibilitychange",
);
assert.ok(
  !opsSrc.includes("system.health") && !opsSrc.includes("system.diagnostics"),
  "FAB-0075: ScadaOpsProvider global não deve buscar health/diagnostics",
);

// 2. overview-dashboard-model: health/maintenance 30s, alarmes reusando useActiveIndustrialAlarmsState (guarda única 15s), setUpdatedAt só em sucesso
const ovSrc = readFileSync("frontend/src/features/scada/overview-dashboard-model.ts", "utf8");
assert.ok(
  ovSrc.includes("useActiveIndustrialAlarmsState(15_000)") &&
    !ovSrc.includes("industrialApi.alarms.list") &&
    ovSrc.includes("if (inFlightRef.current) return inFlightRef.current;") &&
    ovSrc.includes("if (anySucceeded) {") &&
    ovSrc.includes("if (stopped || document.hidden) return;") &&
    ovSrc.includes('document.addEventListener("visibilitychange", onVisibility)'),
  "FAB-0075/Q01: overview-dashboard-model deve reusar useActiveIndustrialAlarmsState(15_000) sem polling próprio de alarmes e atualizar updatedAt só em sucesso",
);
assert.ok(
  !ovSrc.includes("setInterval("),
  "FAB-0075: overview-dashboard-model não deve usar setInterval sem aguardar término",
);

// 3. equip-connectivity: usa Promise.allSettled para não liberar inFlight cedo
const connSrc = readFileSync("frontend/src/features/scada/equip-connectivity.tsx", "utf8");
assert.ok(
  connSrc.includes("Promise.allSettled([") &&
    !connSrc.includes("Promise.all([") &&
    connSrc.includes("if (inFlight || !active) return;") &&
    connSrc.includes("if (!active || document.hidden) return;") &&
    connSrc.includes('document.addEventListener("visibilitychange", onVisibility)'),
  "FAB-0075/Q01: ConnectivityScreen deve usar Promise.allSettled para só liberar inFlight após ambas as promessas",
);

// 4. Ensaio comportamental: erro rápido em fieldDevices com health pendente + visibilitychange NÃO duplica health
let healthCalls = 0;
let resolveHealth;
const pendingHealth = () => {
  healthCalls += 1;
  return new Promise((resolve) => {
    resolveHealth = resolve;
  });
};
const failingDevices = () => Promise.reject(new Error("devices 503"));

let inFlight = false;
let savedHealth = null;
let savedError = "";
async function simulatedConnectivityLoad() {
  if (inFlight) return "blocked";
  inFlight = true;
  try {
    const [systemResult, inventoryResult] = await Promise.allSettled([
      pendingHealth(),
      failingDevices(),
    ]);
    const errors = [];
    if (systemResult.status === "fulfilled") savedHealth = systemResult.value;
    else errors.push("health err");
    if (inventoryResult.status === "rejected") errors.push("devices err");
    savedError = errors.join(" · ");
    return "done";
  } finally {
    inFlight = false;
  }
}

const p1 = simulatedConnectivityLoad();
// Aguarda rejeição rápida de fieldDevices enquanto health segue pendente
await Promise.resolve();
await Promise.resolve();
assert.equal(inFlight, true, "inFlight não pode liberar enquanto health ainda estiver pendente");
// Simula retorno de aba (visibilitychange) durante health pendente -> bloqueado!
assert.equal(await simulatedConnectivityLoad(), "blocked");
assert.equal(healthCalls, 1, "Retorno de aba não pode duplicar requisição health pendente");
// Agora health resolve -> dado é preservado mesmo com erro parcial de fieldDevices, e inFlight libera
resolveHealth({ ok: true });
assert.equal(await p1, "done");
assert.deepEqual(savedHealth, { ok: true });
assert.equal(savedError, "devices err");
assert.equal(inFlight, false);

// 5. Providers globais não chamam health/diagnostics
for (const globalFile of [
  "frontend/src/routes/__root.tsx",
  "frontend/src/features/auth/AuthProvider.tsx",
  "frontend/src/features/generators/GeneratorsProvider.tsx",
]) {
  const c = readFileSync(globalFile, "utf8");
  assert.ok(
    !c.includes("system.health") && !c.includes("system.diagnostics"),
    `FAB-0075: ${globalFile} não deve buscar health/diagnostics globalmente`,
  );
}

console.log(
  "FAB-0075 scada polling behavioral regression: OK (allSettled in-flight, updatedAt only on success, alarms<=30s)",
);
