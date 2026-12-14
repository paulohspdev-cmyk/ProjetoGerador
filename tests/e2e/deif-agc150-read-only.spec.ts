import { expect, test, type Page } from "@playwright/test";

// FAB-0139: DEIF AGC 150 só leitura. O que o pack não lê aparece como N/D e nenhum comando fica
// disponível. A linha abaixo é a resposta do backend no ensaio com o Rapid simulado
// (backend/tests/rapid_provision_minimal_restart.py); nada vai a equipamento.

const adminEmail = process.env.E2E_ADMIN_EMAIL || "";
const adminPassword = process.env.E2E_ADMIN_PASSWORD || "";

const metrics = {
  voltage_l1_l2: 0,
  voltage_l2_l3: 0,
  voltage_l3_l1: 0,
  voltage_l1: 0,
  voltage_l2: 0,
  voltage_l3: 0,
  frequency: 0,
  current_l1: 0,
  current_l2: 0,
  current_l3: 0,
  power_kw: 0,
  run_hours: 87,
  alarm_count: 2,
  battery_voltage: 24.3,
  rpm: 0,
};

const ROW = {
  id: "gen-f139",
  tag: "F139DEIF",
  name: "F139DEIF",
  customer: "F139 Cliente",
  controller: "AGC 150",
  controllerType: "DEIF",
  powerTopology: "genset_only",
  site: "F139 Lab",
  enabled: true,
  status: "online",
  communicating: true,
  communication: "online",
  alarmState: null,
  mode: "N/D",
  transport: "modbus_tcp_direct",
  battery: 24.3,
  frequency: 0,
  mainsFrequency: null,
  nominalPower: null,
  rpm: 0,
  load: 0,
  oilPressure: null,
  coolantTemp: null,
  fuelLevel: null,
  maintenance: null,
  runHours: 87,
  alarms: 2,
  mcb: false,
  gcb: false,
  mains: { l1: null, l2: null, l3: null, l12: null },
  gen: { l1: 0, l2: 0, l3: 0, l12: 0 },
  metrics,
  availableMetrics: Object.keys(metrics),
  definedMetrics: Object.keys(metrics),
  configuredMetrics: Object.keys(metrics),
  capabilities: { telemetry: true, start: false, stop: false, auto: false, manual: false },
  telemetryStale: false,
  staleMetrics: [],
  lastError: "",
};

async function open(page: Page) {
  await page.goto("/login");
  await page.getByLabel("E-mail").fill(adminEmail);
  await page.locator('input[aria-label="Senha"]').fill(adminPassword);
  await page.getByRole("button", { name: "Entrar" }).click();
  await page.waitForURL((url) => !url.pathname.endsWith("/login"));
  await page.route("**/api/generators", async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    await route.fulfill({ json: [{ ...ROW, lastTelemetryAt: Math.floor(Date.now() / 1000) }] });
  });
  await page.goto("/p/geradores");
  await expect(page.getByText("F139DEIF").first()).toBeVisible();
}

test("AGC 150 só leitura: ausente é N/D, zero lido é 0 e nenhum comando (FAB-0139)", async ({
  page,
}) => {
  await open(page);
  const card = page.locator(".vref-card").filter({ hasText: "F139DEIF" });
  const row = (label: string) => card.locator(".vref-engine-row").filter({ hasText: label });

  // Sem registrador no pack: N/D, nunca um estado.
  await expect(card.locator(".vref-flow-controller-heading")).toContainText("N/D");
  await expect(card.getByRole("button", { name: "GCB N/D" })).toHaveAttribute(
    "aria-disabled",
    "true",
  );
  for (const label of ["Pressão do óleo", "Temperatura da água", "Nível de combustível"])
    await expect(row(label)).toContainText("N/D");

  // Lido da controladora: zero continua zero.
  await expect(row("Bateria")).toContainText("24,3 V");
  await expect(row("Horímetro")).toContainText("87,0 h");
  await expect(card.getByText("PARADO", { exact: true })).toBeVisible(); // rpm 0 lido
  const voltage = card.locator(".vref-data-row").filter({ hasText: "Gerador (V)" }).locator("b");
  await expect(voltage).toHaveText(["0", "0", "0"]);
  await expect(card).toContainText("ALM×2");

  for (const name of ["OFF", "MAN", "AUT", "TEST", "START", "STOP"])
    await expect(card.getByRole("button", { name, exact: true })).toBeDisabled();

  // O rótulo maior do disjuntor cabe na caixa.
  const fits = await card.getByRole("button", { name: "GCB N/D" }).evaluate((node) => {
    const box = node.querySelector("rect")!.getBoundingClientRect();
    const text = node.querySelector("text")!.getBoundingClientRect();
    return text.left >= box.left && text.right <= box.right;
  });
  expect(fits).toBe(true);
  if (process.env.RC_F139_SHOTS)
    await card.screenshot({
      path: `${process.env.RC_F139_SHOTS}/agc150-${test.info().project.name}.png`,
    });
});
