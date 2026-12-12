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
assert.match(top, /commandAvailability\(gen\)\.reason/); // R94-F3: texto vem da regra única
assert.match(top, /generatorStateLabel\[state\]/);
assert.match(top, /generatorStateReason\(gen\)/);
assert.ok(!top.includes('"Em alerta"') && !top.includes('"Offline"'));
console.log("4) cabeçalho com estado único + motivo; comandos indisponíveis dizem o motivo: OK");
console.log("FAB-0126 detalhe: OK");

// FAB-0126 (9): IB-COM web sem série histórica -> motivo explícito, não "Sem pontos".
{
  const start = modelSrc.indexOf("export function historyUnavailableReason");
  const end = modelSrc.indexOf("export function buildGeneratorDetailModel");
  const out = ts.transpileModule(modelSrc.slice(start, end), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText;
  const m = { exports: {} };
  vm.runInNewContext(out, { module: m, exports: m.exports });
  assert.equal(
    m.exports.historyUnavailableReason({ telemetrySource: "ibcom_web" }),
    "Histórico não disponível para este gerador (coleta via IB-COM web)",
  );
  assert.equal(m.exports.historyUnavailableReason({ telemetrySource: "rapid_scada" }), undefined);
  const panels = readFileSync(
    "frontend/src/features/generators/detail/GeneratorDetailTrendPanels.tsx",
    "utf8",
  );
  assert.match(panels, /\{unavailableReason\s*\?\s*unavailableReason/);
  const lowerSrc = readFileSync(
    "frontend/src/features/generators/detail/GeneratorDetailProfessionalLower.tsx",
    "utf8",
  );
  assert.match(lowerSrc, /unavailableReason=\{model\.historyUnavailable\}/);
  console.log(
    "5) G-127/G-204 (IB-COM web): gráficos dizem 'Histórico não disponível ... (coleta via IB-COM web)': OK",
  );
}

// R94-F3 (Q01 rev 94): cabeçalho do detalhe usa a regra única e não pinta desconhecido de vermelho
{
  const { readFileSync: rf } = await import("node:fs");
  const top = rf(
    "frontend/src/features/generators/detail/GeneratorDetailProfessionalTop.tsx",
    "utf8",
  );
  if (!/const commandBlockReason = commandAvailability\(gen\)\.reason;/.test(top))
    throw new Error("detalhe: motivo de bloqueio fora da regra única");
  if (!/state === "sem_comunicacao"\s*\?\s*"offline"\s*:\s*"neutro"/.test(top))
    throw new Error("detalhe: N/D/sem vínculo/retirado devem ser neutros");
  if (!/"border-border bg-muted text-muted-foreground"/.test(top))
    throw new Error("detalhe: falta estilo neutro");
  console.log("R94-F3) detalhe: motivo pela regra única; N/D/sem vínculo/retirado neutros: OK");
}

// R95-01 (Q01 rev 95): os 2 casos de conflito, pela regra real usada por esta tela
{
  const { default: ts } = await import("typescript");
  const { default: vm } = await import("node:vm");
  const helperSrc = readFileSync("frontend/src/data/generators.ts", "utf8");
  const { outputText } = ts.transpileModule(helperSrc, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  });
  const helper = { exports: {} };
  vm.runInNewContext(outputText, { module: helper, exports: helper.exports, require: () => ({}) });
  for (const conflict of [
    { status: "online", communicating: false, telemetryStale: false },
    { status: "online", communication: "offline", telemetryStale: false },
  ]) {
    const got = helper.exports.commandAvailability(conflict);
    assert.equal(got.available, false, JSON.stringify(conflict));
    assert.equal(got.reason, "Indisponível: gerador sem comunicação");
    assert.equal(helper.exports.generatorState(conflict), "sem_comunicacao");
  }
  const screenSrc = readFileSync(
    "frontend/src/features/generators/detail/GeneratorDetailProfessionalTop.tsx",
    "utf8",
  );
  // a tela entrega o objeto completo do gerador (com communicating/communication) à regra
  assert.match(
    screenSrc,
    /const state = generatorState\(gen\);[\s\S]*const commandBlockReason = commandAvailability\(gen\)\.reason;/,
  );
  console.log(
    "R95) cabeçalho do detalhe: online+communicating=false e online+communication=offline = sem comunicação, comando bloqueado: OK",
  );
}

// R95-01 (M01, varredura): model.comm do detalhe usa a regra única (sem status === "online" cru)
{
  const model = readFileSync(
    "frontend/src/features/generators/detail/generator-detail-model.ts",
    "utf8",
  );
  assert.ok(
    !/status === "online" \|\| gen\.status === "alerta"/.test(model),
    "leitura direta de status online/alerta no modelo do detalhe",
  );
  assert.match(
    model,
    /comm:\s*gen\.telemetrySource === "rapid_scada" && isGeneratorConnected\(gen\)/,
  );
  console.log("R95b) modelo do detalhe: comunicação pela regra única (isGeneratorConnected): OK");
}
