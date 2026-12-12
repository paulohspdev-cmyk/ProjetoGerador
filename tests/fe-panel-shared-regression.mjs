// R94-F2 (Q01 rev 94): pílula e KPIs não propagam desconhecido como alarme nem como retirado.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const pill = readFileSync("frontend/src/features/generators/StatusPill.tsx", "utf8");
assert.match(pill, /nd: "ESTADO N\/D"/);
assert.match(pill, /nao_configurado: "SEM VÍNCULO"/);
// N/D e sem vínculo em estilo neutro (sem cor operacional forte)
for (const key of ["nd", "nao_configurado"]) {
  const style = pill.match(new RegExp(`\\n  ${key}: "([^"]+)"`, "g"))?.at(-1) ?? "";
  assert.ok(/bg-muted text-muted-foreground border-border/.test(style), `${key}: ${style}`);
}
assert.match(pill, /communicating\?: boolean \| null \| undefined/);
console.log("1) pílula: 'ESTADO N/D' e 'SEM VÍNCULO' em estilo neutro: OK");

const kpi = readFileSync("frontend/src/features/generators/KpiStrip.tsx", "utf8");
assert.match(kpi, /value: counts\.retirado \+ counts\.nao_configurado \+ counts\.nd/);
assert.ok(!/modem/i.test(kpi), "KPI sem causa especulativa");
// cada estado aparece exatamente uma vez nos cartões -> a soma dos cartões = total
const used = ["online", "comunicando_alarme", "sem_comunicacao"].map(
  (k) => (kpi.match(new RegExp(`value: counts\\.${k}\\b`, "g")) ?? []).length,
);
assert.deepEqual(used, [1, 1, 1]);
console.log(
  "2) KPIs: desconhecido/sem vínculo num cartão neutro discriminado; soma = total; sem 'modem': OK",
);
console.log("R94-F2 pílula/KPIs: OK");

// R94-F3 (detalhe): canAction/blockReason da tela de detalhe usam a regra única
{
  const screen = readFileSync("frontend/src/features/generators/GeneratorDetailScreen.tsx", "utf8");
  assert.match(screen, /const availability = commandAvailability\(gen\);/);
  assert.match(
    screen,
    /can\("operate"\) && availability\.available && gen\.capabilities\?\.\[action\] === true/,
  );
  assert.match(screen, /if \(!availability\.available\) return `\$\{availability\.reason\}\.`;/);
  assert.ok(!/operationallyReachable/.test(screen), "gate paralelo sem prova de comunicação");
  console.log(
    "3) detalhe: comando e motivo pela regra única (alerta sem comunicação bloqueia, também no handler): OK",
  );
}
