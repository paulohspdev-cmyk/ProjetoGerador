// R95-01 (M01): data/scada.ts (sites, alarmes de compatibilidade, controladoras) não conta
// status=online sem prova de comunicação. Lógica real transpilada.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import ts from "typescript";

const load = (path, deps = {}) => {
  const { outputText } = ts.transpileModule(readFileSync(path, "utf8"), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  });
  const m = { exports: {} };
  vm.runInNewContext(outputText, { module: m, exports: m.exports, require: (n) => deps[n] ?? {} });
  return m.exports;
};
const semantics = load("frontend/src/data/generators.ts");
const scada = load("frontend/src/data/scada.ts", { "@/data/generators": semantics });

const base = { site: "Usina A", tag: "G", lastError: "", alarms: 0 };
const fleet = [
  { ...base, id: "a", tag: "G-A", status: "online", communicating: true, communication: "online" },
  {
    ...base,
    id: "b",
    tag: "G-B",
    status: "online",
    communicating: false,
    communication: "degraded",
  },
  { ...base, id: "c", tag: "G-C", status: "online", communication: "offline" },
  { ...base, id: "d", tag: "G-D", status: "alerta", communicating: false },
];
const controllers = JSON.parse(JSON.stringify(scada.buildControllers(fleet)));
assert.deepEqual(
  controllers.map((c) => [c.gen, c.online]),
  [
    ["G-A", true],
    ["G-B", false],
    ["G-C", false],
    ["G-D", false],
  ],
);
console.log("1) controladoras: online com comunicação negada não é 'online': OK");

const alarms = JSON.parse(JSON.stringify(scada.buildAlarms(fleet)));
for (const tag of ["G-B", "G-C", "G-D"]) {
  assert.ok(
    alarms.some((a) => a.gen === tag && a.id.startsWith("COMM-")),
    `${tag} sem alarme de comunicação`,
  );
}
assert.ok(!alarms.some((a) => a.gen === "G-A"));
console.log(
  "2) alarmes: comunicação negada gera 'Comunicação indisponível', mesmo com status online: OK",
);

const loadFleet = fleet.map((g) => ({ ...g, definedMetrics: ["power_kw"], load: 100 }));
const [site] = JSON.parse(JSON.stringify(scada.gensBySite(loadFleet)));
assert.deepEqual([site.total, site.online, site.alerta, site.offline], [4, 1, 0, 3]);
assert.equal(site.measuredLoad, 100, "carga só do gerador que comunica (sem valor em cache)");
console.log(
  "3a) unidade: online/alerta só com comunicação comprovada; carga sem valores de quem não comunica: OK",
);

const source = readFileSync("frontend/src/data/scada.ts", "utf8");
assert.ok(!/g\.status === "online"/.test(source), "leitura direta de status online");
assert.ok(!/g\.status === "offline"/.test(source), "leitura direta de status offline");
console.log("3) sem leitura direta de status online/offline em data/scada.ts: OK");
console.log("R95 data/scada: OK");
