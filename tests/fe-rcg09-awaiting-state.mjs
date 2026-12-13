// RCG-09 CR-05: "aguardando" (vínculo sem 1ª amostra) é "Aguardando comunicação", nunca
// "Sem comunicação", e não oferece comando. Executa data/generators.ts real, transpilado.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import ts from "typescript";

const mod = { exports: {} };
vm.runInNewContext(
  ts.transpileModule(readFileSync("frontend/src/data/generators.ts", "utf8"), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText,
  { module: mod, exports: mod.exports, require: () => ({}) },
);
const g = mod.exports;
const awaiting = {
  status: "aguardando",
  communication: "aguardando",
  communicating: false,
  enabled: true,
};

assert.equal(g.generatorState(awaiting), "aguardando_comunicacao");
assert.equal(g.generatorStateLabel.aguardando_comunicacao, "Aguardando comunicação");
assert.equal(g.generatorDisplayStatus(awaiting), "aguardando");
assert.equal(g.isGeneratorOnline(awaiting), false);
console.log("1) aguardando = Aguardando comunicação (nem offline, nem online): OK");

const cmd = g.commandAvailability(awaiting);
assert.equal(cmd.available, false);
assert.match(cmd.reason, /aguardando/i);
console.log("2) sem comando enquanto aguarda a 1ª comunicação: OK");

const counts = g.generatorStateCounts([
  awaiting,
  { ...awaiting, communication: "offline", status: "offline" },
]);
assert.equal(counts.aguardando_comunicacao, 1);
assert.equal(counts.sem_comunicacao, 1);
console.log("3) contagem separa aguardando de sem comunicação: OK");

// sinal negativo prevalece: stale ou offline nunca viram "aguardando"
assert.equal(g.generatorState({ ...awaiting, telemetryStale: true }), "sem_comunicacao");
assert.equal(g.generatorState({ ...awaiting, status: "offline" }), "sem_comunicacao");
assert.equal(g.generatorState({ ...awaiting, enabled: false }), "retirado");
assert.match(g.generatorStateReason(awaiting), /primeira/i);
console.log("4) stale/offline prevalecem; retirado prevalece; motivo explica: OK");
// 5) integrado com o alarme DSE (dse-alarm-display.ts real): aguardando não tem leitura atual
const dseMod = { exports: {} };
vm.runInNewContext(
  ts.transpileModule(
    readFileSync("frontend/src/features/generators/dse-alarm-display.ts", "utf8"),
    {
      compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
    },
  ).outputText,
  {
    module: dseMod,
    exports: dseMod.exports,
    require: (name) => (name === "@/data/generators" ? g : {}),
  },
);
const oldAlarm = {
  active: true,
  named: [{ text: "Parada de emergência" }],
  flags: [],
};
const rows = dseMod.exports.dseAlarmRows({
  ...awaiting,
  controllerType: "DSE",
  alarmState: oldAlarm,
  metrics: {},
});
assert.equal(rows.length, 0, JSON.stringify(rows));
console.log("5) alarme DSE antigo não vira ativo enquanto aguarda a 1ª amostra: OK");
console.log("RCG-09 CR-05 Aguardando comunicação: OK");
