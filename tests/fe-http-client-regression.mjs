import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import ts from "typescript";

const source = readFileSync("frontend/src/lib/http-client.ts", "utf8");
assert.ok(
  source.includes("globalThis.setTimeout(() => URL.revokeObjectURL(href), 10_000);"),
  "FE-11: revokeObjectURL deve ser adiado via setTimeout",
);

// Executa httpRequest contra resposta 422 Pydantic (detail em array)
const sanitized = source.replace('import.meta.env["VITE_RC_API_BASE_URL"]', '""');
const compiled = ts.transpileModule(sanitized, {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
}).outputText;

const context = vm.createContext({
  AbortController,
  CustomEvent: class CustomEvent {},
  fetch: async () => ({
    ok: false,
    status: 422,
    json: async () => ({
      detail: [
        { loc: ["body", "listenPort"], msg: "Input should be less than or equal to 65535" },
        { loc: ["body", "tag"], msg: "Field required" },
      ],
    }),
  }),
  globalThis,
  URL,
});

const mod = new vm.SourceTextModule(compiled, { context });
await mod.link(() => {
  throw new Error("unexpected import");
});
await mod.evaluate();

let caught = null;
try {
  await mod.namespace.httpRequest("/api/generators", { method: "POST" });
} catch (err) {
  caught = err;
}
assert.ok(caught, "FE-06: deve lançar HttpError em HTTP 422");
assert.equal(caught.status, 422);
assert.equal(
  caught.message,
  "listenPort: Input should be less than or equal to 65535; tag: Field required",
  "FE-06: deve formatar array detail do FastAPI 422",
);

console.log("FE-06 & FE-11 http-client regression: OK");
