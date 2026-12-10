import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const src = readFileSync("frontend/src/server.ts", "utf8");
assert.ok(
  src.includes(".catch((error) => {") &&
    src.includes("serverEntryPromise = undefined;") &&
    src.includes("throw error;"),
  "FE-10: getServerEntry() deve limpar serverEntryPromise se o import falhar",
);

console.log("FE-10 server.ts SSR regression: OK");
