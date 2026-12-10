import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import ts from "typescript";

const src = readFileSync("frontend/src/features/generators/generator-metrics.ts", "utf8");
const compiled = ts.transpileModule(src, {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
}).outputText;

const mod = new vm.SourceTextModule(compiled, {
  context: vm.createContext({ Number, Object, Boolean, String }),
});
await mod.link(() => {
  throw new Error("unexpected import");
});
await mod.evaluate();

const { isTelemetryUnavailable, hasMetric, hasFreshMetric, metricNumber, formatGeneratorMetric } =
  mod.namespace;

const offlineGen = {
  id: "g1",
  tag: "G-1000KVA",
  status: "offline",
  telemetryStale: false,
  mode: "OFF",
  load: 0,
  mcb: false,
  gcb: false,
  definedMetrics: ["power_kw", "mode", "mcb", "gcb", "rpm"],
  metrics: { power_kw: 0, mode: 0, mcb: 0, gcb: 0, rpm: 0 },
};

assert.equal(isTelemetryUnavailable(offlineGen), true);
assert.equal(hasMetric(offlineGen, "power_kw"), false, "Offline não pode expor power_kw como 0");
assert.equal(hasFreshMetric(offlineGen, "mode"), false, "Offline não pode expor mode como OFF");
assert.equal(hasFreshMetric(offlineGen, "mcb"), false, "Offline não pode expor mcb como aberto");
assert.equal(hasFreshMetric(offlineGen, "gcb"), false, "Offline não pode expor gcb como aberto");
assert.equal(metricNumber(offlineGen, "power_kw", 0), null);
assert.equal(formatGeneratorMetric(offlineGen, "power_kw", 0, "kW"), "N/D");

const unconfiguredGen = { ...offlineGen, status: "nao_configurado" };
assert.equal(isTelemetryUnavailable(unconfiguredGen), true);
assert.equal(metricNumber(unconfiguredGen, "power_kw", 0), null);

const staleGen = { ...offlineGen, status: "alerta", telemetryStale: true };
assert.equal(isTelemetryUnavailable(staleGen), true);
assert.equal(metricNumber(staleGen, "power_kw", 0), null);

const onlineGen = { ...offlineGen, status: "online", telemetryStale: false };
assert.equal(isTelemetryUnavailable(onlineGen), false);
assert.equal(hasFreshMetric(onlineGen, "mode"), true);
assert.equal(metricNumber(onlineGen, "power_kw", 0), 0);
assert.equal(formatGeneratorMetric(onlineGen, "power_kw", 0, "kW"), "0,0 kW");

console.log("FAB-0071 offline N/D semantics behavioral regression: OK");
