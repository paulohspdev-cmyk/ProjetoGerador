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
const right = `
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
console.log(`1) versão do F1 reprovada (6b6f53a3) rejeitada: ${bad.length} violações: OK`);

assert.deepEqual(generatorStateContractViolations(right), []);
console.log("2) versão corrigida (desconhecido = N/D) aceita: OK");

assert.deepEqual(generatorStateContractViolations("export const x = 1;"), [
  "generatorState ausente",
]);
console.log("R94-F0 contrato executável de estado: OK");
