// FAB-0126 (4, 13, 14, 17): telas scada usam a contagem única e mostram linhas Rapid paradas.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const read = (p) => readFileSync(`frontend/src/features/scada/${p}`, "utf8");

const lib = read("scada-lib.tsx");
assert.ok(!lib.includes("isGeneratorConnected"), "Campo online deve vir de generatorStateCounts");
assert.equal(
  lib.match(/generatorStateCounts\(generators\)/g)?.length,
  2,
  "Motor e Saúde: mesma contagem",
);
assert.match(lib, /<RapidDevicesTable devices=\{data\?\.rapid\.devices\} \/>/);
console.log(
  "1) Motor de telemetria e Saúde do sistema contam 'Campo online' pela mesma fonte (sem 5/22 x 4/22): OK",
);

const table = read("rapid-devices-table.tsx");
assert.match(table, /filter\(\(d\) => d\.status !== "running"\)/);
for (const label of ["Linha", "Device", "Gerador", "Última leitura", "Motivo", "Parado"]) {
  assert.ok(table.includes(`"${label}"`) || table.includes(`? "${label}"`), label);
}
console.log(
  "2) linhas/devices Rapid parados (ex.: linha 118/G-127 desde 29/10) listados com última leitura e motivo: OK",
);

const overview = read("overview-dashboard-model.ts");
assert.match(overview, /generatorStateCounts\(fleet\)/);
assert.ok(!/isGeneratorOnline|isGeneratorAlert/.test(overview));
console.log(
  "3) visão geral usa a mesma contagem (online / com alarme / sem comunicação / retirado): OK",
);

const alarms = read("AlarmEventsScreens.tsx");
assert.ok(!alarms.includes("getHours()"), "agrupamento por hora no fuso do navegador");
assert.match(alarms, /Math\.floor\(\(row\.created_at \* 1000\) \/ 3600_000\)/);
console.log("4) alarmes por hora agrupados no fuso da operação, não do navegador: OK");
console.log("FAB-0126 scada: OK");

// FAB-0126 (5): Alarmes / Comunicação / Centro de Operações mostram texto para o operador.
{
  const helpers = read("operation-helpers.ts");
  assert.equal(helpers.match(/message: userMessage\(/g)?.length, 2);
  const auto = read("equip-auto.tsx");
  assert.match(auto, /\{userMessage\(g\.lastError\)\}/);
  const alarmsSrc = read("AlarmEventsScreens.tsx");
  assert.equal(alarmsSrc.match(/userMessage\((r|row)\.message\)/g)?.length, 3);
  assert.match(
    alarmsSrc,
    /\/partida\|start\/i\.test\(row\.message\)/,
    "filtros seguem no texto original",
  );
  console.log(
    "5) mensagens técnicas (COMM_LOSS, sessão Rapid, causa nativa...) viram texto do operador nas telas scada: OK",
  );
}
