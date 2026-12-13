// FAB-0126: vocabulário único de estado, contagens e texto para o usuário
// (frontend/src/data/generators.ts, lógica real transpilada).
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import ts from "typescript";

const src = readFileSync("frontend/src/data/generators.ts", "utf8");
const { outputText } = ts.transpileModule(src, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});
const mod = { exports: {} };
vm.runInNewContext(outputText, { module: mod, exports: mod.exports, require: () => ({}) });
const { generatorState, generatorStateLabel, generatorStateReason, userMessage } = mod.exports;
const counts = (list) => JSON.parse(JSON.stringify(mod.exports.generatorStateCounts(list)));

// (8) quatro estados, um nome cada
const fleet = [
  { tag: "G-204", status: "online", enabled: true, communicating: true, communication: "online" },
  {
    tag: "G-191",
    status: "alerta",
    enabled: true,
    communicating: true,
    alarmState: { active: true, flags: [{ text: "Parada por alarme (Shutdown)" }], named: null },
  },
  { tag: "G-113", status: "online", enabled: true, telemetryStale: true, dataAgeSeconds: 276 },
  { tag: "G-152", status: "offline", enabled: true },
  { tag: "G-PARC", status: "alerta", enabled: true, communicating: false, lastError: "x" },
  { tag: "G-OLD", status: "nao_configurado", enabled: false },
  // Q01 rev 94 (R94-F1): desconhecido nunca vira estado positivo
  { tag: "G-NOCOMM", status: "alerta", enabled: true }, // backend sem `communicating`
  { tag: "G-NOBIND", status: "nao_configurado", enabled: true }, // ativo, sem vínculo de telemetria
  { tag: "G-WEIRD", status: "manutencao", enabled: true }, // status não reconhecido
];
assert.deepEqual(
  fleet.map((g) => generatorState(g)),
  [
    "online",
    "comunicando_alarme",
    "sem_comunicacao",
    "sem_comunicacao",
    "sem_comunicacao",
    "retirado",
    "nd",
    "nao_configurado",
    "nd",
  ],
);
assert.equal(generatorStateLabel.comunicando_alarme, "Comunicando com alarme");
assert.equal(generatorStateLabel.sem_comunicacao, "Sem comunicação");
assert.equal(generatorStateLabel.nd, "Estado N/D");
assert.equal(generatorStateLabel.nao_configurado, "Sem vínculo de telemetria");
// R94-F1: alerta sem `communicating` NÃO é "comunicando com alarme": não sabemos se responde
assert.equal(generatorState({ status: "alerta" }), "nd");
assert.equal(generatorState({ status: "alerta", communicating: null }), "nd");
// stale/offline continuam "Sem comunicação" mesmo sem `communicating`
assert.equal(generatorState({ status: "alerta", telemetryStale: true }), "sem_comunicacao");
// não configurado ≠ retirado; retirado = desativado no cadastro
assert.equal(generatorState({ status: "nao_configurado" }), "nao_configurado");
assert.equal(generatorState({ status: "online", enabled: false }), "retirado");
// R95-01 (Q01 rev 95): sinal negativo de comunicação PREVALECE sobre status=online; online só com
// status=online E communicating=true E não stale. Conflito nunca resolve para o lado positivo.
const R95_CASES = [
  [{ status: "online", communicating: false }, "sem_comunicacao"],
  [{ status: "online", communication: "offline" }, "sem_comunicacao"],
  [{ status: "online", communicating: true, communication: "offline" }, "sem_comunicacao"],
  [{ status: "online", communicating: true, communication: "degraded" }, "sem_comunicacao"],
  [{ status: "online", communicating: true, telemetryStale: true }, "sem_comunicacao"],
  [{ status: "alerta", communicating: true, communication: "offline" }, "sem_comunicacao"],
  [{ status: "online", communicating: true, communication: "nao_configurado" }, "nao_configurado"],
  [{ status: "online" }, "nd"], // snapshot de comunicação ausente: não comprovado
  [{ status: "online", communicating: null }, "nd"],
  [{ status: "online", communicating: true }, "online"],
  [{ status: "online", communicating: true, communication: "online" }, "online"],
];
for (const [input, expected] of R95_CASES) {
  assert.equal(generatorState(input), expected, JSON.stringify(input));
}
console.log(
  "1b) R95: communicating=false / communication=offline|degraded / stale prevalecem sobre status=online; sem prova = N/D; online só com communicating=true: OK",
);
console.log(
  "1) estados: Online / Comunicando com alarme (só com communicating=true) / Sem comunicação / Sem vínculo de telemetria / Retirado / Estado N/D (desconhecido nunca vira positivo): OK",
);

// (4) uma fonte só para as contagens
assert.deepEqual(counts(fleet), {
  total: 9,
  online: 1,
  comunicando_alarme: 1,
  sem_comunicacao: 3,
  aguardando_comunicacao: 0, // RCG-09 CR-05: estado próprio (nenhum nesta frota)
  nao_configurado: 1,
  retirado: 1,
  nd: 2,
});
const c = counts(fleet);
assert.equal(
  c.online +
    c.comunicando_alarme +
    c.sem_comunicacao +
    c.aguardando_comunicacao +
    c.nao_configurado +
    c.retirado +
    c.nd,
  c.total,
);
console.log("2) contagens: cada gerador em exatamente um estado, soma = total: OK");

// motivo junto do estado
assert.equal(generatorStateReason(fleet[1]), "Parada por alarme (Shutdown)");
// R94-F7: sem causa especulativa (nada de "modem offline")
assert.equal(generatorStateReason(fleet[2]), "Sem comunicação · última leitura há 5 min");
assert.equal(generatorStateReason(fleet[3]), "Sem comunicação");
assert.equal(generatorStateReason(fleet[5]), "Desativado no cadastro");
assert.equal(generatorStateReason(fleet[6]), "Comunicação com a controladora não informada");
assert.equal(generatorStateReason(fleet[7]), "Sem vínculo de telemetria");
assert.equal(generatorStateReason(fleet[0]), "");
assert.ok(!/modem/i.test(JSON.stringify(fleet.map((g) => generatorStateReason(g)))));
console.log(
  "3) motivo: alarme decodificado, sem comunicação com idade da leitura (sem causa inventada), retirado, N/D: OK",
);

// (5) mensagens técnicas -> texto do operador (lista do FAB-0125 C6)
const cases = [
  ["Sessão do device Rapid não está Normal", "Sem comunicação com o gerador"],
  ["COMM_LOSS", "Sem comunicação com o gerador"],
  [
    "Amostra do motor de telemetria expirada (276s); valores em cache não comprovam leitura atual",
    "Última leitura há 5 min — dados podem estar desatualizados",
  ],
  [
    "Controlador reporta estado de alerta; causa nativa ainda não homologada",
    "Controlador em alarme — verificar no local",
  ],
  [
    "Telemetria expirada · última leitura não é atual",
    "Última leitura não é atual — dados podem estar desatualizados",
  ],
  ["derived.communication", "Comunicação"],
  ["Mensagem já legível", "Mensagem já legível"],
  ["", ""],
];
for (const [input, expected] of cases) assert.equal(userMessage(input), expected, input);
console.log(
  "4) mensagens técnicas viram texto do operador (COMM_LOSS, sessão Rapid, amostra expirada, causa nativa, derived.communication): OK",
);
console.log("FAB-0126 estado/contagem/texto: OK");

// R94-F3 (Q01 rev 94, P0): comando só com comunicação COMPROVADA (mesma regra no card e no detalhe)
{
  const { commandAvailability } = mod.exports;
  const plain = (g) => JSON.parse(JSON.stringify(commandAvailability(g)));
  // caso reproduzido pelo Q01: alerta, communicating=false, telemetria não stale
  assert.deepEqual(plain({ status: "alerta", communicating: false, telemetryStale: false }), {
    available: false,
    reason: "Indisponível: gerador sem comunicação",
  });
  assert.equal(commandAvailability({ status: "alerta" }).available, false); // comunicação não informada
  assert.equal(
    commandAvailability({ status: "alerta" }).reason,
    "Indisponível: comunicação com o gerador não comprovada",
  );
  assert.equal(commandAvailability({ status: "online", telemetryStale: true }).available, false);
  assert.equal(commandAvailability({ status: "offline" }).available, false);
  assert.equal(commandAvailability({ status: "nao_configurado" }).available, false);
  assert.equal(commandAvailability({ status: "online", enabled: false }).available, false);
  assert.equal(commandAvailability({ status: "manutencao" }).available, false);
  assert.deepEqual(plain({ status: "online", communicating: true }), {
    available: true,
    reason: "",
  });
  // R95-01: conflito com status=online bloqueia o comando
  assert.deepEqual(plain({ status: "online", communicating: false }), {
    available: false,
    reason: "Indisponível: gerador sem comunicação",
  });
  assert.deepEqual(plain({ status: "online", communication: "offline" }), {
    available: false,
    reason: "Indisponível: gerador sem comunicação",
  });
  assert.equal(commandAvailability({ status: "online" }).available, false); // não comprovado
  assert.deepEqual(plain({ status: "alerta", communicating: true }), {
    available: true,
    reason: "",
  });
  console.log(
    "5) comandos: disponíveis só com comunicação comprovada (online / comunicando com alarme); sem comunicação, N/D, sem vínculo e retirado bloqueiam com motivo: OK",
  );
}

// R95-01 (M01): generatorDisplayStatus/isGenerator* (usados por ~20 telas) seguem a mesma regra
{
  const { generatorDisplayStatus, isGeneratorOnline, isGeneratorAlert, isGeneratorConnected } =
    mod.exports;
  const cases = [
    [{ status: "online", communicating: false }, "offline"],
    [{ status: "online", communication: "offline" }, "offline"],
    [{ status: "online", communicating: true, communication: "degraded" }, "offline"],
    [{ status: "alerta", communicating: false }, "offline"],
    [{ status: "online", communicating: true, telemetryStale: true }, "stale"],
    [{ status: "online" }, "offline"], // snapshot ausente = sem comunicação
    [{ status: "alerta" }, "offline"],
    [
      { status: "online", communicating: true, communication: "nao_configurado" },
      "nao_configurado",
    ],
    [{ status: "online", communicating: true }, "online"],
    [{ status: "alerta", communicating: true }, "alerta"],
  ];
  for (const [input, expected] of cases) {
    assert.equal(generatorDisplayStatus(input), expected, JSON.stringify(input));
  }
  for (const conflict of [
    { status: "online", communicating: false },
    { status: "online", communication: "offline" },
    { status: "online" },
  ]) {
    assert.equal(isGeneratorOnline(conflict), false, JSON.stringify(conflict));
    assert.equal(isGeneratorConnected(conflict), false, JSON.stringify(conflict));
  }
  assert.equal(isGeneratorAlert({ status: "alerta", communicating: false }), false);
  assert.equal(isGeneratorOnline({ status: "online", communicating: true }), true);
  assert.equal(isGeneratorConnected({ status: "alerta", communicating: true }), true);
  console.log(
    "6) R95: generatorDisplayStatus/isGeneratorOnline/Connected — conflito com status online = offline, sem prova = sem comunicação: OK",
  );
}
