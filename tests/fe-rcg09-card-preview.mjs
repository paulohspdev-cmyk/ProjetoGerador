// RCG-09 Fase 5: prévia do card no cadastro, pelo fabricante e pela resposta da concessionária,
// com N/D em tudo (não há telemetria antes do cadastro). Renderiza o componente de verdade.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import ts from "typescript";

const require = createRequire(import.meta.url);
const React = require("react");
const jsxRuntime = require("react/jsx-runtime");
const { renderToStaticMarkup } = require("react-dom/server");

const root = "frontend/src/features/generators/";
function load(path, deps) {
  const out = ts.transpileModule(readFileSync(path, "utf8"), {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
      jsx: ts.JsxEmit.ReactJSX,
    },
  }).outputText;
  const module = { exports: {} };
  const req = (name) => {
    if (name in deps) return deps[name];
    if (name.endsWith(".css")) return {};
    throw new Error(`dependência inesperada: ${name}`);
  };
  new Function("require", "module", "exports", out)(req, module, module.exports);
  return module.exports;
}
const base = {
  react: React,
  "react/jsx-runtime": jsxRuntime,
  "@/lib/utils": { cn: (...parts) => parts.filter(Boolean).join(" ") },
  "@/lib/api": {},
};
const flow = load(root + "vertical-card/VerticalPowerFlow.tsx", base);
const preview = load(root + "GeneratorCardPreview.tsx", {
  ...base,
  "./vertical-card/VerticalPowerFlow": flow,
  "./GeneratorEquipmentFields": {},
});

const render = (props) =>
  renderToStaticMarkup(React.createElement(preview.GeneratorCardPreview, props));
const count = (html, text) => html.split(text).length - 1;

// 1) quatro combinações com o mesmo componente
const combos = [
  ["DSE", "DSE 8610 MKII", "sim", "dse", true],
  ["DSE", "DSE 8610 MKII", "nao", "dse", false],
  ["ComAp", "InteliGen 200", "sim", "comap", true],
  ["ComAp", "InteliGen 200", "nao", "comap", false],
];
for (const [manufacturer, model, mains, family, withMains] of combos) {
  const html = render({ name: "Gerador A", tag: "GA-01", model, manufacturer, mains });
  assert.match(html, new RegExp(`data-preview-family="${family}"`), model);
  assert.match(html, new RegExp(family === "dse" ? "is-dse" : "is-comap"));
  assert.equal(html.includes("Power flow horizontal com rede"), withMains, `${model} ${mains}`);
  assert.equal(html.includes("Power flow horizontal sem rede"), !withMains, `${model} ${mains}`);
  assert.equal(html.includes("Rede (V)"), withMains, "linha de rede só com concessionária");
  assert.equal(html.includes('aria-label="MCB'), withMains, "MCB só com concessionária");
  // 2) nada inventado: N/D, contatos desconhecidos, sem comando, sem "sem alarmes"
  assert.ok(
    count(html, ">N/D<") >= (withMains ? 15 : 11),
    `N/D insuficiente: ${count(html, ">N/D<")}`,
  );
  assert.ok(!/MCB I|MCB O|GCB I|GCB O/.test(html), "contato com estado inventado");
  assert.ok(!html.includes('tabindex="0"'), "prévia com controle clicável");
  assert.ok(!/Sem alarmes|ONLINE|Online/.test(html), "estado ou alarme inventado");
  assert.match(html, /PRÉVIA · SEM TELEMETRIA/);
}
console.log("1) quatro combinações (DSE/ComAp × com/sem concessionária) num só componente: OK");
console.log("2) só N/D, contatos '—', sem controle clicável nem estado inventado: OK");

// 3) família pelo fabricante; desconhecido fica genérico
assert.equal(preview.previewFamily("Deep Sea Electronics", "8610"), "dse");
assert.equal(preview.previewFamily(undefined, "InteliLite 9"), "comap");
assert.equal(preview.previewFamily("SmartGen", "HGM9510"), "generic");
console.log("3) família visual pelo fabricante do pack: OK");

// 4) o cadastro mostra a prévia no passo de confirmação, com a resposta da concessionária
const form = readFileSync(root + "RegisterGeneratorButton.tsx", "utf8");
assert.match(
  form,
  /<GeneratorCardPreview[\s\S]*manufacturer=\{selectedController\?\.manufacturer\}[\s\S]*mains=\{mains\}/,
);
console.log("4) cadastro mostra a prévia no passo 3: OK");
console.log("RCG-09 Fase 5 prévia do card: OK");
