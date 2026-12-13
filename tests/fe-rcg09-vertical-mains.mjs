// RCG-09 Fase 4: card vertical sem concessionária (genset_only) não mostra medição de rede na
// tabela elétrica (o fluxo já remove torre e MCB). Com rede ou desconhecido, a linha fica.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const card = readFileSync(
  process.argv[2] || "frontend/src/features/generators/PowerFlowCard.tsx",
  "utf8",
);
assert.match(
  card,
  /\.\.\.\(hasMainsSource\s*\?\s*\[\s*\{\s*label: "Rede \(V\)"/,
  "linha 'Rede (V)' precisa sumir sem concessionária",
);
assert.match(
  card,
  /hasMainsSource\s*\?\s*\[\s*\{\s*text: formatNumber\(mainsKnown \? mainsFrequency/,
  "frequência da rede precisa sumir sem concessionária",
);
console.log("1) vertical: sem concessionária remove 'Rede (V)' e a frequência da rede: OK");
console.log("RCG-09 Fase 4 vertical: OK");
