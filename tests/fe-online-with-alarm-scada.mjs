// FAB-0145: nenhuma tela scada conta ou filtra "online" deixando de fora quem comunica com alarme.
import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";

const dir = "frontend/src/features/scada";
const offenders = [];
for (const name of readdirSync(dir)) {
  if (!/\.(ts|tsx)$/.test(name)) continue;
  const text = readFileSync(`${dir}/${name}`, "utf8");
  if (/isGeneratorOnline\b/.test(text)) offenders.push(`${name}: isGeneratorOnline`);
  // estado "online" puro só exclui alarme: use isGeneratorConnected
  for (const hit of text.match(/generatorDisplayStatus\(\w+\) [!=]== "online"/g) ?? [])
    offenders.push(`${name}: ${hit}`);
  for (const hit of text.match(/state === "online"\) current\.online/g) ?? [])
    offenders.push(`${name}: ${hit}`);
}
assert.deepEqual(offenders, [], offenders.join("\n"));
console.log("1) telas scada: online pela regra única isGeneratorConnected: OK");

const model = readFileSync(`${dir}/overview-dashboard-model.ts`, "utf8");
assert.match(model, /online: counts\.online \+ counts\.comunicando_alarme,/);
assert.match(model, /alert: counts\.comunicando_alarme,/);
const summary = readFileSync(`${dir}/overview-dashboard-summary.tsx`, "utf8");
assert.match(summary, /value: generatorStatus\.online - generatorStatus\.alert,/);
assert.ok(!/site\.alert \+ site\.offline/.test(summary), "alarme comunicando não é 'fora'");
console.log("2) visão geral: online inclui alarme, rosca não conta duas vezes: OK");
