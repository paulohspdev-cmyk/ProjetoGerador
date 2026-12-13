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
// CR-02: provisionar não depende do navegador ficar no modal, e há recuperação fora dele.
assert.match(
  register,
  /provisionOperation\?\.operationId[\s\S]{0,200}lifecycle\.follow\(/,
  "o cadastro não acompanha a operação que o backend enfileirou",
);
const editDialog = read("GeneratorEditDialog.tsx");
assert.match(editDialog, /<ProvisionRecoveryPanel\b/, "edição sem ação de provisionar");
let panel = "";
try {
  panel = read("ProvisionRecoveryPanel.tsx");
} catch {
  assert.fail("ProvisionRecoveryPanel.tsx ausente");
}
assert.match(panel, /lifecycle\.get\(/, "painel não consulta o estado de provisão");
assert.match(panel, /lifecycle\.provision\(/, "painel sem ação de provisionar");
assert.match(panel, /provisionRefusal/, "painel ignora a recusa do Controller Pack");
assert.match(panel, /industrialStateConsistent === false/, "painel ignora estado inconsistente");
assert.match(panel, /type="button"/, "botão dentro do formulário precisa ser type=button");
console.log(
  "2) CR-02: cadastro segue a operação do backend; edição oferece provisionar/tentar de novo: OK",
);
console.log("RCG-09 cadastro: OK");
