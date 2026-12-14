// FAB-0145 (caso G-237, DSE6120): quem comunica com alarme aparece no filtro "Online" do painel,
// e continua no filtro "Alerta". Sem comunicação comprovada, segue fora.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import ts from "typescript";

const compile = (source) =>
  ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText;
const semantics = { exports: {} };
vm.runInNewContext(compile(readFileSync("frontend/src/data/generators.ts", "utf8")), {
  module: semantics,
  exports: semantics.exports,
  require: () => ({}),
});
const { commandAvailability } = semantics.exports;

const live = { communicating: true, communication: "online", telemetryStale: false, enabled: true };
const g237 = { tag: "G-237", controller: "DSE6120", status: "alerta", ...live };
const healthy = { tag: "G-204", status: "online", ...live };
const outside = [
  { ...g237, tag: "sem comunicação", communicating: false, communication: "offline" },
  { ...g237, tag: "stale", telemetryStale: true },
  { ...g237, tag: "degradado", communication: "degraded" },
  { ...g237, tag: "desconhecido", communicating: undefined, communication: undefined },
  { ...healthy, tag: "online negado", communicating: false },
  { ...g237, tag: "offline", status: "offline", communicating: false, communication: "offline" },
  { ...g237, tag: "sem vínculo", status: "nao_configurado", communicating: false },
];

// Permissão de comando não muda com o agrupamento: mesma resposta de antes em cada caso.
assert.equal(commandAvailability(g237).available, true);
assert.equal(commandAvailability(healthy).available, true);
for (const gen of outside) assert.equal(commandAvailability(gen).available, false, gen.tag);
console.log("1) commandAvailability inalterado (2 casos liberados, 7 bloqueados): OK");

const board = readFileSync("frontend/src/features/generators/GeneratorsBoard.tsx", "utf8");
const source = board.match(/function matchesStatusFilter\([\s\S]*?\n\}/);
assert.ok(source, "filtro do painel sem regra própria testável (matchesStatusFilter)");
assert.match(board, /matchesStatusFilter\(generator, status\) &&/, "o painel usa a regra testada");
const filter = { exports: {} };
vm.runInNewContext(compile(`${source[0]}\nexports.matches = matchesStatusFilter;`), {
  exports: filter.exports,
  ...semantics.exports,
});
const { matches } = filter.exports;
assert.equal(matches(g237, "online"), true, "G-237 comunicando com alarme fica junto dos online");
assert.equal(matches(g237, "alerta"), true, "e continua no filtro Alerta");
assert.equal(matches(g237, "offline"), false);
assert.equal(matches(healthy, "online"), true);
assert.equal(matches(healthy, "alerta"), false);
for (const gen of outside) {
  assert.equal(matches(gen, "online"), false, `${gen.tag} não pode aparecer como online`);
  assert.equal(matches(gen, "alerta"), false, `${gen.tag} não pode aparecer em Alerta`);
  assert.equal(matches(gen, "todos"), true);
}
assert.equal(matches(outside[1], "offline"), true, "stale continua em Offline");
console.log("2) filtro Online inclui alarme comunicando e exclui os 7 casos negativos: OK");
