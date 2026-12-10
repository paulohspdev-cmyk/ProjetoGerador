import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const card = readFileSync("frontend/src/features/generators/PowerFlowCard.tsx", "utf8");

assert.ok(
  card.includes(
    'result.ok === true && "feedback_confirmed" in result && result.feedback_confirmed === true',
  ),
  "FE-02: PowerFlowCard deve exigir result.ok e feedback_confirmed para sucesso",
);
assert.ok(
  card.includes('result.ok === false || result.state === "failed" || result.state === "rejected"'),
  "FE-02: PowerFlowCard deve classificar falha/rejeição como erro",
);
assert.ok(
  card.includes('if (!commandMessage || commandMessage.tone !== "success") return;'),
  "FE-02: mensagens de erro e aviso não podem desaparecer automaticamente",
);
assert.ok(
  !card.includes("setCommandMessage(null), 2000"),
  "FE-02: timeout efêmero de 2 s deve ser removido",
);
assert.ok(
  card.includes("data-command-tone={commandMessage.tone}") &&
    card.includes("text-offline") &&
    card.includes("text-alert") &&
    card.includes("text-online"),
  "FE-02: card deve distinguir visualmente sucesso, aviso e erro",
);

console.log("FE-02 (vertical card) regression: OK");
