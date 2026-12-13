// RCG-09 Fase 7: as 8 combinações (DSE/ComAp x POR PORTA/POR IP x com/sem rede) pelas telas
// reais, mais desconectado, telemetria antiga, falha de provisão e recuperação. Executa os
// modelos de verdade: cadastro (resposta da rede -> topologia), detalhe (bloco Rede) e ativação.
// A parte de API das mesmas 8 combinações está em backend/tests/rcg09_f7_combinations.py.
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { createRequire } from "node:module";
import path from "node:path";
import ts from "typescript";

const nodeRequire = createRequire(import.meta.url);
const SRC = path.resolve("frontend/src");
const cache = new Map();
function load(file) {
  if (cache.has(file)) return cache.get(file).exports;
  const module = { exports: {} };
  cache.set(file, module);
  const out = ts.transpileModule(readFileSync(file, "utf8"), {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
      jsx: ts.JsxEmit.ReactJSX,
    },
  }).outputText;
  const req = (name) => {
    let base;
    if (name.startsWith("@/")) base = path.join(SRC, name.slice(2));
    else if (name.startsWith(".")) base = path.resolve(path.dirname(file), name);
    else return nodeRequire(name);
    for (const candidate of [base + ".ts", base + ".tsx", path.join(base, "index.ts")]) {
      if (existsSync(candidate)) return load(candidate);
    }
    throw new Error(`não encontrado: ${name}`);
  };
  new Function("require", "module", "exports", out)(req, module, module.exports);
  return module.exports;
}
const gen = "features/generators/";
const detail = load(path.join(SRC, gen + "detail/generator-detail-model.ts"));
const activation = load(path.join(SRC, gen + "activation-progress.ts"));
const equipment = load(path.join(SRC, gen + "GeneratorEquipmentFields.tsx"));

const now = Math.floor(Date.now() / 1000);
const metrics = {
  mains_voltage_l1: 221,
  mains_voltage_l2: 222,
  mains_voltage_l3: 223,
  mains_frequency: 60.1,
  gen_voltage_l1: 0,
  gen_voltage_l2: 0,
  gen_voltage_l3: 0,
};
const base = {
  id: "gen-x",
  tag: "G-X",
  controller: "DSE 8610 MKII",
  controllerType: "DSE",
  site: "S",
  status: "online",
  mode: "AUTO",
  ip: "",
  battery: 24,
  frequency: null,
  rpm: 0,
  load: null,
  oilPressure: null,
  coolantTemp: null,
  fuelLevel: null,
  alternatorVoltage: null,
  maintenance: null,
  runHours: null,
  latency: null,
  alarms: 0,
  mcb: false,
  gcb: false,
  mains: { l1: 221, l2: 222, l3: 223, l12: null },
  gen: { l1: 0, l2: 0, l3: 0, l12: null },
  mainsFrequency: 60.1,
  metrics,
  availableMetrics: Object.keys(metrics),
  metricStates: Object.fromEntries(
    Object.keys(metrics).map((k) => [k, { state: "fresh", at: now }]),
  ),
  communicating: true,
  communication: "online",
  telemetrySource: "rapid_scada",
  lastTelemetryAt: now,
  dataAgeSeconds: 1,
};

// 1) cadastro: a resposta da rede vira topologia explícita; sem resposta, nada é salvo
assert.equal(equipment.powerTopologyFromMains("sim"), "mains_genset");
assert.equal(equipment.powerTopologyFromMains("nao"), "genset_only");
assert.ok(!equipment.powerTopologyFromMains(""), "sem resposta não pode virar topologia");
console.log("1) cadastro: SIM -> mains_genset, NÃO -> genset_only, sem resposta bloqueia: OK");

const SCENARIOS = {
  online: { telemetryStale: false },
  desconectado: { communicating: false, communication: "offline", status: "offline" },
  "telemetria antiga": { telemetryStale: true, dataAgeSeconds: 86400 },
};
const ACTIVATION = {
  online: "online",
  desconectado: "sem_comunicacao",
  "telemetria antiga": "sem_comunicacao",
};
let checked = 0;
for (const controllerType of ["DSE", "ComAp"]) {
  for (const [mode, conn] of [
    ["porta", { transport: "reverse_tcp", listenPort: 15701, ip: "" }],
    ["ip", { transport: "modbus_tcp_direct", listenPort: 502, ip: "10.8.7.41" }],
  ]) {
    for (const answer of ["sim", "nao"]) {
      const powerTopology = equipment.powerTopologyFromMains(answer);
      for (const [scenario, patch] of Object.entries(SCENARIOS)) {
        const key = `${controllerType}/${mode}/${answer}/${scenario}`;
        const g = { ...base, ...conn, controllerType, powerTopology, ...patch };
        const m = detail.buildGeneratorDetailModel(g);
        if (answer === "nao") {
          assert.equal(m.hasMainsSource, false, key);
          assert.equal(m.mainsElectrical, null, `${key}: sem rede não pode ter bloco Rede`);
        } else {
          assert.equal(m.hasMainsSource, true, key);
          assert.ok(m.mainsElectrical, `${key}: bloco Rede sumiu`);
          if (scenario === "online") assert.match(m.mainsElectrical.voltages, /221/, key);
          else
            assert.equal(
              m.mainsElectrical.voltages,
              "N/D",
              `${key}: valor sem medição válida (${m.mainsElectrical.voltages})`,
            );
        }
        const p = activation.activationProgress({
          saved: true,
          packRefusal: "",
          operation: "succeeded",
          channelsBound: 40,
          industrialStateConsistent: true,
          telemetry: {
            status: g.status,
            lastTelemetryAt: g.lastTelemetryAt,
            telemetryStale: g.telemetryStale,
            communicating: g.communicating,
            communication: g.communication,
            alarmActive: false,
          },
        });
        assert.equal(p.state, ACTIVATION[scenario], key);
        checked += 1;
      }
    }
  }
}
assert.equal(checked, 24);
console.log(
  "2) 8 combinações x (online, desconectado, telemetria antiga): bloco Rede só com rede, N/D sem medição válida, estado da ativação correto: OK",
);

// 3) falha de provisão e recuperação: a sequência real de estados, sem pular para Online
const step = (operation, channelsBound, telemetry) =>
  activation.activationProgress({
    saved: true,
    packRefusal: "",
    operation,
    channelsBound,
    industrialStateConsistent: true,
    telemetry,
  }).state;
const live = {
  status: "online",
  telemetryStale: false,
  lastTelemetryAt: now,
  communicating: true,
  communication: "online",
  alarmActive: false,
};
const sequence = [
  step("running", null, null),
  step("failed", null, null),
  step("running", null, null),
  step("succeeded", null, null),
  step("succeeded", 40, null),
  step("succeeded", 40, live),
];
assert.deepEqual(sequence, [
  "provisionando",
  "falha_configuracao",
  "provisionando",
  "provisionando",
  "aguardando_comunicacao",
  "online",
]);
assert.equal(
  step("failed", null, live),
  "falha_configuracao",
  "falha não vira Online por haver telemetria",
);
console.log("3) falha de provisão -> repetir -> canais -> 1ª amostra -> Online, sem atalho: OK");

// 4) edição: trocar a topologia muda o detalhe na hora; a conexão não influi
const edited = detail.buildGeneratorDetailModel({ ...base, powerTopology: "mains_genset" });
const editedOff = detail.buildGeneratorDetailModel({ ...base, powerTopology: "genset_only" });
assert.ok(edited.mainsElectrical && editedOff.mainsElectrical === null);
console.log("4) edição da topologia reflete no detalhe: OK");
console.log("RCG-09 Fase 7 matriz: OK");
