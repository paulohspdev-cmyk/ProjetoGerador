import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const src = readFileSync("frontend/src/features/scada/IndustrialAlarmsScreen.tsx", "utf8");

assert.ok(
  src.includes("const mountedRef = useRef(true);") &&
    src.includes("const inFlightRef = useRef(false);") &&
    src.includes("const requestSeqRef = useRef(0);"),
  "FE-08: IndustrialAlarmsScreen deve controlar mount, inFlight e sequência de requisição",
);
assert.ok(
  src.includes("if (!mountedRef.current || seq !== requestSeqRef.current) return;"),
  "FE-08: respostas obsoletas ou pós-unmount devem ser descartadas",
);
assert.ok(
  src.includes("requestSeqRef.current += 1;") && src.includes("await load(true);"),
  "FE-08: ack() deve invalidar polls em andamento antes de recarregar",
);
assert.ok(
  src.includes("if (document.hidden) return;") &&
    src.includes('document.addEventListener("visibilitychange"'),
  "FE-08: polling deve pausar em aba oculta",
);

console.log("FE-08 alarms screen regression: OK");
