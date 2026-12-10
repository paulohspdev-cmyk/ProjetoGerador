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

// 2. overview-dashboard-model: health/alarms/maintenance >= 30 s, in-flight guard, backoff e document.hidden
const ovSrc = readFileSync("frontend/src/features/scada/overview-dashboard-model.ts", "utf8");
assert.ok(
  ovSrc.includes("if (inFlightRef.current) return inFlightRef.current;") &&
    ovSrc.includes("30_000 * 2 **") &&
    ovSrc.includes("if (stopped || document.hidden) return;") &&
    ovSrc.includes('document.addEventListener("visibilitychange", onVisibility)'),
  "FAB-0075: overview-dashboard-model deve usar 30s, in-flight guard, backoff e visibilitychange",
);
assert.ok(
  !ovSrc.includes("setInterval("),
  "FAB-0075: overview-dashboard-model não deve usar setInterval sem aguardar término",
);

// 3. equip-connectivity: health/fieldDevices >= 15 s, in-flight guard, backoff e document.hidden
const connSrc = readFileSync("frontend/src/features/scada/equip-connectivity.tsx", "utf8");
assert.ok(
  connSrc.includes("if (inFlight || !active) return;") &&
    connSrc.includes("15_000 * 2 **") &&
    connSrc.includes("if (!active || document.hidden) return;") &&
    connSrc.includes('document.addEventListener("visibilitychange", onVisibility)'),
  "FAB-0075: ConnectivityScreen deve usar >= 15s, in-flight guard, backoff e visibilitychange",
);
assert.ok(
  !connSrc.includes("setInterval("),
  "FAB-0075: ConnectivityScreen não deve usar setInterval sem aguardar término",
);

// 4. Providers globais não chamam health/diagnostics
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
  "FAB-0075 scada polling regression: OK (bootstrap=2/min, overview=2/min, connectivity<=4/min, hidden=0/min)",
);
