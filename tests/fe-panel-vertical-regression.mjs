// FAB-0126 card vertical: comandos indisponíveis com motivo, rótulos em português,
// título = TAG, manutenção vencida nunca "-0 h", alternador de carga identificado.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import ts from "typescript";

const sectionsSrc = readFileSync(
  "frontend/src/features/generators/vertical-card/VerticalTelemetrySections.tsx",
  "utf8",
);
const { outputText } = ts.transpileModule(sectionsSrc, {
  compilerOptions: {
    module: ts.ModuleKind.CommonJS,
    target: ts.ScriptTarget.ES2022,
    jsx: ts.JsxEmit.ReactJSX,
  },
});
const stub = new Proxy({}, { get: () => () => null });
const mod = { exports: {} };
vm.runInNewContext(outputText, { module: mod, exports: mod.exports, require: () => stub });
const { maintenanceText } = mod.exports;
assert.equal(maintenanceText(-0.4), "Vencida");
assert.equal(maintenanceText(-120), "Vencida");
assert.equal(maintenanceText(0), "0 h");
assert.equal(maintenanceText(173.4), "173 h");
assert.equal(maintenanceText(null), "—");
console.log("1) manutenção: negativo = 'Vencida', nunca '-0 h'; sem leitura = '—': OK");

for (const english of [
  "ENGINE STATUS",
  "RUNNING",
  "STOPPED",
  "Oil Pressure",
  "Coolant Temp.",
  "Fuel Level",
  "Battery Voltage",
  ">Alternator<",
  "Run Hours",
  "<span>Maintenance",
  "Autonomy",
  "ELECTRICAL",
  "<h4>ALARMS",
]) {
  assert.ok(!sectionsSrc.includes(english), `texto em inglês no card: ${english}`);
}
for (const pt of [
  "ESTADO DO MOTOR",
  "Pressão do óleo",
  "Temperatura da água",
  "Nível de combustível",
  "Bateria",
  "Alternador de carga (D+)",
  "Horímetro",
  "Manutenção",
  "Autonomia",
  "ELÉTRICA",
  "ALARMES",
]) {
  assert.ok(sectionsSrc.includes(pt), `faltou: ${pt}`);
}
const card = readFileSync("frontend/src/features/generators/PowerFlowCard.tsx", "utf8");
for (const english of [
  '"MAINS"',
  '"GEN"',
  '"Frequency"',
  '"Power Factor"',
  '"Current (A)"',
  "COMUNICAÇÃO OK",
  "FORA DE LINHA",
]) {
  assert.ok(!card.includes(english), `texto antigo no card: ${english}`);
}
assert.ok(
  readFileSync(
    "frontend/src/features/generators/vertical-card/VerticalPowerFlow.tsx",
    "utf8",
  ).includes("FLUXO DE ENERGIA"),
);
console.log(
  "2) rótulos do card em português (motor, elétrica, alarmes, fluxo de energia; alternador = D+): OK",
);

assert.match(card, /\{gen\.tag\}\s*<\/Link>/, "título do card deve ser a TAG do cadastro");
assert.match(card, /vref-header-name/, "nome do cadastro como subtítulo");
assert.match(card, /generatorStateReason\(gen\)/, "motivo do estado no cabeçalho");
console.log("3) título = TAG do cadastro, nome como subtítulo e motivo do estado abaixo: OK");

const controls = readFileSync(
  "frontend/src/features/generators/vertical-card/VerticalControls.tsx",
  "utf8",
);
// motivo vem da regra única commandAvailability (textos testados em fe-panel-state-regression)
assert.match(card, /!availability\.available\s*\?\s*availability\.reason/);
assert.match(card, /blockReason=\{commandBlockReason\}/);
assert.match(controls, /disabled=\{!canStart \|\| busy !== null\}/);
assert.match(controls, /vref-command-blocked/);
const css = readFileSync(
  "frontend/src/features/generators/vertical-card/vertical-reference-card.css",
  "utf8",
);
assert.match(css, /\.vref-flow-html-btn:disabled \{[^}]*grayscale\(1\)/);
console.log(
  "4) START/STOP/modos desabilitados sem comunicação, esmaecidos e com o motivo escrito: OK",
);
console.log("FAB-0126 card vertical: OK");

// R94-F3 (Q01 rev 94, P0): o card usa a regra única de disponibilidade de comando
{
  const card = readFileSync("frontend/src/features/generators/PowerFlowCard.tsx", "utf8");
  assert.match(card, /const availability = commandAvailability\(gen\);/);
  assert.match(
    card,
    /const canOperate = can\("operate"\) && inProgressCooldown === null && availability\.available;/,
  );
  // nenhum gate paralelo baseado só em status "online"/"alerta"
  assert.ok(!/gen\.status === "online" \|\| gen\.status === "alerta"/.test(card), "gate paralelo");
  // o handler confere o mesmo gate (canAction usa canOperate)
  assert.match(card, /const canAction = \(action: IndustrialCommandAction\) =>\s*canOperate &&/);
  assert.match(card, /if \(!canAction\(action\) \|\|/);
  // desconhecido no cabeçalho: neutro, nunca vermelho
  assert.match(card, /state === "nd"\s*\?\s*"ESTADO N\/D"/);
  assert.match(
    card,
    // RCG-09 CR-05: "aguardando comunicação" também é neutro
    /state === "retirado" \|\| state === "nao_configurado" \|\| state === "nd"(?: \|\| awaiting)?\s*\?\s*"is-unconfigured"/,
  );
  console.log(
    "5) card Vertical: START/STOP/modos só com comunicação comprovada (alerta+sem comunicação bloqueia, inclusive no handler); N/D neutro no cabeçalho: OK",
  );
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
  const screenSrc = readFileSync("frontend/src/features/generators/PowerFlowCard.tsx", "utf8");
  // a tela entrega o objeto completo do gerador (com communicating/communication) à regra
  assert.match(screenSrc, /const availability = commandAvailability\(gen\);/);
  console.log(
    "R95) card Vertical: online+communicating=false e online+communication=offline = sem comunicação, comando bloqueado: OK",
  );
}
