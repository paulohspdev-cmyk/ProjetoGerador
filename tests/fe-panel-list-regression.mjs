// R95-01 (Q01 rev 95): a lista de geradores repassa os sinais de comunicação à pílula.
// Sem isso, online com comunicação negada aparecia como Online (ou todo online virava N/D).
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const table = readFileSync("frontend/src/features/generators/GeneratorTable.tsx", "utf8");
const pills = table.match(/<StatusPill[\s\S]*?\/>/g) ?? [];
assert.equal(pills.length, 2, "cards e tabela");
for (const pillUse of pills) {
  assert.match(pillUse, /communicating=\{gen\.communicating\}/);
  assert.match(pillUse, /communication=\{gen\.communication\}/);
  assert.match(pillUse, /enabled=\{gen\.enabled\}/);
}
console.log("1) lista (cards e tabela): pílula recebe communicating, communication e enabled: OK");
console.log("R95 lista: OK");
