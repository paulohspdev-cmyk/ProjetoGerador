// RCG-08 Q01 rev 105: todo componente que envia comando ao gerador usa commandAvailability
// (regra única: sinal negativo ou ausente de comunicação bloqueia). Nada de gate por status cru.
import assert from "node:assert/strict";
import { readFileSync, readdirSync, statSync } from "node:fs";
import { join } from "node:path";

const files = [];
const walk = (d) => {
  for (const n of readdirSync(d)) {
    const p = join(d, n);
    if (statSync(p).isDirectory()) walk(p);
    else if (/\.(ts|tsx)$/.test(n)) files.push(p);
  }
};
walk("frontend/src");

const senders = files.filter((f) => /rcApi\.generators\.command\(/.test(readFileSync(f, "utf8")));
assert.ok(senders.length >= 2, `esperado card e detalhe enviando comando: ${senders}`);
for (const f of senders) {
  const src = readFileSync(f, "utf8");
  assert.match(src, /commandAvailability\(gen\)/, `${f}: envia comando sem commandAvailability`);
  assert.match(src, /availability\.available/, `${f}: não usa availability.available no gate`);
  assert.doesNotMatch(
    src,
    /canOperate\s*=[\s\S]{0,200}gen\.status === "online"/,
    `${f}: gate de comando por status cru`,
  );
}
console.log(`1) ${senders.length} componentes que enviam comando usam commandAvailability: OK`);
console.log("RCG-08 rev 105 guardrail de comando: OK");
