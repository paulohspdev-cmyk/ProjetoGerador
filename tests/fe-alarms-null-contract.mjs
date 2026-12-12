// RCG-08 F06-03: alarms ausente = null (N/D), nunca 0. O tipo aceita null e nenhum consumidor
// compara gen.alarms cru com número (null > 0 é false em JS, mas o contrato exige tratar null).
import assert from "node:assert/strict";
import { readFileSync, readdirSync, statSync } from "node:fs";
import { join } from "node:path";

const type = readFileSync("frontend/src/data/generators.ts", "utf8");
const block = type.slice(type.indexOf("export type Generator = {"));
assert.match(
  block.slice(0, block.indexOf("\n};")),
  /\n  alarms: number \| null;/,
  "tipo: alarms: number | null",
);
console.log("1) Generator.alarms: number | null: OK");

const files = [];
const walk = (d) => {
  for (const n of readdirSync(d)) {
    const p = join(d, n);
    if (statSync(p).isDirectory()) walk(p);
    else if (/\.(ts|tsx)$/.test(n)) files.push(p);
  }
};
walk("frontend/src");
const raw = /\b(?:gen|g|generator)\.alarms\s*(?:>|<|>=|<=|===|!==)\s*\d/;
const offenders = files.filter((f) => raw.test(readFileSync(f, "utf8")));
assert.deepEqual(offenders, [], `comparação crua de alarms (use ?? ou metricNumber): ${offenders}`);
console.log("2) nenhum consumidor compara gen.alarms cru com número: OK");

const detail = readFileSync(
  "frontend/src/features/generators/detail/detail-status-badges.ts",
  "utf8",
);
assert.match(detail, /if \(alarms == null \|\| !Number\.isFinite\(alarms\)\) return "nd";/);
console.log("3) detalhe mostra N/D com alarms null (F06-01): OK");
console.log("RCG-08 F06-03 frontend alarms null: OK");
