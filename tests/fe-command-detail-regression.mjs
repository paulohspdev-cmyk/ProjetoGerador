import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import ts from "typescript";

const detailSrc = readFileSync(
  "frontend/src/features/generators/GeneratorDetailScreen.tsx",
  "utf8",
);

// Executa classifyCommandBanner real extraído de GeneratorDetailScreen.tsx
const match = detailSrc.match(/export function classifyCommandBanner\([\s\S]*?\n\}/);
assert.ok(match, "FE-02: classifyCommandBanner deve estar exportada em GeneratorDetailScreen.tsx");

const compiled = ts.transpileModule(match[0], {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
}).outputText;

const context = vm.createContext({});
const mod = new vm.SourceTextModule(compiled, { context });
await mod.link(() => {
  throw new Error("unexpected import");
});
await mod.evaluate();

const { classifyCommandBanner } = mod.namespace;

for (const label of ["START", "STOP"]) {
  // 1. Sucesso exige ok === true && feedback_confirmed === true && state não falho
  const okConfirmed = classifyCommandBanner(label, {
    ok: true,
    feedback_confirmed: true,
    state: "confirmed",
    rpm_after: 1800,
  });
  assert.equal(okConfirmed.tone, "success", `${label}: ok+confirmed deve ser success`);
  assert.match(okConfirmed.text, /confirmado pelo controlador/i);

  // 2. Falha explícita (ok=false, feedback_confirmed=false)
  const failed = classifyCommandBanner(label, {
    ok: false,
    feedback_confirmed: false,
    state: "failed",
  });
  assert.equal(failed.tone, "error", `${label}: ok=false deve ser error`);

  // 3. Aceito sem confirmação física (ok=true, feedback_confirmed=false)
  const unconfirmed = classifyCommandBanner(label, {
    ok: true,
    feedback_confirmed: false,
    state: "accepted",
  });
  assert.equal(unconfirmed.tone, "warning", `${label}: ok=true sem feedback deve ser warning`);
  assert.match(unconfirmed.text, /sem confirmação física/i);

  // 4. ok=false com feedback_confirmed=true -> error
  const okFalseWithFeedback = classifyCommandBanner(label, {
    ok: false,
    feedback_confirmed: true,
    state: "failed",
  });
  assert.equal(okFalseWithFeedback.tone, "error", `${label}: ok=false deve prevalecer como error`);

  // 5. Contrato contraditório: ok=true, feedback_confirmed=true, mas state="failed" -> error
  const contradictory = classifyCommandBanner(label, {
    ok: true,
    feedback_confirmed: true,
    state: "failed",
  });
  assert.equal(
    contradictory.tone,
    "error",
    `${label}: state=failed deve prevalecer sobre flags positivos`,
  );

  // 6. state="in_progress" (ok=false, accepted=true) -> SEMPRE warning (nunca sucesso, nunca erro)
  const inProgressDefault = classifyCommandBanner(label, {
    ok: false,
    feedback_confirmed: false,
    state: "in_progress",
  });
  assert.equal(inProgressDefault.tone, "warning", `${label}: in_progress deve ser warning`);
  assert.match(inProgressDefault.text, /em andamento.*não repita/i);

  const inProgressWithReason = classifyCommandBanner(label, {
    ok: false,
    feedback_confirmed: false,
    state: "in_progress",
    reason: "Comando entregue; aguarde o motor responder antes de repetir.",
  });
  assert.equal(
    inProgressWithReason.tone,
    "warning",
    `${label}: in_progress com reason deve ser warning`,
  );
  assert.match(inProgressWithReason.text, /aguarde o motor responder/i);

  // 7. Contraditório: ok=true, feedback_confirmed=true com state="in_progress" -> ainda warning
  const inProgressContradictory = classifyCommandBanner(label, {
    ok: true,
    feedback_confirmed: true,
    state: "in_progress",
  });
  assert.equal(
    inProgressContradictory.tone,
    "warning",
    `${label}: in_progress nunca pode virar success`,
  );
}

// Verifica cooldown de 60 s em in_progress (bloqueia botões até expirar ou mudar estado)
assert.ok(
  detailSrc.includes("export const IN_PROGRESS_COOLDOWN_MS = 60_000;") &&
    detailSrc.includes("if (inProgressCooldown !== null) return false;") &&
    detailSrc.includes('=== "in_progress"') &&
    detailSrc.includes("model.running === inProgressCooldown.expectedRunning"),
  "FE-02/FAB-0063b: tela de detalhe deve aplicar cooldown de 60s ou até próximo estado em in_progress",
);
assert.ok(
  detailSrc.includes("if (commandBusy) return;") &&
    detailSrc.includes("data-command-tone={message.tone}") &&
    detailSrc.includes("border-offline/50") &&
    detailSrc.includes("border-alert/50") &&
    detailSrc.includes("border-online/50"),
  "FE-02: tela de detalhe deve bloquear concorrência e distinguir visualmente os 3 tons",
);

// Verifica FE-12 (trava busy contra clique duplo em DeleteGeneratorButton)
const delSrc = readFileSync("frontend/src/features/generators/DeleteGeneratorButton.tsx", "utf8");
assert.ok(
  (delSrc.includes("const [busy, setBusy] = useState(false);") &&
    delSrc.includes("disabled={busy}") &&
    delSrc.includes("if (busy) return;") &&
    delSrc.includes("finally {\n          setBusy(false);")) ||
    delSrc.includes("finally {\r\n          setBusy(false);"),
  "FE-12: DeleteGeneratorButton deve bloquear clique duplo e sempre liberar no finally",
);

console.log("FE-02 (detail behavioral) & FE-12 regression: OK");
