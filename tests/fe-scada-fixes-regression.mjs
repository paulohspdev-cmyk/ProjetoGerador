import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

for (const file of [
  "frontend/src/features/scada/IntegrationsV3Screens.tsx",
  "frontend/src/features/scada/ErpBmsLifecycleScreen.tsx",
]) {
  const src = readFileSync(file, "utf8");
  assert.ok(
    !src.includes('fetch("/api/integrations/status"'),
    `FE-07: ${file} não deve chamar fetch direto para /api/integrations/status`,
  );
  assert.ok(
    src.includes('httpRequest<IntegrationStatus>("/api/integrations/status")'),
    `FE-07: ${file} deve usar httpRequest`,
  );
}

const mapSrc = readFileSync("frontend/src/features/scada/OperationalMap.tsx", "utf8");
assert.ok(
  mapSrc.includes(".catch((err) =>") && mapSrc.includes("setError("),
  "FE-09: OperationalMap deve tratar erro em import('leaflet')",
);
assert.ok(
  mapSrc.includes("let resizeTimer: number | null = null;") &&
    mapSrc.includes("window.clearTimeout(resizeTimer)"),
  "FE-09: OperationalMap deve limpar o setTimeout de invalidateSize no unmount",
);

console.log("FE-07 & FE-09 scada fixes regression: OK");
