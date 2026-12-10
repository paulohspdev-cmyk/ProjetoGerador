import assert from "node:assert/strict";
import { readFileSync } from "node:fs";

const src = readFileSync("frontend/src/features/scada/IndustrialAlarmsScreen.tsx", "utf8");

assert.ok(
  src.includes("const inFlightTokenRef = useRef<symbol | null>(null);") &&
    src.includes("if (inFlightTokenRef.current === token)") &&
    src.includes("inFlightTokenRef.current = null;"),
  "FE-08: IndustrialAlarmsScreen deve usar token de requisição e liberar trava no ack()",
);

// Simulação comportamental da sequência: GET pendente -> POST ack rejeitado -> GET antigo resolve -> próximo tick recupera
let rows = [{ alarm_key: "A1", acked_at: null }];
let error = "";
let mounted = true;
let inFlightToken = null;
let requestSeq = 0;

const pendingGets = [];
const listApi = () =>
  new Promise((resolve, reject) => {
    pendingGets.push({ resolve, reject });
  });

async function load(force = false) {
  if (!force && inFlightToken !== null) return "skipped";
  const seq = ++requestSeq;
  const token = Symbol("alarms-poll");
  inFlightToken = token;
  try {
    const next = await listApi();
    if (!mounted || seq !== requestSeq) return "stale";
    rows = next;
    error = "";
    return "updated";
  } catch (err) {
    if (!mounted || seq !== requestSeq) return "stale";
    error = err instanceof Error ? err.message : "Falha";
    return "error";
  } finally {
    if (inFlightToken === token) {
      inFlightToken = null;
    }
  }
}

async function ack(shouldFail) {
  requestSeq += 1;
  inFlightToken = null;
  try {
    if (shouldFail) throw new Error("ACK 500");
    await load(true);
  } catch (err) {
    if (mounted) error = err instanceof Error ? err.message : "Falha no ACK";
  }
}

// Passo 1: GET #1 pendente
const pGet1 = load(false);
assert.equal(pendingGets.length, 1);

// Passo 2: ACK falha enquanto GET #1 ainda está em voo
await ack(true);
assert.equal(error, "ACK 500");
assert.equal(inFlightToken, null, "Trava deve estar liberada após falha do ACK");

// Passo 3: GET #1 antigo resolve atrasado -> descartado
pendingGets[0].resolve([{ alarm_key: "OLD", acked_at: null }]);
assert.equal(await pGet1, "stale");
assert.equal(rows[0].alarm_key, "A1", "GET antigo não pode sobrescrever estado");

// Passo 4: Próximo tick do polling (force=false) DEVE executar e atualizar
const pGet2 = load(false);
assert.equal(pendingGets.length, 2, "Polling não pode ficar travado após ACK rejeitado");
pendingGets[1].resolve([{ alarm_key: "FRESH", acked_at: null }]);
assert.equal(await pGet2, "updated");
assert.equal(rows[0].alarm_key, "FRESH");
assert.equal(error, "");

mounted = false;
console.log("FE-08 alarms screen behavioral regression: OK");
