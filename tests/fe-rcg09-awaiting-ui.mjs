// RCG-09 CR-05: telas tratam "aguardando_comunicacao" como neutro, nunca como sem comunicação.
// O comportamento integrado (estado + alarme DSE) está em tests/fe-rcg09-awaiting-state.mjs.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const read = (path) => readFileSync(`frontend/src/features/generators/${path}`, "utf8");

const pill = read("StatusPill.tsx");
assert.match(
  pill,
  /aguardando_comunicacao:\s*"AGUARDANDO COMUNICAÇÃO"/,
  "pílula sem rótulo de aguardando",
);
assert.match(
  pill,
  /aguardando_comunicacao:\s*"bg-muted text-muted-foreground border-border"/,
  "aguardando precisa de estilo neutro, nunca a cor de offline",
);
const dse = read("dse-alarm-display.ts");
assert.match(
  dse,
  /function hasCurrentReading[\s\S]{0,400}"aguardando_comunicacao"/,
  "alarme DSE não pode valer como ativo enquanto aguarda a 1ª amostra",
);
console.log("1) pílula neutra 'AGUARDANDO COMUNICAÇÃO'; alarme DSE sem leitura atual: OK");
console.log("RCG-09 CR-05 telas (aguardando): OK");
