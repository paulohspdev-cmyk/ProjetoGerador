// RCG-09: cadastro simples do gerador. Contratos verificados no código-fonte do formulário.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const read = (p) => readFileSync(`frontend/src/features/generators/${p}`, "utf8");
const register = read("RegisterGeneratorButton.tsx");
const connection = read("GeneratorConnectionFields.tsx");

// CR-01: o número do Rapid Device é do provisionamento. O cadastro não pede nem envia.
assert.ok(!/rapidDeviceNum/.test(register), "RegisterGeneratorButton ainda envia rapidDeviceNum");
assert.ok(
  !/rapidDeviceNum/i.test(connection),
  "GeneratorConnectionFields ainda pede rapidDeviceNum",
);
assert.ok(
  !connection.includes("Identificador de telemetria"),
  "campo 'Identificador de telemetria' ainda no cadastro",
);
console.log("1) CR-01: cadastro não pede nem envia o número do Rapid Device: OK");
console.log("RCG-09 cadastro: OK");
