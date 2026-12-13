// RCG-09 Fase 6: ativação automática acompanhada em 7 passos, com os 7 estados da missão.
// Estado só com prova; salvar o cadastro nunca é comunicação; repetir não duplica.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";
import ts from "typescript";

const require = createRequire(import.meta.url);

function load(path, deps = {}) {
  const out = ts.transpileModule(readFileSync(path, "utf8"), {
    compilerOptions: {
      module: ts.ModuleKind.CommonJS,
      target: ts.ScriptTarget.ES2022,
      jsx: ts.JsxEmit.ReactJSX,
    },
  }).outputText;
  const module = { exports: {} };
  new Function("require", "module", "exports", out)(
    (name) => {
      if (name in deps) return deps[name];
      throw new Error(`dependência inesperada: ${name}`);
    },
    module,
    module.exports,
  );
  return module.exports;
}
const root = "frontend/src/features/generators/";
const generatorsData = load("frontend/src/data/generators.ts");
const m = load(root + "activation-progress.ts", { "@/data/generators": generatorsData });

const now = 1_700_000_000;
const live = {
  status: "online",
  lastTelemetryAt: now,
  telemetryStale: false,
  communicating: true,
  communication: "online",
  alarmActive: false,
};
const base = {
  saved: true,
  packRefusal: "",
  operation: "succeeded",
  channelsBound: 42,
  industrialStateConsistent: true,
  telemetry: live,
};
const run = (patch) => m.activationProgress({ ...base, ...patch });
const statuses = (p) => p.steps.map((s) => s.status).join(",");

assert.deepEqual(
  [...m.ACTIVATION_STEPS],
  [
    "Cadastro",
    "Validação do Controller Pack",
    "Configuração de comunicação",
    "Provisionamento Rapid SCADA",
    "Vínculo dos canais",
    "Primeira telemetria válida",
    "Confirmação de comunicação",
  ],
);
assert.deepEqual(Object.values(m.ACTIVATION_STATE_LABEL).sort(), [
  "Aguardando comunicação",
  "Cadastrado",
  "Comunicando com alarme",
  "Falha de configuração",
  "Online",
  "Provisionando",
  "Sem comunicação",
]);
console.log("1) os 7 passos e os 7 estados da missão: OK");

// salvar não é comunicação
const savedOnly = m.activationProgress({
  saved: true,
  packRefusal: null,
  operation: "idle",
  channelsBound: null,
  telemetry: null,
});
assert.equal(savedOnly.state, "provisionando");
assert.equal(statuses(savedOnly), "done,active,pending,pending,pending,pending,pending");
assert.equal(m.activationProgress({ ...base, saved: false }).state, null);
for (const op of ["idle", "running"]) {
  const p = run({ operation: op, channelsBound: null, telemetry: live });
  assert.notEqual(p.state, "online", `operação ${op} com telemetria não pode ser online`);
}
console.log(
  "2) só salvo: Provisionando, passo 7 pendente; nunca Online sem provisão concluída: OK",
);

const cases = [
  [
    { packRefusal: "Controller Pack em laboratório", operation: "idle" },
    "cadastrado",
    "done,failed,pending,pending,pending,pending,pending",
  ],
  [
    { operation: "running", channelsBound: null, telemetry: null },
    "provisionando",
    "done,done,done,active,pending,pending,pending",
  ],
  [
    { operation: "failed", channelsBound: null, telemetry: null },
    "falha_configuracao",
    "done,done,done,failed,pending,pending,pending",
  ],
  [
    { industrialStateConsistent: false },
    "falha_configuracao",
    "done,done,done,failed,pending,pending,pending",
  ],
  [
    { channelsBound: null, telemetry: null },
    "provisionando",
    "done,done,done,done,active,pending,pending",
  ],
  [{ channelsBound: 0 }, "falha_configuracao", "done,done,done,done,failed,pending,pending"],
  [{ telemetry: null }, "aguardando_comunicacao", "done,done,done,done,done,active,pending"],
  [
    { telemetry: { ...live, lastTelemetryAt: null } },
    "aguardando_comunicacao",
    "done,done,done,done,done,active,pending",
  ],
  [{}, "online", "done,done,done,done,done,done,done"],
  [
    { telemetry: { ...live, alarmActive: true } },
    "comunicando_com_alarme",
    "done,done,done,done,done,done,done",
  ],
  [
    { telemetry: { ...live, status: "alerta" } },
    "comunicando_com_alarme",
    "done,done,done,done,done,done,done",
  ],
  [
    { telemetry: { ...live, communication: "degraded" } },
    "sem_comunicacao",
    "done,done,done,done,done,done,failed",
  ],
  [
    { telemetry: { ...live, telemetryStale: true } },
    "sem_comunicacao",
    "done,done,done,done,done,done,failed",
  ],
  [
    { telemetry: { ...live, communicating: false, communication: "offline" } },
    "sem_comunicacao",
    "done,done,done,done,done,done,failed",
  ],
  [
    { telemetry: { ...live, communicating: undefined } },
    "aguardando_comunicacao",
    "done,done,done,done,done,done,active",
  ],
];
for (const [patch, state, steps] of cases) {
  const p = run(patch);
  assert.equal(p.state, state, JSON.stringify(patch));
  assert.equal(statuses(p), steps, JSON.stringify(patch));
}
console.log(
  "3) cada estado com seus passos: recusa do pack, provisão, falha, canais, 1ª amostra, comunicação, alarme, antiga/offline: OK",
);

// 3b) Q01 rev 124: matriz campo a campo. Cada campo ausente, desconhecido ou negativo, com
//     todo o resto "online", NUNCA dá Online. Ausente/desconhecido = Aguardando comunicação;
//     negativo = Sem comunicação (mesma regra da RCG-08, generatorState).
const WAIT = "aguardando_comunicacao";
const NO_COMM = "sem_comunicacao";
const telemetryMatrix = [
  ["status ausente", { status: undefined }, WAIT],
  ["status nao_configurado", { status: "nao_configurado" }, WAIT],
  ["status offline", { status: "offline" }, NO_COMM],
  ["communicating ausente", { communicating: undefined }, WAIT],
  ["communicating null", { communicating: null }, WAIT],
  ["communicating false", { communicating: false }, NO_COMM],
  ["communication ausente", { communication: undefined }, WAIT],
  ["communication null", { communication: null }, WAIT],
  ["communication unknown", { communication: "unknown" }, WAIT],
  ["communication nao_configurado", { communication: "nao_configurado" }, WAIT],
  ["communication offline", { communication: "offline" }, NO_COMM],
  ["communication degraded", { communication: "degraded" }, NO_COMM],
  ["stale ausente", { telemetryStale: undefined }, WAIT],
  ["stale true", { telemetryStale: true }, NO_COMM],
];
for (const [name, patch, expected] of telemetryMatrix) {
  const p = run({ telemetry: { ...live, ...patch } });
  assert.equal(p.state, expected, name);
  assert.notEqual(p.steps[6].status, "done", `${name}: passo 7 não pode concluir`);
}
for (const [name, value] of [
  ["consistência ausente", undefined],
  ["consistência null", null],
]) {
  assert.equal(run({ industrialStateConsistent: value }).state, WAIT, name);
}
assert.equal(run({ industrialStateConsistent: false }).state, "falha_configuracao");
// contraprova exata do Q01: communicating=true + nao_configurado + consistência ausente
const q01 = m.activationProgress({
  saved: true,
  packRefusal: "",
  operation: "succeeded",
  channelsBound: 2,
  industrialStateConsistent: undefined,
  telemetry: {
    status: "online",
    lastTelemetryAt: 1,
    telemetryStale: false,
    communicating: true,
    communication: "nao_configurado",
    alarmActive: false,
  },
});
assert.equal(q01.state, WAIT, "contraprova do Q01 rev 124");
// alarme também exige a prova completa
assert.equal(
  run({ industrialStateConsistent: undefined, telemetry: { ...live, status: "alerta" } }).state,
  WAIT,
);
assert.equal(run({}).state, "online", "com toda a prova: Online");
console.log(
  "3b) matriz campo a campo (status, communicating, communication, stale, consistência) x online: ausente = Aguardando, negativo = Sem comunicação, nunca Online; contraprova do Q01: OK",
);

assert.equal(m.boundChannelCount(false, undefined), null);
assert.equal(m.boundChannelCount(true, null), 0);
assert.equal(m.boundChannelCount(true, { channels: { a: {}, b: {} } }), 2);
console.log("4) canais do binding: não lido = N/D (null), sem binding = 0: OK");

// hook: fases da operação, erro e refresh ao terminar
const store = [];
const react = {
  useState: (init) => [init, (value) => store.push(value)],
  useCallback: (fn) => fn,
};
const hookMod = load(root + "use-activation.ts", { react });
let refreshed = 0;
const hook = hookMod.useActivation(async () => {
  refreshed += 1;
});
await hook.run(async () => ({ ok: true }));
assert.deepEqual(store.splice(0), ["running", "", "succeeded"]);
await hook.run(async () => {
  throw new Error("serviço de provisão fora");
});
assert.deepEqual(store.splice(0), ["running", "", "failed", "serviço de provisão fora"]);
assert.equal(refreshed, 2);
console.log("5) hook: running -> succeeded/failed com o motivo; atualiza a lista ao terminar: OK");

// formulário: diálogo fica aberto com os 7 passos; repetir pelo /provision idempotente
const form = readFileSync(root + "RegisterGeneratorButton.tsx", "utf8");
const provisionBlock = form.slice(
  form.indexOf("if (selectedController?.provisionable) {\n        // RCG-09"),
  form.indexOf("// Todo modelo de gerador"),
);
assert.match(provisionBlock, /void activation\.run\(/);
assert.ok(
  !/setOpen\(false\)/.test(provisionBlock),
  "provisionável não pode fechar como se estivesse pronto",
);
assert.match(form, /<ActivationProgressPanel\s+generatorId=\{createdId\}/);
assert.match(
  form,
  /retryProvision = async \(\) => \{\s*if \(createdId\) await activation\.run\(\(\) => industrialApi\.lifecycle\.provision\(createdId\)\)/,
);
assert.ok(
  !/rcApi\.generators\.create\([\s\S]*retryProvision/.test(
    form.slice(form.indexOf("const retryProvision"), form.indexOf("const onSubmit")),
  ),
  "repetir não pode recriar o gerador",
);
assert.match(
  form,
  /activation\.operation === "failed"\s*\?\s*"Tentar configuração novamente"\s*:\s*"Fechar"/,
);
console.log(
  "6) formulário: fica aberto com os passos; repetir usa /provision idempotente (sem novo cadastro): OK",
);
// painel renderizado de verdade (sem efeitos no servidor: ciclo de vida ainda não lido)
const React = require("react");
const { renderToStaticMarkup } = require("react-dom/server");
const panelMod = load(root + "ActivationProgressPanel.tsx", {
  react: React,
  "react/jsx-runtime": require("react/jsx-runtime"),
  "lucide-react": require("lucide-react"),
  "@/lib/industrial-api": { industrialApi: { lifecycle: { get: () => new Promise(() => {}) } } },
  "@/lib/utils": { cn: (...parts) => parts.filter(Boolean).join(" ") },
  "./activation-progress": m,
  "./GeneratorsProvider": {
    useGenerators: () => ({
      generators: [
        {
          id: "g1",
          lastTelemetryAt: now,
          communicating: true,
          communication: "online",
          status: "online",
        },
      ],
    }),
  },
});
const render = (operation, operationError = "") =>
  renderToStaticMarkup(
    React.createElement(panelMod.ActivationProgressPanel, {
      generatorId: "g1",
      operation,
      operationError,
    }),
  );
const running = render("running");
assert.match(running, /data-activation-state="provisionando"/);
assert.equal((running.match(/data-step-status=/g) || []).length, 7);
assert.ok(!/>Online</.test(running), "painel não pode dizer Online durante a provisão");
const failed = render("failed", "Provisionamento recusado pelo serviço");
assert.match(failed, /data-activation-state="falha_configuracao"/);
assert.match(failed, /Provisionamento recusado pelo serviço/);
// sucesso da operação mas binding ainda não lido: canais N/D, não Online
assert.match(render("succeeded"), /data-activation-state="provisionando"/);
console.log("7) painel renderizado: estado e 7 passos; Online só com binding e telemetria: OK");
console.log("RCG-09 Fase 6 ativação: OK");
