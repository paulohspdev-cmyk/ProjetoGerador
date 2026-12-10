import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import ts from "typescript";

const card = readFileSync("frontend/src/features/generators/PowerFlowCard.tsx", "utf8");
const match = card.match(/export function classifyCardCommandFeedback\([\s\S]*?\n\}/);
assert.ok(match, "FE-02: classifyCardCommandFeedback deve estar exportada em PowerFlowCard.tsx");

const compiled = ts.transpileModule(match[0], {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
}).outputText;

const mod = new vm.SourceTextModule(compiled, { context: vm.createContext({}) });
await mod.link(() => {
  throw new Error("unexpected import");
});
await mod.evaluate();

const { classifyCardCommandFeedback } = mod.namespace;

for (const label of ["START", "STOP"]) {
  assert.equal(
    classifyCardCommandFeedback(label, { ok: true, feedback_confirmed: true, state: "confirmed" })
      .tone,
    "success",
  );
  assert.equal(
    classifyCardCommandFeedback(label, { ok: true, feedback_confirmed: false, state: "accepted" })
      .tone,
    "warning",
  );
  assert.equal(
    classifyCardCommandFeedback(label, { ok: false, feedback_confirmed: false, state: "rejected" })
      .tone,
    "error",
  );
  assert.equal(
    classifyCardCommandFeedback(label, { ok: false, feedback_confirmed: true, state: "failed" })
      .tone,
    "error",
  );
  assert.equal(
    classifyCardCommandFeedback(label, { ok: true, feedback_confirmed: true, state: "rejected" })
      .tone,
    "error",
    `${label}: state=rejected deve prevalecer sobre flags positivos`,
  );
  const inProg = classifyCardCommandFeedback(label, {
    ok: false,
    feedback_confirmed: false,
    state: "in_progress",
  });
  assert.equal(inProg.tone, "warning", `${label}: in_progress deve ser warning`);
  assert.match(inProg.text, /em andamento.*não repita/i);
  assert.equal(
    classifyCardCommandFeedback(label, { ok: true, feedback_confirmed: true, state: "in_progress" })
      .tone,
    "warning",
    `${label}: in_progress nunca pode virar success`,
  );
}

assert.ok(
  card.includes("export const IN_PROGRESS_COOLDOWN_MS = 60_000;") &&
    card.includes("inProgressCooldown === null") &&
    card.includes('=== "in_progress"') &&
    card.includes("running === inProgressCooldown.expectedRunning"),
  "FAB-0063b: card vertical deve desabilitar comandos por 60s ou até mudança de estado em in_progress",
);

assert.ok(
  card.includes('if (!commandMessage || commandMessage.tone !== "success") return;'),
  "FE-02: mensagens de erro e aviso não podem desaparecer automaticamente",
);
assert.ok(
  !card.includes("setCommandMessage(null), 2000"),
  "FE-02: timeout efêmero de 2 s deve ser removido",
);

console.log("FE-02 (vertical card behavioral) regression: OK");
