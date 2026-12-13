// RCG-08 / Q01 rev 94 (R94-F0): contrato executável do estado único do gerador.
// Estado desconhecido nunca vira estado positivo; stale/offline = sem comunicação.
import ts from "typescript";
import vm from "node:vm";

const CASES = [
  [{ status: "alerta" }, ["nd"], "alerta sem `communicating` deve ser N/D"],
  [{ status: "alerta", communicating: null }, ["nd"], "alerta com communicating nulo deve ser N/D"],
  [{ status: "alerta", communicating: true }, ["comunicando_alarme"], "alerta comprovado"],
  [{ status: "alerta", communicating: false }, ["sem_comunicacao"], "alerta sem resposta"],
  [{ status: "online", telemetryStale: true }, ["sem_comunicacao"], "telemetria expirada"],
  [
    { status: "alerta", telemetryStale: true },
    ["sem_comunicacao"],
    "alerta com telemetria expirada",
  ],
  [{ status: "offline" }, ["sem_comunicacao"], "offline"],
  [
    { status: "nao_configurado" },
    ["nao_configurado", "nd"],
    "não configurado não é retirado nem online",
  ],
  [{ status: "manutencao" }, ["nd"], "status não reconhecido deve ser N/D"],
  [{ status: "online", enabled: false }, ["retirado"], "desativado no cadastro"],
  // R95-01: sinal negativo prevalece sobre status=online; online só com communicating=true
  [
    { status: "online", communicating: false },
    ["sem_comunicacao"],
    "online com communicating=false",
  ],
  [
    { status: "online", communication: "offline" },
    ["sem_comunicacao"],
    "online com communication=offline",
  ],
  [
    { status: "online", communicating: true, communication: "offline" },
    ["sem_comunicacao"],
    "conflito communicating=true × communication=offline",
  ],
  [{ status: "online" }, ["nd", "sem_comunicacao"], "online sem prova de comunicação"],
  [{ status: "online", communicating: true }, ["online"], "online comprovado"],
  // Q01 rev 96: degraded, nao_configurado e conflito communicating=false × communication=online
  [
    { status: "online", communicating: true, communication: "degraded" },
    ["sem_comunicacao"],
    "online com communication=degraded",
  ],
  [
    { status: "online", communicating: true, communication: "nao_configurado" },
    ["nao_configurado"],
    "online com communication=nao_configurado",
  ],
  [
    { status: "online", communicating: false, communication: "online" },
    ["sem_comunicacao"],
    "conflito communicating=false × communication=online",
  ],
];

// R95-01 (M01): generatorDisplayStatus/isGeneratorConnected (vocabulário legado de ~20 telas)
// seguem a mesma regra quando existem: conflito com status online nunca é online/conectado.
const DISPLAY_CASES = [
  [{ status: "online", communicating: false }, "online com communicating=false"],
  [{ status: "online", communication: "offline" }, "online com communication=offline"],
  [{ status: "online" }, "online sem prova de comunicação"],
  [{ status: "alerta", communicating: false }, "alerta com communicating=false"],
  // Q01 rev 96
  [
    { status: "online", communicating: true, communication: "degraded" },
    "online com communication=degraded",
  ],
  [
    { status: "online", communicating: true, communication: "nao_configurado" },
    "online com communication=nao_configurado",
  ],
  [
    { status: "online", communicating: false, communication: "online" },
    "conflito communicating=false × communication=online",
  ],
];

/** Devolve a lista de violações do contrato para o código-fonte de data/generators.ts. */
export function generatorStateContractViolations(source) {
  if (!/export function generatorState\(/.test(source)) return ["generatorState ausente"];
  let generatorState;
  let exportsOf = {};
  try {
    const { outputText } = ts.transpileModule(source, {
      compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
    });
    const mod = { exports: {} };
    vm.runInNewContext(outputText, { module: mod, exports: mod.exports, require: () => ({}) });
    generatorState = mod.exports.generatorState;
    exportsOf = mod.exports;
  } catch (error) {
    return [`generatorState não executável: ${error instanceof Error ? error.message : error}`];
  }
  const violations = [];
  for (const [input, allowed, reason] of CASES) {
    const got = generatorState(input);
    if (!allowed.includes(got)) {
      violations.push(
        `${reason}: ${JSON.stringify(input)} -> "${got}" (esperado ${allowed.join(" ou ")})`,
      );
    }
  }
  const { generatorDisplayStatus, isGeneratorConnected } = exportsOf;
  for (const [input, reason] of DISPLAY_CASES) {
    if (typeof generatorDisplayStatus === "function") {
      const shown = generatorDisplayStatus(input);
      if (shown === "online" || shown === "alerta") {
        violations.push(
          `generatorDisplayStatus: ${reason}: ${JSON.stringify(input)} -> "${shown}"`,
        );
      }
    }
    if (typeof isGeneratorConnected === "function" && isGeneratorConnected(input) === true) {
      violations.push(`isGeneratorConnected: ${reason}: ${JSON.stringify(input)} -> true`);
    }
  }
  return violations;
}
