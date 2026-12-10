import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const src = readFileSync("frontend/src/features/generators/use-active-alarms.ts", "utf8");

assert.ok(
  src.includes("let sharedTimer: number | null = null;") &&
    src.includes("function startSharedPolling") &&
    src.includes("function stopSharedPollingIfIdle"),
  "FE-03: polling deve usar um único timer compartilhado",
);
assert.ok(
  src.includes('window.addEventListener("rc:unauthorized", onUnauthorized)') &&
    src.includes("resetActiveAlarmsCache"),
  "FE-03: cache singleton deve ser limpo ao receber rc:unauthorized",
);
assert.ok(
  src.includes("document.hidden") && src.includes('document.addEventListener("visibilitychange"'),
  "FE-03: polling deve pausar em aba oculta e atualizar ao voltar",
);
assert.ok(
  src.includes("cachedError =") && src.includes("export function useActiveIndustrialAlarmsState"),
  "FE-03: erros de API não devem ser silenciados",
);

console.log("FE-03 active alarms regression: OK");
