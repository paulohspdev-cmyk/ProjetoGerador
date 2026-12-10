import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import ts from "typescript";

const src = readFileSync("frontend/src/server.ts", "utf8");
const compiled = ts.transpileModule(src, {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
}).outputText;

const context = vm.createContext({
  console: { error() {} },
  Headers,
  Request,
  Response,
  URL,
  process,
});

const emptyMod = (exportsObj) =>
  new vm.SyntheticModule(
    Object.keys(exportsObj),
    function () {
      for (const [k, v] of Object.entries(exportsObj)) this.setExport(k, v);
    },
    { context },
  );

const mod = new vm.SourceTextModule(compiled, { context });
await mod.link((specifier) => {
  if (specifier === "./lib/error-capture")
    return emptyMod({ consumeLastCapturedError: () => null });
  if (specifier === "./lib/error-page")
    return emptyMod({ renderErrorPage: () => "<html>SSR_FALLBACK_500</html>" });
  if (specifier === "node:fs/promises")
    return emptyMod({ readFile: async () => Buffer.alloc(0), realpath: async (p) => p });
  if (specifier === "node:path")
    return emptyMod({ extname: () => ".js", resolve: (...p) => p.join("/"), sep: "/" });
  throw new Error(`unexpected import: ${specifier}`);
});
await mod.evaluate();

const { createServerEntryLoader, createServerHandler } = mod.namespace;

let attempts = 0;
const loader = createServerEntryLoader(async () => {
  attempts += 1;
  if (attempts === 1) throw new Error("transient boot failure");
  return {
    async fetch() {
      return new Response("<html>OK_SSR</html>", {
        status: 200,
        headers: { "content-type": "text/html; charset=utf-8" },
      });
    },
  };
});

const server = createServerHandler(loader);

// 1ª requisição: falha transitória -> retorna 500 HTML e limpa cache
const r1 = await server.fetch(new Request("http://localhost/"), {}, {});
assert.equal(r1.status, 500);
assert.match(await r1.text(), /SSR_FALLBACK_500/);
assert.equal(attempts, 1);

// 2ª requisição: tenta novamente e recupera com 200 HTML + Cache-Control no-store
const r2 = await server.fetch(new Request("http://localhost/"), {}, {});
assert.equal(r2.status, 200);
assert.match(await r2.text(), /OK_SSR/);
assert.match(r2.headers.get("cache-control") ?? "", /no-store/);
assert.equal(attempts, 2);

// 3ª requisição: usa entry cacheado sem chamar loader novamente
const r3 = await server.fetch(new Request("http://localhost/"), {}, {});
assert.equal(r3.status, 200);
assert.equal(attempts, 2, "Entry recuperado deve permanecer em cache nas requisições seguintes");

console.log("FE-10 server.ts SSR behavioral regression: OK");
