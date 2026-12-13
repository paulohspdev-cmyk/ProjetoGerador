// R95-01 (Q01 rev 95 / M01): sinal negativo explícito de comunicação torna a telemetria
// indisponível (nenhuma métrica "fresca" de gerador que não comunica).
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import ts from "typescript";

const { outputText } = ts.transpileModule(
  readFileSync("frontend/src/features/generators/generator-metrics.ts", "utf8"),
  { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 } },
);
const mod = { exports: {} };
vm.runInNewContext(outputText, { module: mod, exports: mod.exports, require: () => ({}) });
const { isTelemetryUnavailable } = mod.exports;

assert.equal(isTelemetryUnavailable({ status: "online", communicating: false }), true);
assert.equal(isTelemetryUnavailable({ status: "online", communication: "offline" }), true);
assert.equal(
  isTelemetryUnavailable({ status: "online", communicating: true, communication: "degraded" }),
  true,
);
// Q01 rev 96 (ressalva): sem vínculo de telemetria, pelos dois campos
assert.equal(
  isTelemetryUnavailable({
    status: "online",
    communicating: true,
    communication: "nao_configurado",
  }),
  true,
);
assert.equal(isTelemetryUnavailable({ status: "nao_configurado" }), true);
assert.equal(isTelemetryUnavailable({ status: "online", telemetryStale: true }), true);
assert.equal(isTelemetryUnavailable({ status: "offline" }), true);
assert.equal(isTelemetryUnavailable({ status: "online", communicating: true }), false);
// campo ausente não esconde medições (cada métrica tem frescor próprio)
assert.equal(isTelemetryUnavailable({ status: "online" }), false);
console.log(
  "1) online com communicating=false / communication offline|degraded|nao_configurado = telemetria indisponível: OK",
);
console.log("R95 métricas: OK");
