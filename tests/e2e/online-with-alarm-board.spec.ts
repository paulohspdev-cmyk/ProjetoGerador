import { expect, test, type Page } from "@playwright/test";

// FAB-0145 (caso G-237, DSE6120): no painel, o gerador que comunica com alarme fica junto dos
// online, com o alarme visível. A lista é interceptada: nada vai a equipamento.

const adminEmail = process.env.E2E_ADMIN_EMAIL || "";
const adminPassword = process.env.E2E_ADMIN_PASSWORD || "";

async function login(page: Page) {
  await page.goto("/login");
  await page.getByLabel("E-mail").fill(adminEmail);
  await page.locator('input[aria-label="Senha"]').fill(adminPassword);
  await page.getByRole("button", { name: "Entrar" }).click();
  await page.waitForURL((url) => !url.pathname.endsWith("/login"));
}

const empty = { l1: null, l2: null, l3: null, l12: null };
function generator(tag: string, over: Record<string, unknown>) {
  return {
    id: `gen-${tag.toLowerCase()}`,
    tag,
    name: tag,
    customer: "Teste",
    controller: "DSE6120",
    controllerType: "DSE",
    site: "F145 Lab",
    enabled: true,
    status: "online",
    mode: "AUTO",
    ip: "",
    transport: "reverse_tcp",
    battery: null,
    frequency: null,
    rpm: null,
    load: null,
    oilPressure: null,
    coolantTemp: null,
    fuelLevel: null,
    alternatorVoltage: null,
    maintenance: null,
    runHours: null,
    latency: null,
    alarms: null,
    mcb: false,
    gcb: false,
    mains: empty,
    gen: empty,
    telemetrySource: "rapid_scada",
    telemetryStale: false,
    communicating: true,
    communication: "online",
    ...over,
  };
}

test("filtro Online do painel inclui quem comunica com alarme e exclui leitura antiga", async ({
  page,
}) => {
  await page.setViewportSize({ width: 1600, height: 900 });
  await login(page);
  await page.route("**/api/generators", async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    await route.fulfill({
      json: [
        generator("F145OK", {}),
        generator("F145ALARM", { status: "alerta" }),
        generator("F145STALE", { status: "alerta", telemetryStale: true }),
        generator("F145OFF", {
          status: "offline",
          communicating: false,
          communication: "offline",
        }),
      ],
    });
  });
  await page.goto("/p/geradores");
  const board = page.getByRole("main");
  await expect(board.getByText("F145OFF").first()).toBeVisible();

  await page.locator('button[aria-label="Abrir menu da lista"]:visible').first().click();
  await page
    .locator("button:visible")
    .filter({ hasText: /^Todos$/ })
    .first()
    .click();
  await page.getByRole("menuitemradio", { name: "ONLINE", exact: true }).click();

  await expect(board.getByText("F145OK").first()).toBeVisible();
  await expect(board.getByText("F145ALARM").first()).toBeVisible();
  await expect(board.getByText(/COMUNICANDO COM ALARME/i).first()).toBeVisible();
  await expect(board.getByText("F145STALE")).toHaveCount(0);
  await expect(board.getByText("F145OFF")).toHaveCount(0);
});
