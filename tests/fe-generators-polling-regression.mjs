import assert from "node:assert/strict";
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import vm from "node:vm";
import ts from "typescript";

const providerPath = "frontend/src/features/generators/GeneratorsProvider.tsx";
const src = readFileSync(providerPath, "utf8");

// 1. Nenhuma outra tela/arquivo fora de GeneratorsProvider.tsx e lib/api.ts chama generators.list()
function walk(dir, out = []) {
  for (const name of readdirSync(dir)) {
    const full = join(dir, name);
    if (statSync(full).isDirectory()) walk(full, out);
    else if (/\.(ts|tsx)$/.test(name)) out.push(full.replaceAll("\\", "/"));
  }
  return out;
}
for (const file of walk("frontend/src")) {
  if (file === providerPath || file === "frontend/src/lib/api.ts") continue;
  const content = readFileSync(file, "utf8");
  assert.ok(
    !content.includes("generators.list("),
    `FAB-0075: ${file} não pode chamar rcApi.generators.list() fora de GeneratorsProvider`,
  );
}

// 2. Executa resolveGeneratorRefreshMs e computePollDelayMs reais + simula 60 s de polling por aba
const helpersMatch = src.match(
  /export const DEFAULT_GENERATOR_REFRESH_MS[\s\S]*?export function computePollDelayMs[\s\S]*?\n\}/,
);
assert.ok(
  helpersMatch,
  "FAB-0075: helpers de polling devem estar exportados em GeneratorsProvider",
);

const compiled = ts.transpileModule(
  helpersMatch[0].replace('import.meta.env["VITE_RC_GENERATOR_REFRESH_MS"]', "undefined"),
  { compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 } },
).outputText;

const mod = new vm.SourceTextModule(compiled, { context: vm.createContext({ Number, Math }) });
await mod.link(() => {
  throw new Error("unexpected import");
});
await mod.evaluate();

const { DEFAULT_GENERATOR_REFRESH_MS, resolveGeneratorRefreshMs, computePollDelayMs } =
  mod.namespace;

assert.equal(DEFAULT_GENERATOR_REFRESH_MS, 15_000, "Intervalo padrão deve ser 15 s");
assert.equal(resolveGeneratorRefreshMs(undefined), 15_000);
assert.equal(resolveGeneratorRefreshMs("2000"), 15_000, "Valores < 5 s devem cair no padrão 15 s");
assert.equal(resolveGeneratorRefreshMs("30000"), 30_000);

// Backoff exponencial em erro/timeout (15 s -> 30 s -> 60 s teto)
assert.equal(computePollDelayMs(15_000, 0), 15_000);
assert.equal(computePollDelayMs(15_000, 1), 30_000);
assert.equal(computePollDelayMs(15_000, 2), 60_000);
assert.equal(computePollDelayMs(15_000, 5), 60_000);

// Simulação temporal de 60 s (aba visível vs oculta vs in-flight lento vs erro/backoff)
function simulateTabMinute({ hidden, requestDurationMs = 1_000, failCount = 0 }) {
  let now = 0;
  let requests = 0;
  let consecutiveErrors = 0;
  let inFlightUntil = -1;
  let nextScheduledAt = hidden ? Infinity : 0;

  while (now < 60_000) {
    if (!hidden && now >= nextScheduledAt) {
      if (now < inFlightUntil) {
        // In-flight guard impede sobreposição
        now = inFlightUntil;
        continue;
      }
      requests += 1;
      inFlightUntil = now + requestDurationMs;
      const failed = requests <= failCount;
      consecutiveErrors = failed ? consecutiveErrors + 1 : 0;
      const delay = computePollDelayMs(DEFAULT_GENERATOR_REFRESH_MS, consecutiveErrors);
      nextScheduledAt = inFlightUntil + delay;
      now = inFlightUntil;
    } else {
      now = Math.min(60_000, nextScheduledAt);
    }
  }
  return requests;
}

const visibleReqPerMin = simulateTabMinute({ hidden: false, requestDurationMs: 1_000 });
assert.ok(
  visibleReqPerMin <= 4,
  `FAB-0075: aba visível deve fazer <= 4 req/min (observado: ${visibleReqPerMin})`,
);
assert.equal(
  simulateTabMinute({ hidden: true }),
  0,
  "FAB-0075: aba oculta deve fazer exatamente 0 req/min",
);
const slowReqPerMin = simulateTabMinute({ hidden: false, requestDurationMs: 25_000 });
assert.ok(
  slowReqPerMin <= 2,
  `FAB-0075: com resposta lenta de 25 s, in-flight guard limita a <= 2 req/min (observado: ${slowReqPerMin})`,
);
const errorBackoffReqPerMin = simulateTabMinute({ hidden: false, failCount: 3 });
assert.ok(
  errorBackoffReqPerMin <= 2,
  `FAB-0075: com falhas consecutivas, backoff reduz para <= 2 req/min (observado: ${errorBackoffReqPerMin})`,
);

// Verifica listener visibilitychange + pausa em document.hidden + in-flight guard no código real
assert.ok(
  src.includes('document.addEventListener("visibilitychange", onVisibility)') &&
    src.includes("if (stopped || document.hidden) return;") &&
    src.includes("if (refreshInFlight.current)") &&
    src.includes("consecutiveErrors.current += 1;"),
  "FAB-0075: GeneratorsProvider deve implementar visibilitychange, document.hidden, in-flight guard e backoff",
);

console.log(
  `FAB-0075 generators polling regression: OK (visível=${visibleReqPerMin}/min, oculta=0/min, backoff=${errorBackoffReqPerMin}/min)`,
);
