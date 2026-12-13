// RCG-09 Fase 4: card compacto sem concessionária (powerTopology=genset_only) não mostra a linha
// MAINS nem a frequência da rede; com rede (ou topologia desconhecida) continua mostrando.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const card = readFileSync("frontend/src/features/generators/CompactCard.tsx", "utf8");
assert.match(
  card,
  /const hasMainsSource = gen\.powerTopology !== "genset_only";/,
  "compacto não lê a topologia cadastrada",
);
assert.match(
  card,
  /\.\.\.\(hasMainsSource\s*\?\s*\[\s*\{\s*label: "MAINS"/,
  "linha MAINS precisa sumir sem concessionária",
);
assert.match(
  card,
  /hasMainsSource\s*\?\s*\[\s*\{\s*text: formatNumber\(mainsKnown \? mainsFrequency/,
  "frequência da rede precisa sumir sem concessionária",
);
assert.match(card, /data-power-topology=/, "card sem o atributo da topologia");
console.log("1) compacto: sem concessionária remove MAINS e frequência da rede: OK");
console.log("RCG-09 Fase 4 compacto: OK");
