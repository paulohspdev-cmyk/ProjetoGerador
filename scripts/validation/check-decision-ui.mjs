import { readFileSync } from "node:fs";
import { join } from "node:path";
import { generatorStateContractViolations } from "./generator-state-contract.mjs";

const root = process.cwd();
const read = (path) => readFileSync(join(root, path), "utf8");
const failures = [];

const dashboard = [
  read("frontend/src/features/scada/OverviewDashboard.tsx"),
  read("frontend/src/features/scada/overview-dashboard-summary.tsx"),
  read("frontend/src/features/scada/overview-dashboard-actions.tsx"),
].join("\n");
for (const marker of [
  "Painel de decisão",
  "Modems online",
  "Geradores online",
  "Alarmes abertos",
  "OS abertas",
  "Dados hoje",
  "Combustível médio",
  "Consumo de dados dos modems",
  "Disponibilidade",
  "Alarmes por prioridade",
  "Trabalho pendente",
]) {
  if (!dashboard.includes(marker))
    failures.push(`dashboard perdeu indicador de decisão: ${marker}`);
}
for (const forbidden of [
  "Rapid SCADA",
  "Controller Pack",
  "StatusPill",
  "toFixed(0)} rpm",
  "toFixed(1)} Hz",
]) {
  if (dashboard.includes(forbidden))
    failures.push(`dashboard voltou a expor detalhe técnico: ${forbidden}`);
}
if (dashboard.includes("generator.tag") && dashboard.includes("/p/geradores/$id")) {
  failures.push("dashboard voltou a listar geradores individualmente");
}

const dashboardModel = read("frontend/src/features/scada/overview-dashboard-model.ts");
for (const marker of ["todayBytes", "monthBytes", "friendlyAlarmMessage"]) {
  if (!dashboardModel.includes(marker))
    failures.push(`modelo de decisão perdeu fonte real: ${marker}`);
}
if (!dashboardModel.includes("readGeneratorTelemetry(generator)")) {
  failures.push("modelo de decisão perdeu combustível da telemetria centralizada");
}

const board = read("frontend/src/features/generators/GeneratorsBoard.tsx");
const boardLayout = board.includes('from "./vertical-board-layout"')
  ? read("frontend/src/features/generators/vertical-board-layout.ts")
  : board;
const triggers = [...board.matchAll(/<DropdownMenuTrigger\b/g)].length;
if (triggers !== 2)
  failures.push(`toolbar de geradores deve ter dois seletores; encontrou ${triggers}`);
for (const marker of [
  "Visualização",
  "Filtrar por status",
  'label: "Vertical"',
  'label: "Compacto"',
  'label: "Lista"',
  "<CompactCard",
  "<GeneratorTable",
  "ResizeObserver",
  "COMPACT_MIN_CARD_WIDTH",
  "COMPACT_MIN_CARD_HEIGHT",
  "compact-generator-grid",
]) {
  if (!board.includes(marker))
    failures.push(`toolbar/modos de geradores perdeu seletor ou contrato responsivo: ${marker}`);
}
for (const marker of ["VERTICAL_MIN_CARD_WIDTH", "VERTICAL_MIN_CARD_HEIGHT", "columns * rows"]) {
  if (!boardLayout.includes(marker)) {
    failures.push(`layout vertical perdeu contrato responsivo: ${marker}`);
  }
}
for (const forbidden of ["Cards verticais", "Cards compactos"]) {
  if (board.includes(forbidden))
    failures.push(`toolbar voltou ao grupo de botões antigo: ${forbidden}`);
}
if (!board.includes('useState<GenStatus | "todos">("todos")')) {
  failures.push("board deixou de abrir mostrando toda a frota, inclusive equipamentos offline");
}
if (board.includes('import "./operator-card-refinement.css"')) {
  failures.push("board voltou a carregar CSS concorrente do card vertical");
}

const verticalMinHeightMatch = boardLayout.match(/const VERTICAL_MIN_CARD_HEIGHT = (\d+);/);
const verticalMinHeight = verticalMinHeightMatch ? Number(verticalMinHeightMatch[1]) : NaN;
if (!Number.isFinite(verticalMinHeight) || verticalMinHeight > 780) {
  failures.push(
    `layout vertical compacto ficou inalcançável; altura mínima atual: ${verticalMinHeightMatch?.[1] ?? "N/D"}`,
  );
}

const compact = read("frontend/src/features/generators/CompactCard.tsx");
for (const marker of [
  "controllerImageSrc",
  "CompactKwGauge",
  "readGeneratorTelemetry",
  "generatorDisplayStatus",
  "isGeneratorConnected",
  "Fuel Level",
  "Autonomy",
  "Battery Voltage",
  "Run Hours",
  "Maintenance",
  "electricalRows",
  "MAINS",
  "Abrir gerador",
]) {
  if (!compact.includes(marker)) failures.push(`card compacto novo perdeu conteúdo: ${marker}`);
}
for (const forbidden of [
  "compact-command",
  "rcApi.generators.command",
  "useIndustrialCommandGuard",
]) {
  if (compact.includes(forbidden))
    failures.push(`card compacto passou a expor comando direto: ${forbidden}`);
}

const detail = read("frontend/src/features/generators/GeneratorDetailScreen.tsx");
const detailTop = read(
  "frontend/src/features/generators/detail/GeneratorDetailProfessionalTop.tsx",
);
const detailLower = read(
  "frontend/src/features/generators/detail/GeneratorDetailProfessionalLower.tsx",
);
const detailModel = read("frontend/src/features/generators/detail/generator-detail-model.ts");
const detailControlSurface = `${detail}
${detailTop}
${detailLower}
${detailModel}`;
// R94-F3: o gate de comunicação pode ser a regra única commandAvailability (data/generators.ts),
// cujo contrato executável (generator-state-contract.mjs) prova que stale/offline/N/D bloqueiam.
// Nesse caso, exige-se a regra no gate e o contrato cumprido, em vez dos marcadores literais.
const detailUsesAvailability =
  detail.includes("commandAvailability(gen)") &&
  /can\("operate"\) && availability\.available && gen\.capabilities\?\.\[action\] === true/.test(
    detail,
  ) &&
  generatorStateContractViolations(read("frontend/src/data/generators.ts")).length === 0;
const commGateMarkers = detailUsesAvailability
  ? []
  : ["!gen.telemetryStale", 'gen.status !== "offline"'];
for (const marker of [
  "gen.capabilities?.[action] === true",
  ...commGateMarkers,
  "data-command={item.action ?? undefined}",
  'commandAction("manual")',
  'commandAction("auto")',
  'commandAction("test")',
]) {
  if (!detailControlSurface.includes(marker)) {
    failures.push(`controle perdeu decisão autoritativa/estado seguro: ${marker}`);
  }
}
for (const forbidden of [
  "homologatedIg200",
  'normalizedController === "inteligen 200"',
  "gen.capabilities?.start === true ||",
  "gen.capabilities?.stop === true ||",
  'formatMetric(model.fuel, "%"',
  'unit="bar"',
  '"Off - Ready"',
  "Em carga / rotação",
  ">= 80",
  ">= 20",
]) {
  if (detailControlSurface.includes(forbidden)) {
    failures.push(`detalhe voltou a inferir estado/unidade industrial localmente: ${forbidden}`);
  }
}

const table = read("frontend/src/features/generators/GeneratorTable.tsx");
for (const marker of [
  '"RPM"',
  '"Hz"',
  '"kW"',
  '"PF"',
  '"Óleo"',
  '"Temp. motor"',
  '"Combustível"',
  '"Alternador"',
  '"MCB"',
  '"GCB"',
  '"G L1-N"',
]) {
  if (!table.includes(marker)) failures.push(`lista perdeu telemetria operacional: ${marker}`);
}

const metrics = read("frontend/src/features/generators/generator-metrics.ts");
for (const marker of [
  "if (gen.telemetryStale) return null",
  "gen.definedMetrics ?? gen.availableMetrics",
]) {
  if (!metrics.includes(marker)) {
    failures.push(`telemetria perdeu proteção contra exibição de valor obsoleto: ${marker}`);
  }
}

const health = read("frontend/src/features/generators/generator-health.ts");
for (const marker of [
  "toneFromLimit",
  "percentFromLimit",
  "gen.metricLimits",
  "visibleMeterPercent",
  "fuelCapacity",
  "fuelOutOfRange",
  "rawFuel > fuelCapacity",
  "coolantUnit",
]) {
  if (!health.includes(marker)) {
    failures.push(`semáforo compartilhado perdeu regra segura: ${marker}`);
  }
}
for (const forbidden of [
  "oilTone(",
  "coolantTone(",
  "fuelTone(",
  "alternatorTone(",
  "maintenanceTone(",
  "value < 2",
  "value > 105",
  ": 1000",
  "displayMax: 10,",
  "displayMin: -40,",
  "displayMax: 30,",
  "visualTone(",
]) {
  if (health.includes(forbidden)) {
    failures.push(`semáforo compartilhado voltou a inferir limite industrial: ${forbidden}`);
  }
}

const energyAssets = read("frontend/src/features/scada/energy-assets.tsx");
for (const marker of [
  "readGeneratorTelemetry",
  "Fora de escala · acima da capacidade",
  "capacidade informada permanecem no valor bruto",
]) {
  if (!energyAssets.includes(marker)) {
    failures.push(`tela de combustível perdeu qualidade de dado: ${marker}`);
  }
}

const reporting = read("backend/app/reporting.py");
for (const forbidden of ['"Combustível %"']) {
  if (reporting.includes(forbidden)) {
    failures.push(`relatório voltou a presumir unidade de combustível: ${forbidden}`);
  }
}
for (const marker of ['"Unidade combustível"', "telemetryStale", "definedMetrics"]) {
  if (!reporting.includes(marker)) {
    failures.push(`relatório perdeu verdade operacional: ${marker}`);
  }
}

const rapidBackend = read("backend/app/rapid.py");
const industrialStore = read("backend/app/industrial_store.py");
for (const source of [
  ["dashboard Rapid", rapidBackend],
  ["industrial store", industrialStore],
]) {
  if (!source[1].includes("_current_metric_keys")) {
    failures.push(`${source[0]} perdeu proteção de métrica atual`);
  }
}

const verticalPowerFlow = read(
  "frontend/src/features/generators/vertical-card/VerticalPowerFlow.tsx",
);
for (const marker of [
  "isolatedGeneratorLoad",
  '"POT. GER."',
  "const powerBlockKw = generatorPowerKw",
]) {
  if (!verticalPowerFlow.includes(marker)) {
    failures.push(
      `fluxo vertical voltou a esconder kW medido sem confirmação do barramento: ${marker}`,
    );
  }
}

const verticalPowerGauge = read(
  "frontend/src/features/generators/vertical-card/VerticalPowerGauge.tsx",
);
for (const marker of [
  'nominalSource?: "telemetry" | "cadastral" | null',
  '"CONTROLADORA"',
  '"CADASTRO"',
  'aria-label="Indicador de potência do gerador"',
]) {
  if (!verticalPowerGauge.includes(marker)) {
    failures.push(`gauge de potência perdeu rastreabilidade da nominal: ${marker}`);
  }
}

const verticalTelemetry = read(
  "frontend/src/features/generators/vertical-card/VerticalTelemetrySections.tsx",
);
for (const marker of [
  'data-quality={fuelOutOfRange ? "out-of-range" : "normal"}',
  "fuelOutOfRange",
]) {
  if (!verticalTelemetry.includes(marker)) {
    failures.push(`card vertical perdeu indicação de qualidade do combustível: ${marker}`);
  }
}

const cardCss = read("frontend/src/features/generators/vertical-card/vertical-reference-card.css");
for (const marker of [
  ".generator-vertical-grid.generator-reference-card-grid",
  "grid-template-columns: repeat(var(--vref-columns",
  "grid-template-rows: repeat(var(--vref-rows",
  ".vref-card",
  "height: 100%",
  "container-type: size",
  "@container vref",
  "@container vref (max-height: 780px)",
]) {
  if (!cardCss.includes(marker))
    failures.push(`layout vertical legível perdeu regra de encaixe: ${marker}`);
}

if (failures.length) {
  console.error("Decision UI check falhou:\n- " + failures.join("\n- "));
  process.exit(1);
}
console.log(
  "Decision UI check OK: dashboard, card vertical operacional, compacto clássico, lista completa e limites industriais homologáveis validados.",
);
