// FAB-0126 detalhe do gerador: G-113 nunca mostra evento/alarme de outro gerador (G-213),
// evento informativo não é alarme, comandos dizem o motivo, PT-BR e estado único.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import ts from "typescript";

const modelSrc = readFileSync(
  "frontend/src/features/generators/detail/generator-detail-model.ts",
  "utf8",
);
const fnSrc = modelSrc.slice(
  modelSrc.indexOf("const ALARM_LEVELS"),
  modelSrc.indexOf("function statusText"),
);
const { outputText } = ts.transpileModule(fnSrc, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const mod = { exports: {} };
vm.runInNewContext(outputText, { module: mod, exports: mod.exports });
const pick = (rows, id) =>
  JSON.parse(JSON.stringify(mod.exports.detailAlarmEvents(rows, id))).map((r) => r.message);

const G113 = "gen-6c6e8f9ca5f8";
const events = [
  { generator_id: G113, level: "INFO", message: "Gerador G-213 cadastrado" },
  { generator_id: "gen-213", level: "FAULT", message: "G-213 falha" },
  { generator_id: G113, level: "WARN", message: "COMM_LOSS" },
  { generator_id: null, level: "ERROR", message: "evento global" },
  { generator_id: G113, level: "FAULT", message: "Parada por alarme" },
];
assert.deepEqual(pick(events, G113), ["COMM_LOSS", "Parada por alarme"]);
assert.deepEqual(pick([events[0]], G113), []);
console.log(
  "1) G-113: só eventos do próprio gerador e de nível de alarme; 'Gerador G-213 cadastrado' (INFO) e eventos de outro gerador/globais ficam fora: OK",
);

const hook = readFileSync(
  "frontend/src/features/generators/detail/useGeneratorDetailData.ts",
  "utf8",
);
assert.match(
  hook,
  /setEvents\(\[\]\);[\s\S]*rcApi\.events\.list\(300, gen\.id\)[\s\S]*row\.generator_id === gen\.id/,
);
console.log(
  "2) troca de gerador limpa os eventos antes de carregar e descarta linha de outro gerador: OK",
);

const lower = readFileSync(
  "frontend/src/features/generators/detail/GeneratorDetailProfessionalLower.tsx",
  "utf8",
);
assert.match(lower, /userMessage\(event\.message\)/);
assert.match(lower, /day: "2-digit"/);
for (const english of [
  "ENGINE STATUS",
  '"RUNNING"',
  'label="Oil Pressure"',
  'label="Maintenance"',
  'label="Alternator"',
])
  assert.ok(!lower.includes(english), english);
assert.ok(lower.includes("Alternador de carga (D+)") && lower.includes('"Vencida"'));
console.log(
  "3) alarmes com texto do operador e data+hora; rótulos em português; manutenção negativa = Vencida: OK",
);

const top = readFileSync(
  "frontend/src/features/generators/detail/GeneratorDetailProfessionalTop.tsx",
  "utf8",
);
assert.match(top, /"Indisponível: gerador sem comunicação"/);
assert.match(top, /generatorStateLabel\[state\]/);
assert.match(top, /generatorStateReason\(gen\)/);
assert.ok(!top.includes('"Em alerta"') && !top.includes('"Offline"'));
console.log("4) cabeçalho com estado único + motivo; comandos indisponíveis dizem o motivo: OK");
console.log("FAB-0126 detalhe: OK");
