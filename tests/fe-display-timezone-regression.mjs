// FAB-0126 (13): horário do painel sempre em America/Sao_Paulo, mesmo com processo em UTC
// (SSR/servidor) — caso da auditoria: 07:45 UTC exibido como "local" em vez de 04:45.
process.env.TZ = "UTC";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import ts from "typescript";

const src = readFileSync("frontend/src/lib/display-timezone.ts", "utf8");
const { outputText } = ts.transpileModule(src, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const mod = { exports: {} };
// mesmo realm do teste: instala no Date.prototype real
const fn = new Function("module", "exports", outputText);
fn(mod, mod.exports);

const at = new Date(Date.UTC(2026, 11, 12, 7, 45, 29)); // 07:45:29 UTC
assert.equal(at.getUTCHours(), 7);
assert.match(at.toLocaleTimeString("pt-BR"), /^04:45:29$/);
assert.match(at.toLocaleString("pt-BR"), /12\/12\/2026,? 04:45:29/);
assert.match(at.toLocaleTimeString(), /^04:45:29$/); // sem locale: pt-BR + fuso da operação
assert.equal(at.toLocaleDateString("pt-BR"), "12/12/2026");
// virada de dia: 02:10 UTC do dia 13 ainda é dia 12 em São Paulo
assert.equal(new Date(Date.UTC(2026, 11, 13, 2, 10)).toLocaleDateString("pt-BR"), "12/12/2026");
// timeZone explícito continua respeitado
assert.match(at.toLocaleTimeString("pt-BR", { timeZone: "UTC" }), /^07:45:29$/);
// opções de formato combinam com o fuso padrão
assert.equal(at.toLocaleTimeString("pt-BR", { hour: "2-digit", minute: "2-digit" }), "04:45");
// instalar duas vezes não empilha (idempotente)
mod.exports.installDisplayTimeZone();
assert.match(at.toLocaleTimeString("pt-BR"), /^04:45:29$/);
assert.match(mod.exports.formatDisplayShort(at), /^12\/12,? 04:45$/);
console.log(
  "1) com o processo em UTC: 07:45:29 UTC exibe 04:45:29 (America/Sao_Paulo); virada de dia correta; timeZone explícito respeitado; idempotente: OK",
);

const utils = readFileSync("frontend/src/lib/utils.ts", "utf8");
assert.match(utils, /import "\.\/display-timezone";/);
const download = readFileSync("frontend/src/lib/download.ts", "utf8");
assert.ok(!download.includes("getHours()") && download.includes("formatDisplayShort"));
console.log("2) carregado por lib/utils (todo o app) e carimbo de exportação no mesmo fuso: OK");
console.log("FAB-0126 fuso de exibição (frontend): OK");
