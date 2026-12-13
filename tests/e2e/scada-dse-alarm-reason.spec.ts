import { expect, test, type Locator, type Page } from "@playwright/test";

import { ensureApprovedModem } from "./modem-fixture";

// FAB-0129 (PR #371): o mapa e o Centro de Operações mostram o MOTIVO do alarme DSE de um
// gerador que comunica com telemetria atual, e não mostram alarme a partir de leitura antiga.
// Dados de teste: a lista de geradores e de unidades é interceptada; nada vai a equipamento.

const adminEmail = process.env.E2E_ADMIN_EMAIL || "";
const adminPassword = process.env.E2E_ADMIN_PASSWORD || "";
const SITE = "F129 Lab";
const SHOTS = process.env.RC_F129_SHOTS || "";

async function login(page: Page) {
  await page.goto("/login");
  await page.getByLabel("E-mail").fill(adminEmail);
  await page.locator('input[aria-label="Senha"]').fill(adminPassword);
  await page.getByRole("button", { name: "Entrar" }).click();
  await page.waitForURL((url) => !url.pathname.endsWith("/login"));
}

async function createGenerator(
  page: Page,
  tag: string,
  port: number,
  unit: number,
  device: number,
) {
  await ensureApprovedModem(page, port);
  const status = await page.evaluate(
    async (body) => {
      const response = await fetch("/api/generators", {
        method: "POST",
        credentials: "include",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          tag: body.tag,
          name: body.tag,
          customer: "F129 Cliente",
          site: body.site,
          controller: "DSE 8610 MKII",
          transport: "reverse_tcp",
          listenPort: body.port,
          modbusUnit: body.unit,
          rapidDeviceNum: body.device,
        }),
      });
      return response.status;
    },
    { tag, port, unit, device, site: SITE },
  );
  expect([201, 409]).toContain(status);
}

const ALARM_STATE = {
  active: true,
  source: "dse_page154",
  flags: [
    { code: "0x1000", kind: "shutdown", severity: "fault", text: "Parada por alarme (Shutdown)" },
  ],
  named: [
    {
      name: "fail_to_start",
      condition: "shutdown",
      conditionCode: 3,
      severity: "fault",
      text: "Fail to start (parada)",
      registerOffset: 2,
    },
  ],
  text: "Fail to start (parada)",
  acknowledgeLocally: true,
};

async function fixture(page: Page) {
  await createGenerator(page, "F129DSE", 15129, 129, 729);
  await createGenerator(page, "F129STALE", 15130, 130, 730);
  const rows = await (await page.request.get("/api/generators")).json();
  await page.route("**/api/generators", async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    await route.fulfill({
      json: rows
        .filter((gen: Record<string, unknown>) => String(gen.tag).startsWith("F129"))
        .map((gen: Record<string, unknown>) =>
          gen.tag === "F129DSE"
            ? {
                ...gen,
                status: "alerta",
                telemetryStale: false,
                communicating: true,
                communication: "online",
                alarmState: ALARM_STATE,
                metrics: { controller_status_flags_raw: 4096, power_kw: 40 },
              }
            : {
                ...gen,
                status: "alerta",
                telemetryStale: true,
                communicating: true,
                communication: "online",
                alarmState: ALARM_STATE,
                metrics: { controller_status_flags_raw: 4096 },
              },
        ),
    });
  });
  await page.route("**/api/sites", async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    await route.fulfill({
      json: [
        { id: "site-f129", name: SITE, city: "Campinas", state: "SP", lat: -22.9, lng: -47.06 },
      ],
    });
  });
}

async function expectRows(panel: Locator) {
  const live = panel.locator("div.grid", { hasText: "F129DSE" }).first();
  await expect(live).toContainText("COMUNICANDO COM ALARME");
  await expect(live).toContainText("Fail to start (parada)");
  // o motivo é legível: uma linha de texto, não uma coluna de letras espremida
  const reason = live.getByText("Fail to start (parada)", { exact: true });
  const box = await reason.boundingBox();
  expect(box && box.width > 80 && box.height < 40, `motivo espremido: ${JSON.stringify(box)}`).toBe(
    true,
  );
  // a TAG continua visível ao lado da pílula longa: o operador sabe qual gerador está em alarme
  const tagBox = await live.locator("b").first().boundingBox();
  expect(tagBox && tagBox.width >= 40, `TAG espremida: ${JSON.stringify(tagBox)}`).toBe(true);
  // nenhuma coluna da linha sai do painel (carga cortada na borda)
  const panelBox = await panel.boundingBox();
  const cells = await live.locator(":scope > *").evaluateAll((els) =>
    els.map((el) => {
      const r = el.getBoundingClientRect();
      return { x: r.x, width: r.width };
    }),
  );
  const lastCell = cells.reduce((a, b) => (b.x + b.width > a.x + a.width ? b : a), cells[0]!);
  expect(
    panelBox && lastCell && lastCell.x + lastCell.width <= panelBox.x + panelBox.width + 0.5,
    `coluna fora do painel: ${JSON.stringify({ panelBox, lastCell })}`,
  ).toBe(true);
  const stale = panel.locator("div.grid", { hasText: "F129STALE" }).first();
  await expect(stale).toContainText("SEM COMUNICAÇÃO");
  await expect(stale).not.toContainText("Fail to start");
  await expect(stale).not.toContainText("Parada por alarme");
}

test("mapa e Centro de Operações mostram o motivo do alarme DSE só com leitura atual", async ({
  page,
}) => {
  await page.setViewportSize({ width: 1366, height: 900 });
  await login(page);
  await fixture(page);

  await page.goto("/p/mapa");
  const mapPanel = page.locator("section.rc-panel").filter({ hasText: "Equipamentos principais" });
  await expect(mapPanel).toContainText("F129DSE");
  await expectRows(mapPanel);
  if (SHOTS) await mapPanel.screenshot({ path: `${SHOTS}/f129-mapa.png` });

  await page.goto("/p/central-de-operacao");
  const opsPanel = page
    .locator("section.rc-panel")
    .filter({ has: page.getByRole("heading", { name: "Status de comunicação" }) });
  await expect(opsPanel).toContainText("F129DSE");
  await expectRows(opsPanel);
  if (SHOTS) await opsPanel.screenshot({ path: `${SHOTS}/f129-centro.png` });
});
