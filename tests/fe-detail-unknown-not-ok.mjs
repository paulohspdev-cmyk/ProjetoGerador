// RCG-08 F06-01: no detalhe, desconhecido nunca vira "OK".
// Painel de alarmes: "OK / Sem alarmes ativos" só com contagem lida = 0. Plano: "OK" só com state "ok".
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import ts from "typescript";

const modelSrc = readFileSync(
  "frontend/src/features/generators/detail/detail-status-badges.ts",
  "utf8",
);
const pick = (name) => {
  const m = modelSrc.match(new RegExp(`export function ${name}\\([\\s\\S]*?\\n\\}\\n`));
  assert.ok(m, `${name} deve estar exportada em detail-status-badges.ts`);
  return m[0];
};
const compiled = ts.transpileModule(
  pick("detailAlarmPanel") + "\n" + pick("maintenancePlanBadge"),
  {
    compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
  },
).outputText;
const mod = new vm.SourceTextModule(compiled, { context: vm.createContext({}) });
await mod.link(() => {
  throw new Error("unexpected import");
});
await mod.evaluate();
const { detailAlarmPanel, maintenancePlanBadge } = mod.namespace;

// 1. Alarmes
assert.equal(
  detailAlarmPanel(0, null),
  "nd",
  "contagem ausente (offline/stale/sem canal) = N/D, nunca OK",
);
assert.equal(detailAlarmPanel(0, undefined), "nd");
assert.equal(detailAlarmPanel(0, Number.NaN), "nd");
assert.equal(detailAlarmPanel(0, 0), "ok", "contagem lida = 0 prova ausência de alarme");
assert.equal(detailAlarmPanel(0, 2), "count", "contagem > 0 sem linhas não pode ficar vazia");
assert.equal(detailAlarmPanel(1, null), "rows");
console.log("1) painel de alarmes: N/D sem prova; OK só com contagem 0: OK");

// 2. Plano de manutenção
assert.equal(maintenancePlanBadge("ok").label, "OK");
assert.equal(maintenancePlanBadge("ok").tone, "ok");
for (const s of [null, undefined, "unknown", "", "x"]) {
  assert.equal(maintenancePlanBadge(s).label, "N/D", `state ${s} deve ser N/D`);
}
assert.equal(maintenancePlanBadge("due").tone, "warn");
assert.equal(maintenancePlanBadge("warning").tone, "warn");
console.log("2) plano: OK só com state 'ok'; ausente/unknown = N/D: OK");

// 3. A tela usa as funções (sem regra paralela)
const lower = readFileSync(
  "frontend/src/features/generators/detail/GeneratorDetailProfessionalLower.tsx",
  "utf8",
);
assert.match(lower, /detailAlarmPanel\(alarmRows\.length, model\.alarms\)/);
assert.match(lower, /maintenancePlanBadge\(plan\.state\)/);
assert.doesNotMatch(lower, /model\.alarms == null \|\|/, "regra antiga: null contava como OK");
assert.doesNotMatch(lower, /plan\.state == null/, "regra antiga: state ausente contava como OK");
console.log("3) tela delega às funções do modelo: OK");
console.log("RCG-08 F06-01 detalhe: desconhecido ≠ OK: OK");
