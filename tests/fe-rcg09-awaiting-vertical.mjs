// RCG-09 CR-05: card vertical mostra "AGUARDANDO COMUNICAÇÃO" neutro, nunca "SEM COMUNICAÇÃO".
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const card = readFileSync("frontend/src/features/generators/PowerFlowCard.tsx", "utf8");
assert.match(
  card,
  /awaiting\s*\?\s*"AGUARDANDO COMUNICAÇÃO"/,
  "card vertical sem rótulo de aguardando",
);
assert.match(
  card,
  /\|\|\s*awaiting\s*\?\s*"is-unconfigured"/,
  "aguardando precisa da classe neutra",
);
console.log("1) card vertical: aguardando neutro com rótulo próprio: OK");
console.log("RCG-09 CR-05 card vertical (aguardando): OK");
