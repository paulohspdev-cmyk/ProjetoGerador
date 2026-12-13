// RCG-09 Fase 4: detalhe do gerador sem concessionária (genset_only) não mostra medição de rede
// (fases, bloco "Rede", frequência da rede, tensão tirada da rede), mesmo que a controladora leia
// tensão no borne da rede. Com rede, a leitura real aparece. Executa o modelo de verdade.
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import path from "node:path";
import ts from "typescript";

const SRC = path.resolve("frontend/src");
const cache = new Map();
function load(file) {
  if (cache.has(file)) return cache.get(file).exports;
  const module = { exports: {} };
  cache.set(file, module);
  const out = ts.transpileModule(readFileSync(file, "utf8"), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  }).outputText;
  const req = (name) => {
    let base;
    if (name.startsWith("@/")) base = path.join(SRC, name.slice(2));
    else if (name.startsWith(".")) base = path.resolve(path.dirname(file), name);
    else throw new Error(`dependência externa inesperada: ${name} (${file})`);
    for (const candidate of [base + ".ts", base + ".tsx", path.join(base, "index.ts")]) {
      if (existsSync(candidate)) return load(candidate);
    }
    throw new Error(`não encontrado: ${name}`);
  };
  new Function("require", "module", "exports", out)(req, module, module.exports);
  return module.exports;
}
const model = load(path.join(SRC, "features/generators/detail/generator-detail-model.ts"));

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
const build = (powerTopology) => model.buildGeneratorDetailModel({ ...base, powerTopology });
const labels = (m) => m.parameters.map((p) => p.label);
const titles = (m) => m.phaseCharts.map((c) => c.title);

const withMains = build("mains_genset");
assert.equal(withMains.hasMainsSource, true);
assert.ok(titles(withMains).includes("Fases da concessionária"), JSON.stringify(titles(withMains)));
assert.ok(labels(withMains).includes("Frequência da rede"), JSON.stringify(labels(withMains)));
assert.ok(withMains.mainsElectrical, "bloco Rede com leitura real");
console.log("1) com concessionária: fases, bloco Rede e frequência da rede com a leitura real: OK");

for (const topology of ["genset_only"]) {
  const m = build(topology);
  assert.equal(m.hasMainsSource, false);
  assert.ok(!titles(m).includes("Fases da concessionária"), JSON.stringify(titles(m)));
  assert.ok(!labels(m).some((l) => /rede|MCB/i.test(l)), JSON.stringify(labels(m)));
  assert.equal(m.mainsElectrical, null, "bloco Rede sem concessionária");
  const tension = m.parameters.find((p) => p.label === "Tensão");
  assert.ok(!tension || !/22[123]/.test(tension.value), `tensão veio da rede: ${tension?.value}`);
}
console.log("2) sem concessionária: nenhuma medição de rede, mesmo com leitura no borne: OK");

const unknown = build(undefined);
assert.equal(unknown.hasMainsSource, true);
assert.ok(titles(unknown).includes("Fases da concessionária"));
console.log("3) topologia desconhecida segue a leitura real (nada é escondido nem inventado): OK");
// 4) Q01 rev 120: topologia desconhecida/legada SEM leitura fresca mantém o bloco Rede com N/D
//    (só genset_only explícito tira a rede); leitura antiga não vira valor
const noReading = { ...base, metrics: {}, availableMetrics: [], metricStates: {} };
const staleReading = { ...base, telemetryStale: true, dataAgeSeconds: 86400 };
for (const [name, source] of [
  ["sem leitura", noReading],
  ["leitura antiga", staleReading],
]) {
  for (const topology of [undefined, "unknown"]) {
    const m = model.buildGeneratorDetailModel({ ...source, powerTopology: topology });
    assert.equal(m.hasMainsSource, true, `${name}/${topology}`);
    assert.ok(m.mainsElectrical, `${name}/${topology}: bloco Rede sumiu`);
    assert.equal(m.mainsElectrical.title, "Rede");
    for (const key of ["voltages", "currents", "frequency", "power"]) {
      assert.equal(
        m.mainsElectrical[key],
        "N/D",
        `${name}/${topology}: ${key}=${m.mainsElectrical[key]}`,
      );
    }
  }
  const off = model.buildGeneratorDetailModel({ ...source, powerTopology: "genset_only" });
  assert.equal(off.mainsElectrical, null, `${name}: genset_only explícito tira o bloco`);
}
console.log(
  "4) desconhecido/legado sem leitura fresca (ou com leitura antiga): bloco Rede com N/D; só genset_only tira: OK",
);
console.log("RCG-09 Fase 4 detalhe: OK");
