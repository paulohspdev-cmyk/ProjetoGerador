import { expect, test, type Locator, type Page } from "@playwright/test";

// FAB-0145 (caso G-237, DSE6120): nas telas de supervisão, o gerador que comunica com alarme conta
// como online e continua contado como alarme. A lista é interceptada: nada vai a equipamento.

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

const value = (stat: Locator) => stat.innerText().then((text) => text.replace(/\s+/g, " "));

test("supervisão conta alarme comunicando como online e mantém o alarme à vista", async ({
  page,
}) => {
  await page.setViewportSize({ width: 1600, height: 1000 });
  await login(page);
  await page.route("**/api/generators", async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    await route.fulfill({
      json: [
        generator("F145OK", {}),
        generator("F145ALARM", { status: "alerta" }),
        generator("F145STALE", { status: "alerta", telemetryStale: true, site: "F145 Fora" }),
      ],
    });
  });
  await page.route("**/api/sites", async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    await route.fulfill({
      json: [
        { id: "f145-a", name: "F145 Lab", city: "Campinas", state: "SP", lat: -22.9, lng: -47 },
        { id: "f145-b", name: "F145 Fora", city: "Campinas", state: "SP", lat: -23.1, lng: -47.2 },
      ],
    });
  });

  // Centro de Operações: filtro Online e disponibilidade por unidade
  await page.goto("/p/central-de-operacao");
  const comm = page
    .locator("section.rc-panel")
    .filter({ has: page.getByRole("heading", { name: "Status de comunicação" }) });
  await expect(comm).toContainText("F145STALE");
  await page
    .locator("label")
    .filter({ hasText: /^Status/ })
    .locator("select")
    .selectOption("online");
  await expect(comm).toContainText("F145OK");
  await expect(comm).toContainText("F145ALARM");
  await expect(comm).toContainText("COMUNICANDO COM ALARME");
  await expect(comm).not.toContainText("F145STALE");
  const perSite = page
    .locator("section.rc-panel")
    .filter({ has: page.getByRole("heading", { name: "Disponibilidade por unidade" }) });
  await expect(perSite).toContainText("100%");
  const queue = page
    .locator("section.rc-panel")
    .filter({ has: page.getByRole("heading", { name: "Fila de ocorrências" }) });
  await expect(queue).toContainText("F145ALARM");

  // Mapa: a unidade com alarme comunicando entra no filtro Online, mas segue "Em alerta"
  await page.goto("/p/mapa");
  const table = page.locator("table").first();
  await expect(table).toContainText("F145 Fora");
  await page
    .locator("label")
    .filter({ hasText: /^Status/ })
    .locator("select")
    .selectOption("online");
  await expect(table).toContainText("F145 Lab");
  await expect(table).toContainText("Em alerta");
  await expect(table).toContainText("100%");
  await expect(table).not.toContainText("F145 Fora");

  // Visão geral: 2 de 3 online, sem contar o alarme duas vezes na rosca
  await page.goto("/");
  const main = page.getByRole("main");
  await expect(main).toContainText("2/3");
  const park = page
    .locator("section, article, div.rc-panel")
    .filter({ has: page.getByRole("heading", { name: "Disponibilidade do parque" }) })
    .last();
  expect(await value(park)).toMatch(/Online sem alarme 1 .*Online com alarme 1 .*Offline 1 /);
});
