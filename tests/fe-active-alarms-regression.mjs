import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import ts from "typescript";

const src = readFileSync("frontend/src/features/generators/use-active-alarms.ts", "utf8");
const compiled = ts.transpileModule(src, {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
}).outputText;

const pending = [];
const context = vm.createContext({
  Error,
  window: {
    addEventListener() {},
    removeEventListener() {},
    setInterval() {
      return 1;
    },
    clearInterval() {},
  },
  document: {
    hidden: false,
    addEventListener() {},
    removeEventListener() {},
  },
});

const reactMod = new vm.SyntheticModule(
  ["useEffect", "useState"],
  function () {
    this.setExport("useEffect", () => {});
    this.setExport("useState", (init) => [typeof init === "function" ? init() : init, () => {}]);
  },
  { context },
);
const authMod = new vm.SyntheticModule(
  ["useAuth"],
  function () {
    this.setExport("useAuth", () => ({ user: null }));
  },
  { context },
);
const apiMod = new vm.SyntheticModule(
  ["industrialApi"],
  function () {
    this.setExport("industrialApi", {
      alarms: {
        list() {
          return new Promise((resolve, reject) => {
            pending.push({ resolve, reject });
          });
        },
      },
    });
  },
  { context },
);

const mod = new vm.SourceTextModule(compiled, { context });
await mod.link((specifier) => {
  if (specifier === "react") return reactMod;
  if (specifier === "@/features/auth/AuthProvider") return authMod;
  if (specifier === "@/lib/industrial-api") return apiMod;
  throw new Error(`unexpected import: ${specifier}`);
});
await mod.evaluate();

const { loadActiveAlarms, syncActiveAlarmsSession, resetActiveAlarmsCache } = mod.namespace;

// 1. Sessão A inicia GET; logout normal (user=null) acontece antes da resposta atrasada
syncActiveAlarmsSession("user-A");
const pA = loadActiveAlarms(true);
assert.equal(pending.length, 1);

syncActiveAlarmsSession(null);

// Sessão B entra e inicia nova consulta
syncActiveAlarmsSession("user-B");
const pB = loadActiveAlarms(true);
assert.equal(pending.length, 2, "Sessão B deve disparar novo GET independente de A");

// Resposta atrasada da Sessão A chega depois -> NÃO pode repovoar cache nem derrubar inflight de B
pending[0].resolve([{ id: 1, active: true, code: "OLD_A" }]);
const snapAfterLateA = await pA;
assert.equal(
  snapAfterLateA.alarms.length,
  0,
  "Resposta atrasada da sessão A não pode contaminar cache",
);

// Resposta da Sessão B chega -> popula corretamente
pending[1].resolve([{ id: 2, active: true, code: "NEW_B" }]);
const snapB = await pB;
assert.equal(snapB.alarms.length, 1);
assert.equal(snapB.alarms[0].code, "NEW_B");
assert.equal(snapB.error, null);

// 2. Erro na consulta deve ser exposto em snapshot.error (não silenciado)
const pErr = loadActiveAlarms(true);
assert.equal(pending.length, 3);
pending[2].reject(new Error("Backend 503"));
const snapErr = await pErr;
assert.equal(snapErr.error, "Backend 503", "Erro de API deve ficar visível em snapshot.error");

// 3. Reset limpa cache e erro
resetActiveAlarmsCache();
const pAfterReset = loadActiveAlarms(false);
assert.equal(pending.length, 4);
pending[3].resolve([]);
const snapClean = await pAfterReset;
assert.equal(snapClean.alarms.length, 0);
assert.equal(snapClean.error, null);

console.log("FE-03 active alarms behavioral regression: OK");
