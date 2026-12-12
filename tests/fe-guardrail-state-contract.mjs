// R94-F0 (Q01 rev 94): o guardrail de estado rejeita "desconhecido vira positivo".
// Usa fixtures mínimas no formato de data/generators.ts (versão errada x versão correta).
import assert from "node:assert/strict";
import { generatorStateContractViolations } from "../scripts/validation/generator-state-contract.mjs";

const wrong = `
type S = { status: string; enabled?: boolean; telemetryStale?: boolean; communicating?: boolean | null };
export function generatorState(g: S) {
  if (g.enabled === false || g.status === "nao_configurado") return "retirado";
  if (g.telemetryStale || g.status === "offline") return "sem_comunicacao";
  if (g.status === "online") return "online";
  return g.communicating === false ? "sem_comunicacao" : "comunicando_alarme";
}`;
// helper de 2a161a6f (passava no contrato R94; reprovado no R95-01)
const r94 = `
type S = { status: string; enabled?: boolean; telemetryStale?: boolean; communicating?: boolean | null };
export function generatorState(g: S) {
  if (g.enabled === false) return "retirado";
  if (g.status === "nao_configurado") return "nao_configurado";
  if (g.telemetryStale || g.status === "offline") return "sem_comunicacao";
  if (g.status === "online") return "online";
  if (g.status === "alerta") {
    if (g.communicating === true) return "comunicando_alarme";
    if (g.communicating === false) return "sem_comunicacao";
    return "nd";
  }
  return "nd";
}`;
const right = `
type S = {
  status: string; enabled?: boolean; telemetryStale?: boolean;
  communicating?: boolean | null; communication?: string | null;
};
export function generatorState(g: S) {
  if (g.enabled === false) return "retirado";
  if (g.status === "nao_configurado" || g.communication === "nao_configurado") return "nao_configurado";
  if (g.telemetryStale || g.status === "offline" || g.communicating === false ||
      g.communication === "offline" || g.communication === "degraded") return "sem_comunicacao";
  if (g.communicating !== true) return "nd";
  if (g.status === "online") return "online";
  if (g.status === "alerta") return "comunicando_alarme";
  return "nd";
}`;

const bad = generatorStateContractViolations(wrong);
assert.ok(
  bad.some((v) => v.startsWith("alerta sem `communicating` deve ser N/D")),
  bad.join("\n"),
);
assert.ok(
  bad.some((v) => v.startsWith("não configurado não é retirado")),
  bad.join("\n"),
);
assert.ok(
  bad.some((v) => v.startsWith("status não reconhecido")),
  bad.join("\n"),
);
const r94bad = generatorStateContractViolations(r94);
assert.ok(
  r94bad.some((v) => v.startsWith("online com communicating=false")),
  r94bad.join("\n"),
);
assert.ok(
  r94bad.some((v) => v.startsWith("online com communication=offline")),
  r94bad.join("\n"),
);
console.log(
  `1b) helper de 2a161a6f (R95-01: online com comunicação negada) rejeitado: ${r94bad.length} violações: OK`,
);
console.log(`1) versão do F1 reprovada (6b6f53a3) rejeitada: ${bad.length} violações: OK`);

assert.deepEqual(generatorStateContractViolations(right), []);

// R95-01 (M01): generatorDisplayStatus legado (só olhava stale) é rejeitado
const legacyDisplay = `${right}
export function generatorDisplayStatus(g: { status: string; telemetryStale?: boolean }) {
  if (g.status === "nao_configurado") return "nao_configurado";
  if (g.telemetryStale) return "stale";
  return g.status;
}
export function isGeneratorConnected(g: { status: string; telemetryStale?: boolean }) {
  const s = generatorDisplayStatus(g);
  return s === "online" || s === "alerta";
}`;
const legacyBad = generatorStateContractViolations(legacyDisplay);
assert.ok(
  legacyBad.some((v) => v.startsWith("generatorDisplayStatus: online com communicating=false")),
  legacyBad.join("\n"),
);
assert.ok(
  legacyBad.some((v) => v.startsWith("isGeneratorConnected: online com communication=offline")),
  legacyBad.join("\n"),
);
const fixedDisplay = `${right}
export function generatorDisplayStatus(g: { status: string; telemetryStale?: boolean; communicating?: boolean | null; communication?: string | null }) {
  if (g.status === "nao_configurado" || g.communication === "nao_configurado") return "nao_configurado";
  if (g.telemetryStale) return "stale";
  if (g.status === "offline" || g.communicating !== true || g.communication === "offline" || g.communication === "degraded") return "offline";
  return g.status;
}
export function isGeneratorConnected(g: { status: string; communicating?: boolean | null; communication?: string | null; telemetryStale?: boolean }) {
  const s = generatorDisplayStatus(g);
  return s === "online" || s === "alerta";
}`;
assert.deepEqual(generatorStateContractViolations(fixedDisplay), []);
console.log(
  `2b) generatorDisplayStatus/isGeneratorConnected legados rejeitados (${legacyBad.length} violações); corrigidos aceitos: OK`,
);
console.log("2) versão corrigida (desconhecido = N/D) aceita: OK");

assert.deepEqual(generatorStateContractViolations("export const x = 1;"), [
  "generatorState ausente",
]);
console.log("R94-F0 contrato executável de estado: OK");
