// FAB-0123: DSE comunicando com alarme não é offline e o alarme ativo é explicado no card.
// Executa a lógica real (frontend/src/features/generators/dse-alarm-display.ts) transpilada.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import ts from "typescript";

const src = readFileSync("frontend/src/features/generators/dse-alarm-display.ts", "utf8");
const { outputText } = ts.transpileModule(src, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
// R95-01: o módulo usa a regra única de estado (data/generators.ts real, transpilada)
const semantics = { exports: {} };
vm.runInNewContext(
  ts.transpileModule(readFileSync("frontend/src/data/generators.ts", "utf8"), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText,
  { module: semantics, exports: semantics.exports, require: () => ({}) },
);
const mod = { exports: {} };
vm.runInNewContext(outputText, {
  module: mod,
  exports: mod.exports,
  require: (name) => (name === "@/data/generators" ? semantics.exports : {}),
});
const { communicationStatusLabel, dseAlarmSummary, isCommunicatingWithAlarm } = mod.exports;
// arrays do contexto vm têm outro protótipo: normaliza para comparar por valor
const dseAlarmRows = (...args) => JSON.parse(JSON.stringify(mod.exports.dseAlarmRows(...args)));

// G-191 como o backend FAB-0123 devolve (0x1000, page 154 não lida)
const g191 = {
  id: "gen-191",
  status: "alerta",
  telemetryStale: false,
  communicating: true,
  alarmState: {
    active: true,
    source: "dse_status_flags",
    flags: [
      { code: "0x1000", kind: "shutdown", severity: "fault", text: "Parada por alarme (Shutdown)" },
    ],
    named: null,
    text: "Parada por alarme (Shutdown) — alarme específico não disponível (page 154 não lida para este perfil)",
    acknowledgeLocally: true,
  },
};
assert.equal(isCommunicatingWithAlarm(g191), true);
assert.equal(communicationStatusLabel(g191, "ALARME"), "COMUNICANDO COM ALARME");
assert.equal(dseAlarmSummary(g191), "Parada por alarme (Shutdown)");
let rows = dseAlarmRows(g191, 4096, "dse");
assert.equal(rows.length, 1);
assert.equal(rows[0].code, "0x1000");
assert.equal(rows[0].severity, "fault");
assert.match(rows[0].message, /Parada por alarme \(Shutdown\); alarme específico não disponível/);
assert.match(rows[0].message, /reconhecer no display da controladora/);
console.log(
  "1) G-191 (0x1000): 'COMUNICANDO COM ALARME' e linha 'Parada por alarme (Shutdown)' com aviso de que o alarme específico não foi lido: OK",
);

// page 154 lida: alarme exato
const withPage = {
  ...g191,
  alarmState: {
    ...g191.alarmState,
    source: "dse_page154",
    named: [
      {
        name: "Fail to start",
        condition: "shutdown",
        conditionCode: 3,
        severity: "fault",
        text: "Fail to start (parada)",
        registerOffset: 4,
      },
      {
        name: "Battery low voltage",
        condition: "warning",
        conditionCode: 2,
        severity: "warning",
        text: "Battery low voltage (aviso)",
        registerOffset: 3,
      },
    ],
  },
};
rows = dseAlarmRows(withPage, 4096, "dse");
assert.deepEqual(
  rows.map((r) => [r.code, r.severity]),
  [
    ["P154:4", "fault"],
    ["P154:3", "warning"],
  ],
);
assert.match(rows[0].message, /^DSE: Fail to start \(parada\)/);
assert.equal(dseAlarmSummary(withPage), "Fail to start (parada); Battery low voltage (aviso)");
const pageNoNamed = { ...g191, alarmState: { ...g191.alarmState, named: [] } };
assert.match(
  dseAlarmRows(pageNoNamed, 4096, "dse")[0].message,
  /nenhum alarme nomeado ativo na page 154/,
);
console.log("2) page 154 lida: o card mostra o alarme exato (nome + condição), um por linha: OK");

// sem comunicação comprovada: nada de "comunicando", e alarme antigo não é exibido como atual
const stale = { ...g191, telemetryStale: true };
assert.equal(isCommunicatingWithAlarm(stale), false);
assert.equal(communicationStatusLabel(stale, "ALARME"), "ALARME");
assert.deepEqual(dseAlarmRows(stale, null, "dse"), []);
assert.equal(dseAlarmSummary(stale), "");
// FAB-0129: a função isolada protege sozinha. Bitfield 4096 (Shutdown) com leitura antiga,
// sem comunicação, retirado ou não configurado = nenhuma linha de alarme ativo.
for (const [label, gen] of [
  ["telemetryStale", { ...g191, telemetryStale: true }],
  ["stale sem alarmState (backend antigo)", { id: "g", status: "alerta", telemetryStale: true }],
  ["communicating=false", { ...g191, communicating: false }],
  ["status offline", { id: "g", status: "offline", alarmState: undefined }],
  ["communication offline", { id: "g", status: "alerta", communication: "offline" }],
  ["communication degraded", { id: "g", status: "alerta", communication: "degraded" }],
  ["retirado", { ...g191, enabled: false }],
  ["não configurado", { id: "g", status: "nao_configurado" }],
]) {
  assert.deepEqual(
    dseAlarmRows(gen, 4096, "dse"),
    [],
    `${label}: bitfield antigo virou alarme ativo`,
  );
  assert.deepEqual(
    dseAlarmRows(gen, 0x3c00, "dse"),
    [],
    `${label}: bitfield antigo virou alarme ativo`,
  );
  assert.equal(dseAlarmSummary(gen), "", `${label}: resumo de alarme com leitura antiga`);
}
const partial = { ...g191, communicating: false };
assert.equal(communicationStatusLabel(partial, "ALARME"), "ALARME");
const online = {
  id: "g",
  status: "online",
  communicating: true,
  alarmState: { ...g191.alarmState, active: false, flags: [] },
};
assert.equal(communicationStatusLabel(online, "ONLINE"), "ONLINE");
assert.deepEqual(dseAlarmRows(online, 0, "dse"), []);
console.log(
  "3) stale/sem resposta não é 'comunicando'; online sem alarme fica 'ONLINE' sem linhas: OK",
);

// backend antigo (sem alarmState): decodificação local do bitfield, só para DSE
const legacy = { id: "g", status: "alerta", communicating: undefined, alarmState: undefined };
rows = dseAlarmRows(legacy, 0x1c00, "dse");
assert.deepEqual(
  rows.map((r) => r.code),
  ["0x1000", "0x0800", "0x0400"],
);
assert.deepEqual(dseAlarmRows(legacy, 0x1000, "comap"), []);
assert.deepEqual(dseAlarmRows(legacy, 0x0200, "dse"), []);
console.log(
  "4) sem alarmState (backend antigo): bitfield decodificado localmente só para DSE; 0x0200 não é alarme: OK",
);
console.log("FAB-0123 frontend alarme DSE: OK");
