// R94-F2 (Q01 rev 94): pílula e KPIs não propagam desconhecido como alarme nem como retirado.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const pill = readFileSync("frontend/src/features/generators/StatusPill.tsx", "utf8");
assert.match(pill, /nd: "ESTADO N\/D"/);
assert.match(pill, /nao_configurado: "SEM VÍNCULO"/);
// N/D e sem vínculo em estilo neutro (sem cor operacional forte)
for (const key of ["nd", "nao_configurado"]) {
  const style = pill.match(new RegExp(`\\n  ${key}: "([^"]+)"`, "g"))?.at(-1) ?? "";
  assert.ok(/bg-muted text-muted-foreground border-border/.test(style), `${key}: ${style}`);
}
assert.match(pill, /communicating\?: boolean \| null \| undefined/);
console.log("1) pílula: 'ESTADO N/D' e 'SEM VÍNCULO' em estilo neutro: OK");

const kpi = readFileSync("frontend/src/features/generators/KpiStrip.tsx", "utf8");
assert.match(kpi, /value: counts\.retirado \+ counts\.nao_configurado \+ counts\.nd/);
assert.ok(!/modem/i.test(kpi), "KPI sem causa especulativa");
// FAB-0145: Online inclui quem comunica com alarme; o cartão de alarme detalha esse subconjunto.
// Logo: online + sem comunicação + neutro = total.
assert.match(kpi, /const online = counts\.online \+ counts\.comunicando_alarme;/);
assert.match(kpi, /value: online,\s+sub: pct\(online\),/);
const used = ["comunicando_alarme", "sem_comunicacao"].map(
  (k) => (kpi.match(new RegExp(`value: counts\\.${k}\\b`, "g")) ?? []).length,
);
assert.deepEqual(used, [1, 1]);
assert.match(kpi, /sub: "Incluídos em Online"/);
console.log(
  "2) KPIs: desconhecido/sem vínculo num cartão neutro discriminado; soma = total; sem 'modem': OK",
);
console.log("R94-F2 pílula/KPIs: OK");

// R94-F3 (detalhe): canAction/blockReason da tela de detalhe usam a regra única
{
  const screen = readFileSync("frontend/src/features/generators/GeneratorDetailScreen.tsx", "utf8");
  assert.match(screen, /const availability = commandAvailability\(gen\);/);
  assert.match(
    screen,
    /can\("operate"\) && availability\.available && gen\.capabilities\?\.\[action\] === true/,
  );
  assert.match(screen, /if \(!availability\.available\) return `\$\{availability\.reason\}\.`;/);
  assert.ok(!/operationallyReachable/.test(screen), "gate paralelo sem prova de comunicação");
  console.log(
    "3) detalhe: comando e motivo pela regra única (alerta sem comunicação bloqueia, também no handler): OK",
  );
}

// R95-01: pílula recebe os sinais de comunicação (conflito com status online -> sem comunicação)
{
  const pillSrc = readFileSync("frontend/src/features/generators/StatusPill.tsx", "utf8");
  assert.match(
    pillSrc,
    /generatorState\(\{ status, telemetryStale, communicating, communication, enabled \}\)/,
  );
  console.log(
    "4) R95: pílula repassa communicating/communication à regra única (online com comunicação negada = SEM COMUNICAÇÃO): OK",
  );
}

// R95-01 (Q01 rev 95): os 2 casos de conflito, pela regra real usada por esta tela
{
  const { default: ts } = await import("typescript");
  const { default: vm } = await import("node:vm");
  const helperSrc = readFileSync("frontend/src/data/generators.ts", "utf8");
  const { outputText } = ts.transpileModule(helperSrc, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  });
  const helper = { exports: {} };
  vm.runInNewContext(outputText, { module: helper, exports: helper.exports, require: () => ({}) });
  for (const conflict of [
    { status: "online", communicating: false, telemetryStale: false },
    { status: "online", communication: "offline", telemetryStale: false },
  ]) {
    const got = helper.exports.commandAvailability(conflict);
    assert.equal(got.available, false, JSON.stringify(conflict));
    assert.equal(got.reason, "Indisponível: gerador sem comunicação");
    assert.equal(helper.exports.generatorState(conflict), "sem_comunicacao");
  }
  const screenSrc = readFileSync(
    "frontend/src/features/generators/GeneratorDetailScreen.tsx",
    "utf8",
  );
  // a tela entrega o objeto completo do gerador (com communicating/communication) à regra
  assert.match(screenSrc, /const availability = commandAvailability\(gen\);/);
  console.log(
    "R95) tela de detalhe: online+communicating=false e online+communication=offline = sem comunicação, comando bloqueado: OK",
  );
}

// R95-01 (M01, varredura): leituras diretas de status nos helpers compartilhados
{
  const { default: ts } = await import("typescript");
  const { default: vm } = await import("node:vm");
  const load = (path, deps = {}) => {
    const { outputText } = ts.transpileModule(readFileSync(path, "utf8"), {
      compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
    });
    const m = { exports: {} };
    vm.runInNewContext(outputText, {
      module: m,
      exports: m.exports,
      require: (name) => deps[name] ?? {},
    });
    return m.exports;
  };
  const semantics = load("frontend/src/data/generators.ts");
  const alarm = load("frontend/src/features/generators/dse-alarm-display.ts", {
    "@/data/generators": semantics,
  });
  assert.equal(
    alarm.isCommunicatingWithAlarm({
      id: "g",
      status: "alerta",
      communicating: true,
      communication: "offline",
    }),
    false,
  );
  assert.equal(
    alarm.isCommunicatingWithAlarm({ id: "g", status: "alerta", communicating: true }),
    true,
  );
  console.log("5) R95: isCommunicatingWithAlarm respeita communication offline (regra única): OK");
}
