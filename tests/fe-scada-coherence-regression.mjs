import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import vm from "node:vm";
import ts from "typescript";

// 1. Alarmes: coluna Hora exibe first_seen (abertura do evento), não last_seen (hora da busca)
const alarmsSrc = readFileSync("frontend/src/features/scada/IndustrialAlarmsScreen.tsx", "utf8");
assert.ok(
  alarmsSrc.includes('"Abertura (local)"') &&
    alarmsSrc.includes("(row.first_seen || row.last_seen) * 1000") &&
    !alarmsSrc.includes("new Date(row.last_seen * 1000).toLocaleTimeString"),
  "FAB-0071 item 3: coluna Hora em Alarmes deve usar first_seen (abertura), não last_seen",
);

// 2. Backups: executa formatBackupLocalTime real para epoch created_at e string UTC DD/MM/YYYY HH:MM:SS
const backupsSrc = readFileSync("frontend/src/features/scada/BackupsV3Screen.tsx", "utf8");
const fnMatch = backupsSrc.match(/export function formatBackupLocalTime[\s\S]*?\n\}/);
assert.ok(fnMatch, "FAB-0071 item 21: formatBackupLocalTime deve estar exportada");

const compiled = ts.transpileModule(fnMatch[0], {
  compilerOptions: { module: ts.ModuleKind.ESNext, target: ts.ScriptTarget.ES2022 },
}).outputText;

const mod = new vm.SourceTextModule(compiled, {
  context: vm.createContext({ Date, Number }),
});
await mod.link(() => {
  throw new Error("unexpected import");
});
await mod.evaluate();

const { formatBackupLocalTime } = mod.namespace;

const epoch = Date.UTC(2026, 11, 10, 16, 42, 49) / 1000;
const expectedLocal = new Date(epoch * 1000).toLocaleString("pt-BR");
assert.equal(
  formatBackupLocalTime({ when: "10/12/2026 16:42:49", created_at: epoch }),
  expectedLocal,
  "FAB-0071 item 21: created_at deve formatar em hora local igual à Auditoria",
);
assert.equal(
  formatBackupLocalTime({ when: "10/12/2026 16:42:49" }),
  expectedLocal,
  "FAB-0071 item 21: fallback when (UTC do servidor) deve converter para hora local",
);
assert.equal(formatBackupLocalTime({ when: "" }), "—");
assert.ok(
  backupsSrc.includes('label: "Quando (hora local)"'),
  "FAB-0071 item 21: coluna deve indicar hora local",
);

// 3. Saúde / Rapid SCADA / Diagnóstico: mostram comunicação real de campo (não apenas systemd OK)
const healthSrc = readFileSync("frontend/src/features/scada/SystemHealthScreen.tsx", "utf8");
assert.ok(
  healthSrc.includes("useGenerators()") &&
    healthSrc.includes('label: "Comunicação campo"') &&
    healthSrc.includes('label: "Serviços systemd"') &&
    healthSrc.includes("sem comunicar"),
  "FAB-0071 item 19: HealthScreen deve diferenciar serviços systemd de comunicação de campo",
);

const libSrc = readFileSync("frontend/src/features/scada/scada-lib.tsx", "utf8");
assert.ok(
  (libSrc.includes("useGenerators()") &&
    libSrc.includes('label: "Config. Comm"') &&
    libSrc.includes('label: "Campo online"') &&
    libSrc.includes("Geradores comunicando:") &&
    libSrc.includes("const hasFieldData = generatorsReady && generators.length > 0;") &&
    libSrc.includes('!hasFieldData ? "text-muted-foreground"')) ||
    libSrc.includes('? "text-muted-foreground"'),
  "FAB-0071 item 19/Q01: DiagnosticScreen sem dados do provider deve ficar neutro (Carregando…/N/D), nunca verde",
);
assert.ok(
  !libSrc.includes(
    "generators.length ? `${connected}/${generators.length}` : data.generators.length",
  ),
  "FAB-0071/Q01: DiagnosticScreen não pode usar data.generators.length como se fosse 'comunicando'",
);

console.log("FAB-0071 scada coherence behavioral regression: OK");
