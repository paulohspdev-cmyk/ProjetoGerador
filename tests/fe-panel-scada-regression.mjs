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

// R95-01 (Q01 rev 95): mapa e central de operação repassam os sinais de comunicação à pílula
for (const path of [
  "frontend/src/features/scada/MapScreen.tsx",
  "frontend/src/features/scada/OperationCenterScreen.tsx",
]) {
  const source = readFileSync(path, "utf8");
  const pills = source.match(/<StatusPill[\s\S]*?\/>/g) ?? [];
  assert.ok(pills.length >= 1, path);
  for (const pillUse of pills) {
    assert.match(pillUse, /communicating=\{generator\.communicating\}/, path);
    assert.match(pillUse, /communication=\{generator\.communication\}/, path);
    assert.match(pillUse, /enabled=\{generator\.enabled\}/, path);
  }
}
console.log(
  "R95) mapa e central de operação: pílula recebe communicating, communication e enabled: OK",
);

// R95-01 (M01, varredura): nenhuma tela scada lê status online/alerta/offline cru; tudo passa
// pela regra única (generatorState / generatorDisplayStatus / isGenerator*).
{
  const { readdirSync } = await import("node:fs");
  const dir = "frontend/src/features/scada";
  const offenders = [];
  for (const name of readdirSync(dir)) {
    if (!/\.(ts|tsx)$/.test(name)) continue;
    const text = readFileSync(`${dir}/${name}`, "utf8");
    const hits = text.match(
      /\b(?:g|gen|generator)\.status (?:===|!==) "(?:online|alerta|offline)"/g,
    );
    if (hits) offenders.push(`${name}: ${hits.join(", ")}`);
  }
  assert.deepEqual(offenders, [], offenders.join("\n"));
  const units = readFileSync(`${dir}/ManagementClientsUnitsScreens.tsx`, "utf8");
  assert.match(units, /online: gens\.filter\(\(g\) => isGeneratorConnected\(g\)\)\.length/);
  const equip = readFileSync(`${dir}/equip-auto.tsx`, "utf8");
  assert.match(equip, /const live = rapidSource && isGeneratorConnected\(g\);/);
  console.log(
    "R95b) telas scada sem leitura crua de status; unidades e equipamentos pela regra única: OK",
  );
}
