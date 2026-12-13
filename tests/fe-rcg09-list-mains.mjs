// RCG-09 Fase 4: lista de geradores sem concessionária (genset_only) não representa disjuntor de
// rede: no card mobile o bloco MCB some; na tabela a célula diz "Sem rede" (não N/D, que seria
// "desconhecido", nem ABERTO/FECHADO). Com rede ou desconhecido, o MCB real continua.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const table = readFileSync(
  process.argv[2] || "frontend/src/features/generators/GeneratorTable.tsx",
  "utf8",
);
assert.match(
  table,
  /function hasMainsSource\(gen: Generator\) \{\s*return gen\.powerTopology !== "genset_only";/,
  "lista não lê a topologia cadastrada",
);
assert.match(
  table,
  /\{hasMainsSource\(gen\) && \(\s*<div>\s*<dt className="text-muted-foreground">MCB<\/dt>/,
  "card mobile precisa tirar o MCB sem concessionária",
);
assert.match(
  table,
  /\{hasMainsSource\(gen\) \? \(\s*<BreakerValue known=\{mcbKnown\} closed=\{gen\.mcb\} \/>\s*\) : \([\s\S]*?Sem rede/,
  "tabela precisa dizer 'Sem rede' no MCB sem concessionária",
);
const mcbUses = table.match(/<BreakerValue known=\{mcbKnown\}/g) || [];
assert.equal(mcbUses.length, 2, "MCB deve aparecer só nos dois pontos com o gate");
console.log("1) lista: sem concessionária, MCB some no mobile e vira 'Sem rede' na tabela: OK");
console.log("RCG-09 Fase 4 lista: OK");
