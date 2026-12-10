import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import ts from "typescript";

// 1. FE-07: verifica uso de httpRequest nas 2 telas e disparo de rc:unauthorized em HTTP 401
for (const file of [
  "frontend/src/features/scada/IntegrationsV3Screens.tsx",
  "frontend/src/features/scada/ErpBmsLifecycleScreen.tsx",
]) {
  const src = readFileSync(file, "utf8");
  assert.ok(
    !src.includes('fetch("/api/integrations/status"'),
    `FE-07: ${file} não deve chamar fetch direto para /api/integrations/status`,
  );
  assert.ok(
    src.includes('httpRequest<IntegrationStatus>("/api/integrations/status")'),
    `FE-07: ${file} deve usar httpRequest`,
  );
}

const httpSrc = readFileSync("frontend/src/lib/http-client.ts", "utf8").replace(
  'import.meta.env["VITE_RC_API_BASE_URL"]',
  '""',
);
const httpCompiled = ts.transpileModule(httpSrc, {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
}).outputText;

const dispatched = [];
const httpCtx = vm.createContext({
  AbortController,
  CustomEvent: class CustomEvent {
    constructor(type) {
      this.type = type;
    }
  },
  window: {
    dispatchEvent(evt) {
      dispatched.push(evt.type);
    },
  },
  fetch: async () => ({
    ok: false,
    status: 401,
    json: async () => ({ detail: "Sessão expirada" }),
  }),
  globalThis,
  URL,
});
const httpMod = new vm.SourceTextModule(httpCompiled, { context: httpCtx });
await httpMod.link(() => {
  throw new Error("unexpected import");
});
await httpMod.evaluate();

await assert.rejects(
  () => httpMod.namespace.httpRequest("/api/integrations/status"),
  (err) => err.status === 401,
);
assert.deepEqual(
  dispatched,
  ["rc:unauthorized"],
  "FE-07: HTTP 401 em /api/integrations/status via httpRequest deve disparar rc:unauthorized",
);

// 2. FE-09: verifica separação entre sitesError e mapError + clearTimeout no cleanup
const mapSrc = readFileSync("frontend/src/features/scada/OperationalMap.tsx", "utf8");
assert.ok(
  mapSrc.includes("const [sitesError, setSitesError] = useState<string | null>(null);") &&
    mapSrc.includes("const [mapError, setMapError] = useState<string | null>(null);"),
  "FE-09: OperationalMap deve separar sitesError e mapError",
);
assert.ok(
  mapSrc.includes("setSitesError(null);") &&
    mapSrc.includes(
      'setMapError(err instanceof Error ? err.message : "Falha ao carregar o módulo de mapa.")',
    ) &&
    mapSrc.includes('{mapError || "Carregando mapa…"}') &&
    mapSrc.includes(
      '{sitesError || "Nenhuma unidade filtrada possui latitude/longitude cadastradas."}',
    ),
  "FE-09: sucesso de GET /api/sites não pode apagar mapError",
);
assert.ok(
  mapSrc.includes("let resizeTimer: number | null = null;") &&
    mapSrc.includes("if (resizeTimer !== null) window.clearTimeout(resizeTimer);"),
  "FE-09: OperationalMap deve limpar o setTimeout de invalidateSize no unmount",
);

console.log("FE-07 & FE-09 scada fixes behavioral regression: OK");
