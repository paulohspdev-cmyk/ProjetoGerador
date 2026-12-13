// RCG-09 CR-02: industrialApi.lifecycle.follow acompanha uma operação já enfileirada (pelo
// cadastro no backend) sem criar outra. Executa o industrial-api.ts real, transpilado, com o
// cliente HTTP substituído por um roteiro.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import ts from "typescript";

const src = readFileSync("frontend/src/lib/industrial-api.ts", "utf8");
const { outputText } = ts.transpileModule(src, {
  compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
});

function load(script) {
  const calls = [];
  const httpRequest = async (path, init = {}) => {
    calls.push({ path, method: init.method || "GET" });
    const next = script.shift();
    if (!next) throw new Error(`requisição inesperada: ${path}`);
    return next;
  };
  const mod = { exports: {} };
  vm.runInNewContext(outputText, {
    module: mod,
    exports: mod.exports,
    require: (name) => (name === "@/lib/http-client" ? { httpRequest } : {}),
    window: { setTimeout: (fn) => setTimeout(fn, 0) },
    crypto: { randomUUID: () => "op-novo" },
    Date,
  });
  return { api: mod.exports.industrialApi, calls };
}

const op = (status, extra = {}) => ({
  operationId: "op-cadastro",
  generatorId: "g1",
  kind: "provision",
  status,
  result: {},
  error: "",
  createdAt: 0,
  updatedAt: 0,
  ...extra,
});

// 1) segue a operação existente até concluir, só com GET (nenhum POST de provisão)
{
  const { api, calls } = load([
    op("queued"),
    op("running"),
    op("succeeded", { result: { ok: true } }),
  ]);
  const result = await api.lifecycle.follow("g1", "op-cadastro");
  assert.equal(result.ok, true);
  assert.ok(
    calls.every((c) => c.method === "GET"),
    JSON.stringify(calls),
  );
  assert.ok(calls.every((c) => c.path === "/api/generators/g1/operations/op-cadastro"));
  console.log("1) follow consulta a operação do cadastro até concluir, sem criar outra: OK");
}

// 2) falha da operação chega ao chamador com o motivo (nunca vira sucesso)
{
  const { api } = load([op("running"), op("failed", { error: "transporte não homologado" })]);
  await assert.rejects(api.lifecycle.follow("g1", "op-cadastro"), /transporte não homologado/);
  console.log("2) operação com falha devolve o motivo ao chamador: OK");
}

// 3) provision continua criando a operação (POST) e seguindo pelo id devolvido
{
  const { api, calls } = load([
    op("queued", { operationId: "op-novo" }),
    op("succeeded", { operationId: "op-novo" }),
  ]);
  await api.lifecycle.provision("g1");
  assert.equal(calls[0].method, "POST");
  assert.equal(calls[1].path, "/api/generators/g1/operations/op-novo");
  console.log("3) provision continua: POST e acompanhamento pelo mesmo operationId: OK");
}
console.log("RCG-09 lifecycle.follow: OK");
