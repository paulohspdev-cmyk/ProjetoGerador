// RCG-09: cadastro simples do gerador. Contratos verificados no código-fonte do formulário.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import ts from "typescript";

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
// Fase 2 + CR-03: só "POR PORTA" e "POR IP", filtradas pelo Controller Pack; executa
// allowedConnectionOptions real (GeneratorConnectionFields.tsx transpilado).
const fieldsMod = { exports: {} };
vm.runInNewContext(
  ts.transpileModule(connection, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
      jsx: ts.JsxEmit.ReactJSX,
    },
  }).outputText,
  { module: fieldsMod, exports: fieldsMod.exports, require: () => ({}) },
);
const ids = (list) => JSON.parse(JSON.stringify(list.map((option) => option.id)));
assert.deepEqual(ids(fieldsMod.exports.connectionOptions), ["reverse_tcp", "modbus_tcp_direct"]);
assert.deepEqual(ids(fieldsMod.exports.connectionOptions.map((o) => ({ id: o.title }))), [
  "POR PORTA",
  "POR IP",
]);
const allowed = (t) => ids(fieldsMod.exports.allowedConnectionOptions(t));
assert.deepEqual(allowed(undefined), ["reverse_tcp", "modbus_tcp_direct"]);
assert.deepEqual(allowed(["modbus_tcp_direct"]), ["modbus_tcp_direct"]); // InteliLite 4 AMF 25
assert.deepEqual(allowed(["reverse_tcp", "rtu_over_tcp", "modbus_rtu_serial"]), ["reverse_tcp"]); // IG-NT
assert.deepEqual(allowed(["rtu_over_tcp", "modbus_rtu_serial"]), []);
assert.ok(
  !/id: "(rtu_over_tcp|modbus_rtu_serial)"|title: "(Gateway Ethernet|Serial local)"/.test(
    connection,
  ),
  "gateway/serial ainda oferecidos no formulário de cadastro",
);
assert.ok(
  !/baudRate|setTransportConfig|isSerial/.test(register),
  "código serial morto no cadastro",
);
assert.match(register, /allowedTransports=\{selectedController\?\.transports\}/);
// POR IP: modem opcional; POR PORTA: obrigatório. Unit ID fora das opções avançadas.
assert.match(connection, /required=\{byPort\}/, "modem deve ser obrigatório só POR PORTA");
assert.ok(
  connection.indexOf("Endereço Modbus (Unit ID)") < connection.indexOf("{props.advanced && ("),
  "Unit ID precisa ficar visível, fora das opções avançadas",
);
console.log(
  "3) Fase 2: POR PORTA / POR IP, filtradas pelo pack; modem opcional POR IP; Unit ID visível: OK",
);
const editFields = read("GeneratorEditDialog.tsx");
assert.match(
  editFields,
  /normalizedTransport\(generator\) === "rtu_over_tcp" && \(/,
  "edição: gateway só para cadastro antigo",
);
assert.match(
  editFields,
  /normalizedTransport\(generator\) === "modbus_rtu_serial" && \(/,
  "edição: serial só para cadastro antigo",
);
console.log("4) edição: POR PORTA / POR IP; gateway/serial só no cadastro antigo: OK");
// Fase 3: "Possui rede elétrica da concessionária?" é escolha explícita (sem padrão) e grava
// powerTopology (SIM = mains_genset, NÃO = genset_only); legado "auto" continua na edição.
const equipment = read("GeneratorEquipmentFields.tsx");
const eqMod = { exports: {} };
vm.runInNewContext(
  ts.transpileModule(equipment, {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
      jsx: ts.JsxEmit.ReactJSX,
    },
  }).outputText,
  { module: eqMod, exports: eqMod.exports, require: () => ({}) },
);
assert.equal(eqMod.exports.powerTopologyFromMains("sim"), "mains_genset");
assert.equal(eqMod.exports.powerTopologyFromMains("nao"), "genset_only");
assert.equal(eqMod.exports.powerTopologyFromMains(""), undefined);
assert.match(equipment, /Possui rede elétrica da concessionária\?/);
assert.match(register, /useState<MainsAnswer>\(""\)/, "a pergunta não pode ter resposta padrão");
assert.match(register, /canContinueStep1 = Boolean\(.*&& mains\);/, "passo 1 exige a resposta");
assert.match(register, /powerTopology,\n/, "cadastro não envia powerTopology");
const dialog = read("GeneratorEditDialog.tsx");
assert.match(dialog, /powerTopologySource !== "configured"/, "edição ignora o legado automático");
assert.match(dialog, /configuredMains\(generator\) === "" && \(/, "edição sem opção legada");
console.log(
  "5) Fase 3: pergunta da rede explícita no cadastro; SIM/NÃO -> powerTopology; legado auto na edição: OK",
);
console.log("RCG-09 cadastro: OK");
