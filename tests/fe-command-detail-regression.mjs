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

// Verifica store compartilhado command-cooldown.ts (persistência em sessionStorage, remount e reconciliação)
const cooldownSrc = readFileSync("frontend/src/features/generators/command-cooldown.ts", "utf8");
const cooldownCompiled = ts.transpileModule(cooldownSrc, {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
}).outputText;

const storageBacking = new Map();
const fakeSessionStorage = {
  getItem: (k) => (storageBacking.has(k) ? storageBacking.get(k) : null),
  setItem: (k, v) => storageBacking.set(k, String(v)),
  removeItem: (k) => storageBacking.delete(k),
};
let fakeNow = 1_700_000_000_000;

async function loadCooldownModule(storage = fakeSessionStorage) {
  const listeners = new Map();
  const ctx = vm.createContext({
    Date: { now: () => fakeNow },
    Map,
    Number,
    Object,
    Math,
    JSON,
    Set,
    window: {
      sessionStorage: storage,
      setTimeout: () => 1,
      clearTimeout: () => {},
      addEventListener: (type, fn) => listeners.set(type, fn),
      removeEventListener: (type) => listeners.delete(type),
    },
  });
  const reactStub = new vm.SyntheticModule(
    ["useEffect", "useState"],
    function () {
      this.setExport("useEffect", () => {});
      this.setExport("useState", (init) => [typeof init === "function" ? init() : init, () => {}]);
    },
    { context: ctx },
  );
  const m = new vm.SourceTextModule(cooldownCompiled, { context: ctx });
  await m.link((spec) => {
    if (spec === "react") return reactStub;
    throw new Error(`unexpected import: ${spec}`);
  });
  await m.evaluate();
  return { ns: m.namespace, listeners };
}

// 1. Detalhe grava in_progress para gen-1
const instanceA = await loadCooldownModule();
instanceA.ns.setCommandCooldown(
  "gen-1",
  {
    action: "start",
    expectedRunning: true,
    message: "START em andamento, aguarde — não repita",
  },
  60_000,
  fakeNow,
);

// 2. Simula navegação/remount (nova instância do módulo lendo do mesmo sessionStorage)
const instanceB = await loadCooldownModule();
const persisted = instanceB.ns.getCommandCooldown("gen-1", fakeNow + 5_000);
assert.ok(persisted, "FAB-0063b: cooldown deve sobreviver a navegação/remount via sessionStorage");
assert.equal(persisted.action, "start");
assert.equal(persisted.expiresAt, fakeNow + 60_000);
assert.equal(
  instanceB.ns.getCommandCooldown("gen-2", fakeNow + 5_000),
  null,
  "FAB-0063b: cooldown é isolado por generatorId",
);

// 3. Reconciliação por mudança de estado do motor libera imediatamente
assert.equal(instanceB.ns.reconcileCommandCooldown("gen-1", true, false, fakeNow + 5_000), false);
assert.equal(instanceB.ns.reconcileCommandCooldown("gen-1", true, true, fakeNow + 5_000), true);
assert.equal(instanceB.ns.getCommandCooldown("gen-1", fakeNow + 5_000), null);

// 4. STOP in_progress expira automaticamente após 60 s absolutos
instanceB.ns.setCommandCooldown(
  "gen-1",
  { action: "stop", expectedRunning: false, message: "STOP em andamento" },
  60_000,
  fakeNow,
);
assert.ok(instanceB.ns.getCommandCooldown("gen-1", fakeNow + 59_999));
assert.equal(instanceB.ns.getCommandCooldown("gen-1", fakeNow + 60_000), null);

// 5. rc:unauthorized limpa cooldowns ativos
instanceB.ns.setCommandCooldown(
  "gen-1",
  { action: "start", expectedRunning: true, message: "START em andamento" },
  60_000,
  fakeNow,
);
instanceB.listeners.get("rc:unauthorized")?.();
assert.equal(instanceB.ns.getCommandCooldown("gen-1", fakeNow), null);

// 6. sessionStorage com getItem ok (null) mas setItem lançando QuotaExceededError: memória preserva cooldown
const writeFailingStorage = {
  getItem: () => null,
  setItem: () => {
    throw new Error("QuotaExceededError");
  },
  removeItem: () => {
    throw new Error("QuotaExceededError");
  },
};
const instanceQuota = await loadCooldownModule(writeFailingStorage);
instanceQuota.ns.setCommandCooldown(
  "gen-quota",
  { action: "start", expectedRunning: true, message: "START em andamento (quota)" },
  60_000,
  fakeNow,
);
const fromMemQuota = instanceQuota.ns.getCommandCooldown("gen-quota", fakeNow + 5_000);
assert.ok(
  fromMemQuota,
  "FAB-0063b: falha em sessionStorage.setItem não pode zerar o cooldown em memória",
);
assert.equal(fromMemQuota.message, "START em andamento (quota)");
assert.equal(instanceQuota.ns.getCommandCooldown("gen-quota", fakeNow + 60_000), null);

// 7. sessionStorage com getItem e setItem lançando SecurityError: memória continua funcionando
const fullyBlockedStorage = {
  getItem: () => {
    throw new Error("SecurityError");
  },
  setItem: () => {
    throw new Error("SecurityError");
  },
  removeItem: () => {
    throw new Error("SecurityError");
  },
};
const instanceBlocked = await loadCooldownModule(fullyBlockedStorage);
instanceBlocked.ns.setCommandCooldown(
  "gen-blocked",
  { action: "stop", expectedRunning: false, message: "STOP em andamento (privado)" },
  60_000,
  fakeNow,
);
const fromMemBlocked = instanceBlocked.ns.getCommandCooldown("gen-blocked", fakeNow + 1_000);
assert.ok(
  fromMemBlocked,
  "FAB-0063b: falha em sessionStorage.getItem/setItem deve manter cooldown em memória",
);
assert.equal(fromMemBlocked.action, "stop");

assert.ok(
  detailSrc.includes("useCommandCooldown(gen.id, model.runningKnown, model.running)") &&
    detailSrc.includes("setCommandCooldown(gen.id,") &&
    detailSrc.includes("if (inProgressCooldown !== null) return false;") &&
    detailSrc.includes("if (commandBusy) return;") &&
    detailSrc.includes("data-command-tone={visibleMessage.tone}"),
  "FE-02/FAB-0063b: tela de detalhe deve consumir store compartilhado de cooldown",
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
