import { existsSync, readFileSync, readdirSync } from "node:fs";
import { join, relative } from "node:path";
import { generatorStateContractViolations } from "./generator-state-contract.mjs";

const root = process.cwd();
const failures = [];
const read = (path) => readFileSync(join(root, path), "utf8");

function walk(dir) {
  if (!existsSync(dir)) return [];
  return readdirSync(dir, { withFileTypes: true }).flatMap((entry) => {
    const full = join(dir, entry.name);
    return entry.isDirectory() ? walk(full) : [full];
  });
}

const nav = read("frontend/src/data/nav.ts");
const registry = read("frontend/src/features/scada/registry.ts");
const navGroupsSource = nav;
const visibleNavSlugs = [...navGroupsSource.matchAll(/slug:\s*"([^"]*)"/g)].map(
  (match) => match[1],
);
const navSlugs = visibleNavSlugs;
if (visibleNavSlugs.length < 50) {
  failures.push(
    `menu deve expor todas as superfícies implementadas; encontrou ${visibleNavSlugs.length}`,
  );
}
const requiredTechnicalMenus = [
  "tendencias",
  "canais",
  "tags",
  "templates",
  "rapid-scada",
  "diagnostico",
  "fabricantes",
  "lib-controladoras",
  "protocolos",
  "controller-packs",
  "laboratorio",
  "api",
  "webhooks",
  "email",
  "whatsapp",
  "erp-bms",
];
for (const slug of requiredTechnicalMenus) {
  if (!visibleNavSlugs.includes(slug)) failures.push(`menu técnico continua oculto: ${slug}`);
}
if (new Set(navSlugs).size !== navSlugs.length) failures.push("menu contém slug duplicado");

const specialRoutes = new Set(["", "geradores"]);
const registryBody = registry.split("export const screens", 2)[1] ?? "";
const registryKeys = new Set([
  ...[...registryBody.matchAll(/^\s*"([^"]+)"\s*:/gm)].map((match) => match[1]),
  ...[...registryBody.matchAll(/^\s*([a-zA-Z][\w-]*)\s*:/gm)].map((match) => match[1]),
]);
for (const slug of navSlugs) {
  if (!specialRoutes.has(slug) && !registryKeys.has(slug)) {
    failures.push(`menu sem tela no registry: ${slug}`);
  }
}
for (const slug of registryKeys) {
  if (!navSlugs.includes(slug)) failures.push(`tela implementada sem menu visível: ${slug}`);
}
if (!existsSync(join(root, "frontend/src/routes/index.tsx"))) {
  failures.push("rota própria da Visão Geral ausente");
}
if (!existsSync(join(root, "frontend/src/routes/p.$slug.tsx"))) {
  failures.push("rota genérica /p/$slug ausente");
}
if (!existsSync(join(root, "frontend/src/routes/p.geradores.$id.tsx"))) {
  failures.push("rota de detalhe de gerador ausente");
}

const rootRoute = read("frontend/src/routes/__root.tsx");
const rootComponent =
  rootRoute.split("function RootComponent()", 2)[1]?.split("function AppShell()", 1)[0] ?? "";
const appShell = rootRoute.split("function AppShell()", 2)[1] ?? "";
if (
  rootComponent.includes("<GeneratorsProvider>") ||
  rootComponent.includes("<ScadaOpsProvider>")
) {
  failures.push("providers autenticados voltaram a montar antes da confirmação de sessão");
}
if (!appShell.includes("<GeneratorsProvider>") || !appShell.includes("<ScadaOpsProvider>")) {
  failures.push("AppShell autenticado perdeu providers de geradores/operação");
}
if (
  appShell.indexOf("if (!user)") < 0 ||
  appShell.indexOf("<GeneratorsProvider>") < appShell.indexOf("if (!user)")
) {
  failures.push("providers de dados precisam montar somente depois do guard `if (!user)`");
}

const generatorEdit = read("frontend/src/features/generators/GeneratorEditDialog.tsx");
if (generatorEdit.includes("useEffect(() =>") || generatorEdit.includes("[generator, open]")) {
  failures.push("edição de gerador voltou a ressincronizar campos durante polling");
}
for (const marker of ["handleOpenChange", "resetFieldsFromGenerator", "max-h-[90dvh]"]) {
  if (!generatorEdit.includes(marker))
    failures.push(`edição de gerador perdeu proteção: ${marker}`);
}

const rootShell = read("frontend/src/routes/__root.tsx");
const screenKit = read("frontend/src/features/scada/kit.tsx");
const generatorTable = read("frontend/src/features/generators/GeneratorTable.tsx");
if (
  !rootShell.includes("flex h-dvh w-full overflow-hidden") ||
  !rootShell.includes("flex h-dvh min-w-0 flex-1 flex-col overflow-hidden")
) {
  failures.push("shell voltou a permitir scroll vertical concorrente");
}
if (!screenKit.includes("overflow-y-auto overscroll-contain")) {
  failures.push("ScreenBody perdeu o scroll vertical único por tela");
}
if (generatorTable.includes("hidden h-full overflow-auto")) {
  failures.push("lista de geradores voltou a criar scroll vertical aninhado");
}

// Auditoria de shell/navegação: uma única rolagem vertical por página composta,
// retry global respeitando permissões e nomenclatura profissional da interface.
if (!nav.includes('title: "Sistema"') || !nav.includes('section: "Sistema"')) {
  failures.push(
    "navegação técnica deve permanecer consolidada em Sistema sem expor nomenclatura administrativa",
  );
}
if (!rootShell.includes('if (can("manageUsers")) void refreshUsers()')) {
  failures.push("retry global voltou a consultar usuários sem verificar permissão");
}
const controllersLifecycle = read("frontend/src/features/scada/ControllersLifecycleScreen.tsx");
const controllersV3 = read("frontend/src/features/scada/ControllersV3Screen.tsx");
if (
  !controllersLifecycle.includes("<ControllersV3Screen embedded") ||
  (controllersLifecycle.match(/<ScreenBody/g) ?? []).length !== 1 ||
  !controllersV3.includes("embedded = false") ||
  !controllersV3.includes("return embedded ? content : <ScreenBody>{content}</ScreenBody>")
) {
  failures.push("Controladoras voltou a criar duas áreas verticais de rolagem");
}
const maintenanceHub = read("frontend/src/features/scada/MaintenanceHubScreen.tsx");
const maintenanceV3 = read("frontend/src/features/scada/IndustrialMaintenanceScreen.tsx");
if (
  !maintenanceHub.includes("<MaintenanceV3Screen embedded />") ||
  (maintenanceHub.match(/<ScreenBody/g) ?? []).length !== 1 ||
  !maintenanceV3.includes("embedded = false") ||
  !maintenanceV3.includes("return embedded ? content : <ScreenBody>{content}</ScreenBody>")
) {
  failures.push("Manutenção voltou a criar duas áreas verticais de rolagem");
}

const loginScreen = read("frontend/src/features/auth/LoginScreen.tsx");
for (const marker of ["E-mail", 'type="email"', 'autoComplete="username"']) {
  if (!loginScreen.includes(marker)) failures.push(`login perdeu semântica de e-mail: ${marker}`);
}
const themeProvider = read("frontend/src/layout/ThemeProvider.tsx");
const professionalUi = read("frontend/src/theme/professional-ui.css");
for (const marker of ['root.dataset["theme"] = theme', "localStorage.setItem(STORAGE_KEY"]) {
  if (!themeProvider.includes(marker)) failures.push(`tema perdeu estado persistente: ${marker}`);
}
for (const marker of [
  ".rc-login-auth",
  ".dark .rc-login-auth",
  ".rc-login-form-card",
  ".dark .rc-login-form-card",
]) {
  if (!professionalUi.includes(marker))
    failures.push(`login perdeu variante light/dark real: ${marker}`);
}
for (const marker of ["rc-theme-toggle", 'theme === "dark" ? "translate-x-5" : "translate-x-0"']) {
  if (!loginScreen.includes(marker))
    failures.push(`toggle visual do login perdeu estado: ${marker}`);
}

// Guardas contra envio duplicado e contra fechar formulários de edição após erro.
for (const [file, markers] of [
  [
    "frontend/src/features/scada/ControllersLifecycleScreen.tsx",
    [
      "const [busy, setBusy]",
      "if (busy) return false",
      "if (saved) setEditingController(null)",
      "if (saved) setEditingConnection(null)",
      "disabled={busy}",
    ],
  ],
  [
    "frontend/src/features/scada/IndustrialMaintenanceScreen.tsx",
    ["const [busy, setBusy]", "disabled={busy}"],
  ],
  [
    "frontend/src/features/scada/ErpBmsLifecycleScreen.tsx",
    ["const [busy, setBusy]", "disabled={busy}"],
  ],
  [
    "frontend/src/features/scada/IndustrialEscalationScreen.tsx",
    ["const [busy, setBusy]", "disabled={busy}"],
  ],
  [
    "frontend/src/features/scada/ControllersV3Screen.tsx",
    ["const [linking, setLinking]", "disabled={linking}"],
  ],
  [
    "frontend/src/features/scada/UsersV3Screen.tsx",
    [
      "const [busy, setBusy]",
      "disabled={busy}",
      'autoComplete="new-password"',
      "usersError",
      "const visibleError = error || usersError ||",
      "rcApi.auth.setup2fa()",
      "rcApi.auth.enable2fa(twoFaCode)",
      "rcApi.auth.disable2fa(twoFaCode, twoFaPassword)",
      "2FA obrigatório pendente",
    ],
  ],
  [
    "frontend/src/features/scada/IntegrationsV3Screens.tsx",
    ["if (busy) return", "disabled={!status?.configured || busy}"],
  ],
]) {
  const source = read(file);
  for (const marker of markers) {
    if (!source.includes(marker)) failures.push(`${file} perdeu proteção de mutação: ${marker}`);
  }
}

const authProvider = read("frontend/src/features/auth/AuthProvider.tsx");
for (const marker of [
  "refreshCurrentUser",
  "const current = await rcApi.auth.me()",
  "setUser(current)",
]) {
  if (!authProvider.includes(marker)) {
    failures.push(`AuthProvider perdeu atualização de estado após mudança de 2FA: ${marker}`);
  }
}

const systemHealth = read("frontend/src/features/scada/SystemHealthScreen.tsx");
for (const marker of [
  "readinessActions",
  'backup_offsite: { slug: "backups"',
  'privileged_2fa: { slug: "usuarios"',
  'controller_packs: { slug: "controller-packs"',
  'controller_firmware: { slug: "controladoras"',
  'nominal_power: { slug: "geradores"',
  'fuel_capacity_consistency: { slug: "combustivel"',
  'fuel_capacity_for_percent: { slug: "geradores"',
  "Ação externa",
]) {
  if (!systemHealth.includes(marker)) {
    failures.push(`readiness perdeu rota de remediação: ${marker}`);
  }
}

const generatorData = read("frontend/src/data/generators.ts");
const powerFlowCard = read("frontend/src/features/generators/PowerFlowCard.tsx");
const statusPill = read("frontend/src/features/generators/StatusPill.tsx");
for (const marker of [
  "generatorDisplayStatus",
  'if (generator.telemetryStale) return "stale"',
  "isGeneratorOnline",
]) {
  if (!generatorData.includes(marker)) {
    failures.push(`estado efetivo de comunicação perdeu regra central: ${marker}`);
  }
}
for (const marker of [
  'displayStatus === "stale"',
  '"SEM COMUNICAÇÃO"',
  "currentValues.length > 0",
]) {
  if (!powerFlowCard.includes(marker)) {
    failures.push(`card principal perdeu precedência de stale/N-D: ${marker}`);
  }
}
if (!statusPill.includes("telemetryStale") || !statusPill.includes('"SEM COMUNICAÇÃO"')) {
  failures.push("StatusPill voltou a ignorar telemetria expirada");
}

const kpiStrip = read("frontend/src/features/generators/KpiStrip.tsx");
const compactCard = read("frontend/src/features/generators/CompactCard.tsx");
// FAB-0126: as contagens podem vir da fonte única generatorStateCounts (data/generators.ts),
// desde que generatorState dê precedência à telemetria expirada (sem comunicação).
const generatorSemantics = read("frontend/src/data/generators.ts");
const kpiUsesLegacyStale =
  kpiStrip.includes("generatorDisplayStatus") && kpiStrip.includes('displayStatus === "stale"');
// R94-F0: a fonte única só vale se cumprir o contrato executável (desconhecido = N/D,
// stale/offline = sem comunicação), não basta citar telemetryStale no texto.
const stateContractViolations = kpiStrip.includes("generatorStateCounts")
  ? generatorStateContractViolations(generatorSemantics)
  : null;
const kpiUsesStateSource = stateContractViolations !== null && stateContractViolations.length === 0;
if (!kpiUsesLegacyStale && !kpiUsesStateSource) {
  failures.push("KPIs voltaram a contar telemetria stale como online/alerta");
}
for (const violation of stateContractViolations ?? []) {
  failures.push(`Estado do gerador viola o contrato RCG-08: ${violation}`);
}
if (
  !compactCard.includes("generatorDisplayStatus") ||
  !compactCard.includes('displayStatus === "stale"')
) {
  failures.push("card compacto voltou a estilizar telemetria stale pelo status bruto");
}
if (!powerFlowCard.includes('displayStatus === "alerta" && "has-alert"')) {
  failures.push("card principal voltou a aplicar alerta bruto sobre SEM COMUNICAÇÃO");
}

const generatorBoard = read("frontend/src/features/generators/GeneratorsBoard.tsx");
for (const marker of [
  "error",
  "refresh",
  "Falha ao carregar geradores",
  "Nenhum gerador cadastrado",
]) {
  if (!generatorBoard.includes(marker)) {
    failures.push(`tela de geradores perdeu diagnóstico obrigatório: ${marker}`);
  }
}

const overview = read("frontend/src/features/scada/OverviewDashboard.tsx");
for (const marker of ["generatorsError", "refreshGenerators", "retryAll"]) {
  if (!overview.includes(marker)) {
    failures.push(`dashboard voltou a mascarar falha do parque: ${marker}`);
  }
}
const overviewModel = read("frontend/src/features/scada/overview-dashboard-model.ts");
if (
  !overviewModel.includes("readGeneratorTelemetry(generator)") ||
  overviewModel.includes('metricNumber(generator, "fuel_level"')
) {
  failures.push("dashboard voltou a resumir combustível bruto fora da regra central");
}

const api = read("frontend/src/lib/api.ts");
const generatorsStart = api.indexOf("\n  generators: {");
const generatorsEnd = generatorsStart >= 0 ? api.indexOf("\n  audit:", generatorsStart) : -1;
if (generatorsStart < 0 || generatorsEnd < 0) {
  failures.push("cliente frontend perdeu bloco rcApi.generators esperado");
} else {
  const generatorsApi = api.slice(generatorsStart, generatorsEnd);
  if (/\bremove\s*:/.test(generatorsApi) || /method:\s*["']DELETE["']/.test(generatorsApi)) {
    failures.push("cliente frontend voltou a expor DELETE direto de gerador");
  }
}
const deleteButton = read("frontend/src/features/generators/DeleteGeneratorButton.tsx");
if (!deleteButton.includes("industrialApi.lifecycle.retire")) {
  failures.push("retirada de gerador não usa lifecycle seguro");
}

const registerGenerator = read("frontend/src/features/generators/RegisterGeneratorButton.tsx");
// RCG-08 F09-01: o seletor de controladora do cadastro é GeneratorEquipmentFields (importado por
// RegisterGeneratorButton). GeneratorIdentityFields não era usado: ler os marcadores de lá dava
// cobertura falsa.
const generatorEquipmentFields = read(
  "frontend/src/features/generators/GeneratorEquipmentFields.tsx",
);
if (!registerGenerator.includes('from "./GeneratorEquipmentFields"')) {
  failures.push(
    "cadastro de gerador não usa GeneratorEquipmentFields (contrato LAB sem cobertura)",
  );
}
const registerGeneratorFlow = registerGenerator + generatorEquipmentFields;
for (const marker of [
  'onboardingMode === "lab_read_only"',
  "selectedController?.registerable",
  "LAB (somente leitura)",
  "Cadastrar para homologação",
]) {
  if (!registerGeneratorFlow.includes(marker)) {
    failures.push(`cadastro de controladora LAB perdeu contrato seguro: ${marker}`);
  }
}
if (!registerGenerator.includes("if (selectedController?.provisionable)")) {
  failures.push("cadastro LAB deixou de separar criação e provisionamento industrial");
}

const connectivity =
  read("frontend/src/features/scada/equip-connectivity.tsx") +
  read("frontend/src/features/scada/connectivity-secondary-panels.tsx");
for (const marker of [
  "statusFresh",
  "sessions",
  "remoteIp",
  "todayBytes",
  "monthBytes",
  "reconnections",
  "timeouts",
]) {
  if (!connectivity.includes(marker)) {
    failures.push(`Conectividade física perdeu marcador obrigatório: ${marker}`);
  }
}
const bridge = read("backend/app/bridge.py");
for (const marker of ["bytes_rx", "bytes_tx", "last_rx_at", "last_tx_at"]) {
  if (!bridge.includes(marker)) {
    failures.push(`bridge perdeu contador físico obrigatório: ${marker}`);
  }
}
const equipmentBarrel = read("frontend/src/features/scada/equip-auto.tsx");
if (!equipmentBarrel.includes('from "./equip-connectivity"')) {
  failures.push("equip-auto deixou de exportar as telas de conectividade física");
}

if (
  !rootRoute.includes("DEPLOY_CHUNK_ERROR") ||
  !rootRoute.includes("window.location.reload()") ||
  !rootRoute.includes("window.sessionStorage")
) {
  failures.push("error boundary perdeu recuperação controlada de chunk obsoleto após deploy");
}

const verticalTelemetry = read(
  "frontend/src/features/generators/vertical-card/VerticalTelemetrySections.tsx",
);
const verticalPowerGauge = read(
  "frontend/src/features/generators/vertical-card/VerticalPowerGauge.tsx",
);
if (!verticalTelemetry.includes('return "—"')) {
  failures.push("card vertical perdeu marcador explícito de telemetria indisponível");
}
if (
  !verticalPowerGauge.includes("valueLabel = hasPower") ||
  !verticalPowerGauge.includes(': "—"')
) {
  failures.push("medidor de kW voltou a inventar valor quando a potência está indisponível");
}

const scadaLib = read("frontend/src/features/scada/scada-lib.tsx");
const scadaLibEffects = [...scadaLib.matchAll(/\buseEffect\s*\(/g)].length;
if (scadaLibEffects !== 1) {
  failures.push(
    `scada-lib deve manter exatamente o useEffect mount-only revisado; encontrou ${scadaLibEffects}`,
  );
}
if (!scadaLib.includes("function useRemote<T>(loader: () => Promise<T>, initial: T)")) {
  failures.push("scada-lib perdeu o helper useRemote mount-only revisado");
}

const automation = read("backend/app/automation_engine.py");
if (!automation.includes('ALLOWED_ACTIONS = {"notify", "work_order"}')) {
  failures.push("allowlist de automação não industrial foi alterada");
}
if (
  !automation.includes(
    'ALLOWED_TRIGGERS = {"generator_offline", "generator_online", "generator_alert"}',
  )
) {
  failures.push("allowlist de gatilhos foi alterada");
}

for (const testFile of [
  "backend/tests/session_inventory.py",
  "backend/tests/rapid_overlay_resilience.py",
]) {
  if (!existsSync(join(root, testFile))) {
    failures.push(`teste de homologação pós-VM ausente: ${testFile}`);
  }
}

const rapid = read("backend/app/rapid.py");
for (const marker of [
  "def _overlay_generators",
  "math.isfinite",
  "Telemetria Rapid indisponível",
]) {
  if (!rapid.includes(marker)) {
    failures.push(`overlay Rapid perdeu proteção de inventário: ${marker}`);
  }
}

const bridgeService = read("infrastructure/systemd/rc-geradores-bridge.service");
if (!bridgeService.includes("-m app.bridge_runtime")) {
  failures.push("systemd da bridge não usa bridge_runtime canônico");
}
for (const file of walk(join(root, "ops"))) {
  if (!/\.(sh|service)$/.test(file)) continue;
  const source = readFileSync(file, "utf8");
  if (/\-m\s+app\.bridge(?:\s|$)/.test(source)) {
    failures.push(`entrada legacy app.bridge encontrada em ${relative(root, file)}`);
  }
}

const mainApi = read("backend/app/main.py");
if (
  !mainApi.includes('result.get("result") != "OK"') ||
  !mainApi.includes("Backup não foi concluído")
) {
  failures.push("endpoint manual de backup voltou a anunciar sucesso quando o backup falha");
}

const backupsScreen = read("frontend/src/features/scada/BackupsV3Screen.tsx");
if (!backupsScreen.includes('r.result === "OK"')) {
  failures.push("UI voltou a oferecer download para backup com resultado de falha");
}

const backup = read("backend/app/backup_manager.py");
for (const marker of ["PRAGMA quick_check", "_pre_restore_snapshot", "_rollback_database"]) {
  if (!backup.includes(marker)) failures.push(`restore sem proteção obrigatória: ${marker}`);
}
const restoreCli = read("ops/restore_backup.py");
const restoreEnvLoad = restoreCli.indexOf("_load_env_file(ENV_FILE)");
const restoreAppImport = restoreCli.indexOf("from app.backup_manager import");
if (restoreEnvLoad < 0 || restoreAppImport < 0 || restoreEnvLoad > restoreAppImport) {
  failures.push("restore CLI deve carregar o EnvironmentFile antes de importar app/config");
}

const deployRelease = read("ops/deploy_release_v2.sh");
if (!/set -a\s*[\s\S]*?source "\$\{ENV_FILE\}"\s*[\s\S]*?set \+a/.test(deployRelease)) {
  failures.push("deploy deve exportar EnvironmentFile para subprocessos/migrações");
}

const preservePreviousAssets = deployRelease.indexOf(
  'preserve_previous_frontend_assets "${BASE}/.output" "${NEW_OUTPUT}"',
);
const swapFrontendOutput = deployRelease.indexOf('mv "${NEW_OUTPUT}" "${BASE}/.output"');
const manifestLine = deployRelease
  .split("\n")
  .find(
    (line) =>
      line.includes("next_assets") && line.includes("-printf") && line.includes("next_manifest"),
  );
if (!deployRelease.includes(".rc-current-assets")) {
  failures.push("deploy deve manter manifesto dos assets nativos da release");
}
if (!manifestLine || !manifestLine.includes("%P\\n") || manifestLine.includes("%P\\\\n")) {
  failures.push("manifesto de assets deve ser gravado com exatamente um arquivo por linha");
}
if (
  preservePreviousAssets < 0 ||
  swapFrontendOutput < 0 ||
  preservePreviousAssets > swapFrontendOutput
) {
  failures.push("deploy deve preservar assets da release anterior antes da troca atômica");
}

const opsStore = read("backend/app/ops_store.py");
if (opsStore.includes('data.get("tech") or "Equipe campo"')) {
  failures.push("ordem de serviço voltou a inventar responsável padrão");
}

const operationalMap = read("frontend/src/features/scada/OperationalMap.tsx");
if (operationalMap.includes("Number(g.load || 0)")) {
  failures.push("mapa voltou a converter potência ausente em zero");
}
if (!operationalMap.includes("load: measuredLoad.length")) {
  failures.push("mapa perdeu distinção entre potência medida e N/D");
}

const generatorHealth = read("frontend/src/features/generators/generator-health.ts");
for (const marker of [
  "rawFuel <= fuelCapacity",
  "gen.fuelCapacityLiters",
  'rawFuelUnit === "%"',
  "fuelLiters",
]) {
  if (!generatorHealth.includes(marker)) {
    failures.push(`combustível perdeu conversão segura/capacidade cadastrada: ${marker}`);
  }
}
for (const marker of ["Capacidade do tanque (L)", "fuelCapacityLiters"]) {
  if (!generatorEdit.includes(marker)) {
    failures.push(`edição de gerador perdeu capacidade real do tanque: ${marker}`);
  }
}

const verticalCard = read("frontend/src/features/generators/PowerFlowCard.tsx");
if (!verticalCard.includes('label: "Horímetro"')) {
  failures.push("card vertical perdeu o horímetro operacional");
}
if (!verticalCard.includes('label: "Partidas"') || !verticalCard.includes('"number_starts"')) {
  failures.push("card vertical perdeu contador real de partidas");
}
if (verticalCard.includes('label: "Required Power"')) {
  failures.push("card vertical voltou a ocupar espaço com Required Power indisponível");
}

const forbidden = [
  ["fuelLevel < 40", "limiar genérico inventado de combustível"],
  ["battery < 12", "limiar genérico inventado de bateria"],
  ["maintenance < 80", "limiar genérico inventado de manutenção"],
  ["batt < 12", "limiar genérico inventado de bateria"],
];
for (const file of walk(join(root, "src"))) {
  if (!/\.(ts|tsx)$/.test(file)) continue;
  const source = readFileSync(file, "utf8");
  for (const [pattern, label] of forbidden) {
    if (source.includes(pattern)) failures.push(`${label}: ${relative(root, file)}`);
  }
}

for (const asset of [
  "generator.svg",
  "batteries.svg",
  "consumption.svg",
  "power-transformer.svg",
  "solar-panels.svg",
]) {
  if (!existsSync(join(root, "frontend/src/assets/industrial", asset))) {
    failures.push(`asset industrial selecionado ausente: ${asset}`);
  }
}

if (failures.length) {
  console.error("Functional surfaces check falhou:\n- " + failures.join("\n- "));
  process.exit(1);
}
console.log(
  `Functional surfaces check OK: ${visibleNavSlugs.length} menus visíveis, superfícies técnicas reativadas, autenticação, lifecycles e guardrails críticos conferidos.`,
);
