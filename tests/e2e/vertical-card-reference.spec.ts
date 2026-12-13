import { expect, test, type Page } from "@playwright/test";

import { ensureApprovedModem } from "./modem-fixture";

const adminEmail = process.env.E2E_ADMIN_EMAIL || "";
const adminPassword = process.env.E2E_ADMIN_PASSWORD || "";

async function login(page: Page) {
  await page.goto("/login");
  await page.getByLabel("E-mail").fill(adminEmail);
  await page.locator('input[aria-label="Senha"]').fill(adminPassword);
  await page.getByRole("button", { name: "Entrar" }).click();
  await page.waitForURL((url) => !url.pathname.endsWith("/login"));
}

async function openGeneratorTools(page: Page) {
  const width = page.viewportSize()?.width ?? 0;
  if (width < 1024) {
    const mobileMenu = page.locator('button[aria-label="Abrir menu"]:visible').first();
    await expect(mobileMenu).toBeVisible();
    await mobileMenu.click();
  }

  const opener = page.locator('button[aria-label="Abrir menu da lista"]:visible').first();
  await expect(opener).toBeVisible();
  await opener.click();
  await expect(page.locator('input[aria-label="Buscar gerador"]:visible').first()).toBeVisible();
}

async function createGenerator(
  page: Page,
  payload: {
    tag: string;
    controller: string;
    listenPort: number;
    modbusUnit: number;
    rapidDeviceNum: number;
  },
) {
  await ensureApprovedModem(page, payload.listenPort);
  return page.evaluate(async (body) => {
    const response = await fetch("/api/generators", {
      method: "POST",
      credentials: "include",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({
        tag: body.tag,
        name: body.tag,
        customer: "Vertical Reference",
        site: "Vertical Lab",
        controller: body.controller,
        transport: "reverse_tcp",
        listenPort: body.listenPort,
        modbusUnit: body.modbusUnit,
        rapidDeviceNum: body.rapidDeviceNum,
      }),
    });
    // 409 = asset da tentativa anterior (retry do CI no mesmo banco): o teste reaproveita e
    // confere a linha pela TAG; qualquer outra falha interrompe.
    if (body.tag === "VERTTRUTH" && !response.ok && response.status !== 409)
      throw new Error(await response.text());
    return response.status;
  }, payload);
}

test("vertical nasce diferente para ComAp e DSE", async ({ page }) => {
  await login(page);

  expect([201, 409]).toContain(
    await createGenerator(page, {
      tag: "VERTCOMAP",
      controller: "ComAp InteliGen 200",
      listenPort: 15101,
      modbusUnit: 71,
      rapidDeviceNum: 391,
    }),
  );

  expect([201, 409]).toContain(
    await createGenerator(page, {
      tag: "VERTDSE",
      controller: "DSE DSE8620 MKII",
      listenPort: 15102,
      modbusUnit: 72,
      rapidDeviceNum: 392,
    }),
  );

  await page.goto("/p/geradores");
  await openGeneratorTools(page);
  await expect(
    page
      .locator("button:visible")
      .filter({ hasText: /^Todos$/ })
      .first(),
  ).toBeVisible();

  const search = page.locator('input[aria-label="Buscar gerador"]:visible').first();

  async function assertCommonCard(vendor: "comap" | "dse", tag: string) {
    await search.fill(tag);
    const card = page.locator(`[data-controller-vendor="${vendor}"]`).filter({ hasText: tag });
    await expect(card).toBeVisible();
    await expect(card.getByRole("heading", { name: "KW", exact: true })).toBeVisible();
    await expect(card.getByText("FLUXO DE ENERGIA")).toBeVisible();
    await expect(card.locator(".vref-clock")).toHaveCount(0);
    await expect(card.locator(".vref-power")).not.toContainText("%");
    await expect(card.locator(".vref-flow")).not.toContainText(/RPM/);
    await expect(card.getByText("ESTADO DO MOTOR")).toBeVisible();
    await expect(card.getByRole("heading", { name: "RPM" })).toBeVisible();
    await expect(card.locator(".vref-data-table")).toBeVisible();
    await expect(card.locator(".vref-data-row")).toHaveCount(5);
    await expect(
      card.locator(".vref-table-heading").getByText("Rede (V)", { exact: true }),
    ).toHaveCount(0);
    await expect(
      card.locator(".vref-table-heading").getByText("Gerador (V)", { exact: true }),
    ).toHaveCount(0);
    await expect(card.locator(".vref-data-row").nth(0).locator("> span")).toHaveText("Rede (V)");
    await expect(card.locator(".vref-data-row").nth(0).locator("b")).toHaveCount(3);
    await expect(card.locator(".vref-data-row").nth(1).locator("> span")).toHaveText("Gerador (V)");
    await expect(card.locator(".vref-data-row").nth(1).locator("b")).toHaveCount(3);
    await expect(card.locator(".vref-data-row").nth(2).locator("> span")).toHaveText(
      "Frequência (Hz)",
    );
    await expect(card.locator(".vref-data-row").nth(2).locator("b")).toHaveCount(2);
    await expect(card.locator(".vref-data-row").nth(2).locator(".vref-data-values")).toHaveClass(
      /is-right/,
    );
    await expect(card.locator(".vref-data-row").nth(3).locator("> span")).toHaveText(
      "Fator de potência",
    );
    await expect(card.locator(".vref-data-row").nth(3).locator("b")).toHaveCount(3);
    await expect(card.locator(".vref-data-row").nth(4).locator("> span")).toHaveText(
      "Corrente (A)",
    );
    await expect(card.locator(".vref-data-row").nth(4).locator("b")).toHaveCount(3);
    await expect(card.locator(".vref-summary-grid")).toHaveCount(0);
    // FAB-0126 traduziu a linha "Run Hours" do bloco do motor para "Horímetro"; o resumo antigo
    // (summary-grid) continua fora do card.
    await expect(card.getByText("Horímetro", { exact: true })).toHaveCount(1);
    await expect(
      card.locator(".vref-engine-row").getByText("Horímetro", { exact: true }),
    ).toHaveCount(1);
    await expect(card.getByText("Energia", { exact: true })).toHaveCount(0);
    await expect(card.getByText("Partidas", { exact: true })).toHaveCount(0);
    await expect(card.getByText(/ALARM LIST/)).toHaveCount(0);
    await expect(card).toHaveAttribute("data-mains-state", "unknown");
    await expect(card.getByRole("button", { name: "START" })).toBeVisible();
    await expect(card.getByRole("button", { name: "STOP" })).toBeVisible();
    await expect(card.getByText("HORN RESET")).toHaveCount(0);
    await expect(card.getByText("FAULT RESET")).toHaveCount(0);
    return card;
  }

  const comap = await assertCommonCard("comap", "VERTCOMAP");
  await expect(comap.getByRole("button", { name: "OFF" })).toBeVisible();
  await expect(comap.getByRole("button", { name: "MAN" })).toBeVisible();
  await expect(comap.getByRole("button", { name: "AUT" })).toBeVisible();
  await expect(comap.getByRole("button", { name: "TEST" })).toBeVisible();

  const dse = await assertCommonCard("dse", "VERTDSE");
  await expect(dse.getByRole("button", { name: "Manual" })).toBeVisible();
  await expect(dse.getByRole("button", { name: "Manual" }).locator("svg")).toHaveCount(1);
  await expect(dse.getByRole("button", { name: "Automático" })).toBeVisible();
});

test("um único gerador permanece na primeira coluna à esquerda", async ({ page }) => {
  await page.setViewportSize({ width: 1600, height: 900 });
  await login(page);

  expect([201, 409]).toContain(
    await createGenerator(page, {
      tag: "VERTSINGLELEFT",
      controller: "ComAp InteliGen 200",
      listenPort: 15121,
      modbusUnit: 75,
      rapidDeviceNum: 395,
    }),
  );

  await page.goto("/p/geradores");
  await openGeneratorTools(page);
  await page.locator('input[aria-label="Buscar gerador"]:visible').first().fill("VERTSINGLELEFT");

  await expect(page.locator(".vref-card-frame")).toHaveCount(1);
  await expect(page.locator(".vref-card-frame").first()).toBeVisible();

  const layout = await page.evaluate(() => {
    const grid = document.querySelector<HTMLElement>(".generator-reference-card-grid");
    const frame = grid?.querySelector<HTMLElement>(".vref-card-frame");
    if (!grid || !frame) throw new Error("grade/card vertical não encontrado");

    const gridRect = grid.getBoundingClientRect();
    const frameRect = frame.getBoundingClientRect();
    const style = getComputedStyle(grid);
    const columns = Number.parseInt(style.getPropertyValue("--vref-columns").trim(), 10);
    const gap = Number.parseFloat(style.getPropertyValue("--vref-gap")) || 0;
    const padding = Number.parseFloat(style.getPropertyValue("--vref-padding")) || 0;
    const expectedWidth =
      (grid.clientWidth - padding * 2 - gap * Math.max(0, columns - 1)) / columns;

    return {
      columns,
      gridLeft: gridRect.left,
      gridWidth: gridRect.width,
      frameLeft: frameRect.left,
      frameWidth: frameRect.width,
      expectedWidth,
      padding,
    };
  });

  expect(layout.columns).toBeGreaterThan(1);
  expect(Math.abs(layout.frameLeft - (layout.gridLeft + layout.padding))).toBeLessThanOrEqual(2);
  expect(Math.abs(layout.frameWidth - layout.expectedWidth)).toBeLessThanOrEqual(2);
  expect(layout.frameWidth).toBeLessThan(layout.gridWidth / 2);
});

test("vertical sem rede remove a concessionária do fluxo em ComAp e DSE", async ({ page }) => {
  await login(page);

  for (const spec of [
    {
      tag: "VERTCOMAPISO",
      controller: "ComAp InteliGen 200",
      listenPort: 15111,
      modbusUnit: 73,
      rapidDeviceNum: 393,
    },
    {
      tag: "VERTDSEISO",
      controller: "DSE DSE8620 MKII",
      listenPort: 15112,
      modbusUnit: 74,
      rapidDeviceNum: 394,
    },
  ]) {
    await ensureApprovedModem(page, spec.listenPort);
    const status = await page.evaluate(async (body) => {
      const response = await fetch("/api/generators", {
        method: "POST",
        credentials: "include",
        headers: { "content-type": "application/json" },
        body: JSON.stringify({
          tag: body.tag,
          name: body.tag,
          customer: "Vertical Reference",
          site: "Vertical Lab",
          controller: body.controller,
          transport: "reverse_tcp",
          listenPort: body.listenPort,
          modbusUnit: body.modbusUnit,
          rapidDeviceNum: body.rapidDeviceNum,
          powerTopology: "genset_only",
        }),
      });
      return response.status;
    }, spec);
    expect([201, 409]).toContain(status);
  }

  await page.goto("/p/geradores");
  await openGeneratorTools(page);
  const search = page.locator('input[aria-label="Buscar gerador"]:visible').first();

  for (const spec of [
    { vendor: "comap", tag: "VERTCOMAPISO" },
    { vendor: "dse", tag: "VERTDSEISO" },
  ]) {
    await search.fill(spec.tag);
    const card = page
      .locator(`[data-controller-vendor="${spec.vendor}"]`)
      .filter({ hasText: spec.tag });
    await expect(card).toBeVisible();
    await expect(card).toHaveAttribute("data-power-topology", "genset_only");
    await expect(card.locator('svg[aria-label="Power flow horizontal sem rede"]')).toBeVisible();
    await expect(card.locator('[role="button"][aria-label^="MCB"]')).toHaveCount(0);
    await expect(card.locator('[role="button"][aria-label^="GCB"]')).toHaveCount(1);
    await expect(card.getByText("CARGA", { exact: true })).toBeVisible();
    // RCG-09 Fase 4: sem concessionária, sem medição de rede na tabela elétrica.
    await expect(card.locator(".vref-data-row").filter({ hasText: "Rede (V)" })).toHaveCount(0);
    await expect(card.locator(".vref-data-row").nth(1).locator("b")).toHaveCount(1);
  }
});

test("vertical preserva todo o conteúdo e rola a grade quando a altura é curta", async ({
  browser,
}) => {
  test.setTimeout(300_000);

  const prefix = "VFIT";
  const setupContext = await browser.newContext({ viewport: { width: 1366, height: 768 } });
  const setupPage = await setupContext.newPage();
  await login(setupPage);
  for (let index = 1; index <= 12; index += 1) {
    const response = await createGenerator(setupPage, {
      tag: prefix + String(index).padStart(2, "0"),
      controller: index % 2 === 0 ? "DSE DSE8620 MKII" : "ComAp InteliGen 200",
      listenPort: 15200 + index,
      modbusUnit: 80 + index,
      rapidDeviceNum: 410 + index,
    });
    expect([201, 409]).toContain(response);
  }
  await expect
    .poll(
      () =>
        setupPage.evaluate(async (searchPrefix) => {
          const response = await fetch("/api/generators", { credentials: "include" });
          if (!response.ok) return 0;
          const rows = (await response.json()) as Array<{ tag?: string }>;
          return rows.filter((item) => String(item.tag || "").startsWith(searchPrefix)).length;
        }, prefix),
      { timeout: 15_000 },
    )
    .toBe(12);
  await setupContext.close();

  for (const viewport of [
    { width: 390, height: 844 },
    { width: 1024, height: 768 },
    { width: 1366, height: 768 },
    { width: 1920, height: 1080 },
    { width: 3840, height: 2160 },
  ]) {
    const context = await browser.newContext({
      viewport: { width: viewport.width, height: viewport.height },
      hasTouch: viewport.width <= 1024,
      isMobile: viewport.width <= 430,
    });
    const page = await context.newPage();
    await login(page);

    await page.goto("/p/geradores", { waitUntil: "networkidle" });
    await openGeneratorTools(page);
    await expect(
      page
        .locator("button:visible")
        .filter({ hasText: /^Vertical$/ })
        .first(),
    ).toBeVisible();
    await page.locator('input[aria-label="Buscar gerador"]:visible').first().fill(prefix);
    await expect(page.locator(".vref-card-frame").first()).toBeVisible({
      timeout: 15_000,
    });

    const metrics = await page.evaluate(() => {
      const grid = document.querySelector<HTMLElement>(".generator-reference-card-grid");
      if (!grid) throw new Error("grid vertical não encontrado");
      const gridRect = grid.getBoundingClientRect();
      const frames = [...grid.querySelectorAll<HTMLElement>(".vref-card-frame")]
        .filter((element) => {
          const rect = element.getBoundingClientRect();
          return rect.width > 0 && rect.height > 0;
        })
        .map((element) => {
          const rect = element.getBoundingClientRect();
          const card = element.querySelector<HTMLElement>(".vref-card");
          return {
            left: rect.left,
            right: rect.right,
            top: rect.top,
            bottom: rect.bottom,
            width: rect.width,
            height: rect.height,
            cardOverflowHeight: card ? card.scrollHeight - card.clientHeight : 999,
            cardOverflowWidth: card ? card.scrollWidth - card.clientWidth : 999,
          };
        });
      const style = getComputedStyle(grid);
      const declaredColumns = Number.parseInt(style.getPropertyValue("--vref-columns").trim(), 10);
      const declaredRows = Number.parseInt(style.getPropertyValue("--vref-rows").trim(), 10);
      return {
        globalOverflow:
          Math.max(document.documentElement.scrollWidth, document.body.scrollWidth) - innerWidth,
        gridClientHeight: grid.clientHeight,
        gridScrollHeight: grid.scrollHeight,
        gridClientWidth: grid.clientWidth,
        gridScrollWidth: grid.scrollWidth,
        declaredColumns: Number.isFinite(declaredColumns) ? declaredColumns : 0,
        declaredRows: Number.isFinite(declaredRows) ? declaredRows : 0,
        gridRect: {
          left: gridRect.left,
          right: gridRect.right,
          top: gridRect.top,
          bottom: gridRect.bottom,
        },
        frames,
      };
    });

    expect(metrics.globalOverflow).toBeLessThanOrEqual(1);
    expect(metrics.gridScrollWidth).toBeLessThanOrEqual(metrics.gridClientWidth + 1);
    expect(metrics.gridScrollHeight).toBeGreaterThanOrEqual(metrics.gridClientHeight - 1);
    expect(metrics.frames.length).toBeGreaterThan(0);

    for (const frame of metrics.frames) {
      expect(frame.left).toBeGreaterThanOrEqual(metrics.gridRect.left - 1);
      expect(frame.right).toBeLessThanOrEqual(metrics.gridRect.right + 1);
      expect(frame.top).toBeGreaterThanOrEqual(metrics.gridRect.top - 1);
      expect(frame.width).toBeGreaterThan(0);
      expect(frame.height).toBeGreaterThan(0);
      expect(frame.cardOverflowHeight).toBeLessThanOrEqual(1);
      expect(frame.cardOverflowWidth).toBeLessThanOrEqual(1);
    }

    expect(metrics.declaredColumns).toBeGreaterThan(0);
    expect(metrics.declaredRows).toBeGreaterThan(0);
    expect(metrics.frames.length).toBeLessThanOrEqual(
      metrics.declaredColumns * metrics.declaredRows,
    );

    if (viewport.width === 1920) {
      expect(metrics.frames.length).toBeGreaterThanOrEqual(5);
      expect(metrics.declaredColumns).toBeGreaterThanOrEqual(5);
      expect(Math.min(...metrics.frames.map((frame) => frame.width))).toBeGreaterThanOrEqual(280);
      expect(Math.min(...metrics.frames.map((frame) => frame.height))).toBeGreaterThanOrEqual(795);
    }

    if (viewport.width === 3840) {
      expect(metrics.frames.length).toBeGreaterThanOrEqual(10);
      expect(metrics.declaredColumns).toBeGreaterThanOrEqual(10);
      expect(Math.min(...metrics.frames.map((frame) => frame.width))).toBeGreaterThanOrEqual(280);
      expect(Math.max(...metrics.frames.map((frame) => frame.width))).toBeLessThanOrEqual(345);
    }

    await context.close();
  }
});

test("vertical não infere GCB pela carga e valida matriz START/STOP de feedback", async ({
  page,
}) => {
  await login(page);
  expect([201, 409]).toContain(
    await createGenerator(page, {
      tag: "VERTTRUTH",
      controller: "DSE DSE8620 MKII",
      listenPort: 15120,
      modbusUnit: 93,
      rapidDeviceNum: 700,
    }),
  );
  const response = await page.request.get("/api/generators");
  expect(response.ok()).toBe(true);
  const rows = await response.json();
  expect(rows.some((gen: Record<string, unknown>) => gen.tag === "VERTTRUTH")).toBe(true);
  let simulatedRpm = 0;
  await page.route("**/api/generators", async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    await route.fulfill({
      json: rows.map((gen: Record<string, unknown>) =>
        gen.tag === "VERTTRUTH"
          ? {
              ...gen,
              status: "online",
              // R95 (RCG-08): comando só com prova positiva de comunicação.
              communicating: true,
              communication: "online",
              telemetryStale: false,
              powerTopology: "genset_only",
              metrics: { rpm: simulatedRpm, power_kw: 50, current_l1: 20, voltage_l1: 220 },
              definedMetrics: ["rpm", "power_kw", "current_l1", "voltage_l1"],
              capabilities: { start: true, stop: true },
            }
          : gen,
      ),
    });
  });

  // Fixture commands are intercepted; no request reaches the industrial executor.
  const startResponses: Array<{ status?: number; json: Record<string, unknown> }> = [
    {
      json: {
        ok: false,
        accepted: false,
        feedback_confirmed: false,
        state: "rejected",
        reason: "START rejeitado pela controladora",
      },
    },
    {
      json: {
        ok: true,
        accepted: true,
        feedback_confirmed: false,
        state: "accepted",
        reason: "START sem confirmação física",
      },
    },
    {
      json: {
        ok: true,
        accepted: true,
        feedback_confirmed: true,
        state: "confirmed",
        reason: "START confirmado pelo controlador",
      },
    },
  ];
  await page.route("**/api/generators/*/commands/start", (route) => {
    const next = startResponses.shift() ?? {
      status: 500,
      json: { detail: "Erro HTTP START" },
    };
    if (next.json.ok === true && next.json.feedback_confirmed === true) {
      simulatedRpm = 1800;
    }
    return route.fulfill({ status: next.status ?? 200, json: next.json });
  });

  const stopResponses: Array<{ status?: number; json: Record<string, unknown> }> = [
    {
      status: 500,
      json: { detail: "Falha HTTP no STOP" },
    },
    {
      json: {
        ok: false,
        accepted: true,
        feedback_confirmed: false,
        state: "failed",
        reason: "STOP sem confirmação no prazo",
      },
    },
    {
      json: {
        ok: true,
        accepted: true,
        feedback_confirmed: true,
        state: "confirmed",
        reason: "STOP confirmado pelo controlador",
      },
    },
  ];
  await page.route("**/api/generators/*/commands/stop", (route) => {
    const next = stopResponses.shift() ?? {
      status: 500,
      json: { detail: "Erro HTTP STOP" },
    };
    if (next.json.ok === true && next.json.feedback_confirmed === true) {
      simulatedRpm = 0;
    }
    return route.fulfill({ status: next.status ?? 200, json: next.json });
  });

  await page.goto("/p/geradores");
  await openGeneratorTools(page);
  await page.locator('input[aria-label="Buscar gerador"]:visible').first().fill("VERTTRUTH");
  const card = page.locator('[data-controller-vendor="dse"]').filter({ hasText: "VERTTRUTH" });
  await expect(card).toHaveAttribute("data-gcb-state-source", "unknown");
  await page.clock.install();

  const feedback = card.locator("[data-command-tone]");

  // 1. START rejeitado explícito (accepted: false, state: "rejected") -> erro persistente > 4000 ms
  page.once("dialog", (dialog) => dialog.accept());
  await card.getByRole("button", { name: "START", exact: true }).click();
  await expect(feedback).toContainText("START rejeitado pela controladora");
  await expect(feedback).toHaveAttribute("data-command-tone", "error");
  await page.clock.fastForward(4500);
  await expect(feedback).toHaveCount(1);
  await feedback.getByRole("button", { name: "Fechar aviso de comando" }).click();
  await expect(feedback).toHaveCount(0);

  // 2. START aceito sem confirmação física (ok: true, feedback_confirmed: false) -> warning persistente > 4000 ms
  page.once("dialog", (dialog) => dialog.accept());
  await card.getByRole("button", { name: "START", exact: true }).click();
  await expect(feedback).toContainText("START sem confirmação física");
  await expect(feedback).toHaveAttribute("data-command-tone", "warning");
  await page.clock.fastForward(4500);
  await expect(feedback).toHaveCount(1);
  await feedback.getByRole("button", { name: "Fechar aviso de comando" }).click();
  await expect(feedback).toHaveCount(0);

  // 3. START confirmado (ok: true, feedback_confirmed: true) -> success que expira após 4000 ms e liga o motor (rpm=1800)
  page.once("dialog", (dialog) => dialog.accept());
  await card.getByRole("button", { name: "START", exact: true }).click();
  await expect(feedback).toContainText("START confirmado pelo controlador");
  await expect(feedback).toHaveAttribute("data-command-tone", "success");
  await page.clock.fastForward(4200);
  await expect(feedback).toHaveCount(0);

  // 4. STOP com erro HTTP 500 -> erro persistente > 4000 ms
  page.once("dialog", (dialog) => dialog.accept());
  await card.getByRole("button", { name: "STOP", exact: true }).click();
  await expect(feedback).toContainText("Falha HTTP no STOP");
  await expect(feedback).toHaveAttribute("data-command-tone", "error");
  await page.clock.fastForward(4500);
  await expect(feedback).toHaveCount(1);
  await feedback.getByRole("button", { name: "Fechar aviso de comando" }).click();
  await expect(feedback).toHaveCount(0);

  // 5. STOP sem confirmação (ok: false, state: "failed") -> erro persistente > 4000 ms
  page.once("dialog", (dialog) => dialog.accept());
  await card.getByRole("button", { name: "STOP", exact: true }).click();
  await expect(feedback).toContainText("STOP sem confirmação no prazo");
  await expect(feedback).toHaveAttribute("data-command-tone", "error");
  await page.clock.fastForward(4500);
  await expect(feedback).toHaveCount(1);
  await feedback.getByRole("button", { name: "Fechar aviso de comando" }).click();
  await expect(feedback).toHaveCount(0);

  // 6. STOP confirmado (ok: true, feedback_confirmed: true) -> success que expira após 4000 ms
  page.once("dialog", (dialog) => dialog.accept());
  await card.getByRole("button", { name: "STOP", exact: true }).click();
  await expect(feedback).toContainText("STOP confirmado pelo controlador");
  await expect(feedback).toHaveAttribute("data-command-tone", "success");
  await page.clock.fastForward(4200);
  await expect(feedback).toHaveCount(0);

  await page.unrouteAll({ behavior: "wait" });
});

test("card vertical exibe erro de alarmes em HTTP 503 e limpa ao recuperar", async ({ page }) => {
  await login(page);
  let alarmsShouldFail = true;
  await page.route("**/api/industrial/alarms*", async (route) => {
    if (alarmsShouldFail) {
      await route.fulfill({
        status: 503,
        json: { detail: "Serviço de alarmes indisponível" },
      });
      return;
    }
    await route.fulfill({ status: 200, json: [] });
  });

  await page.goto("/p/geradores");
  const card = page.locator("article.vref-card").first();
  await expect(card).toBeVisible();

  const alarmBanner = card.locator('[data-alarms-error="true"]');
  await expect(alarmBanner).toBeVisible();
  await expect(alarmBanner).toContainText("Serviço de alarmes indisponível");

  alarmsShouldFail = false;
  await page.evaluate(() => {
    document.dispatchEvent(new Event("visibilitychange"));
  });
  await expect(alarmBanner).toHaveCount(0);
  await page.unrouteAll({ behavior: "wait" });
});

test("card vertical trata state=in_progress como aviso e bloqueia repetição durante cooldown", async ({
  page,
}) => {
  await login(page);
  expect([201, 409]).toContain(
    await createGenerator(page, {
      tag: "VERTINPROG",
      controller: "DSE DSE8620 MKII",
      listenPort: 15121,
      modbusUnit: 94,
      rapidDeviceNum: 701,
    }),
  );
  const response = await page.request.get("/api/generators");
  expect(response.ok()).toBe(true);
  const rows = await response.json();
  let simulatedRpm = 0;
  await page.route("**/api/generators", async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    await route.fulfill({
      json: rows.map((gen: Record<string, unknown>) =>
        gen.tag === "VERTINPROG"
          ? {
              ...gen,
              status: "online",
              // R95 (RCG-08): comando só com prova positiva de comunicação; o backend real
              // devolve communicating=false para o cadastro sem Rapid.
              communicating: true,
              communication: "online",
              telemetryStale: false,
              powerTopology: "genset_only",
              metrics: { rpm: simulatedRpm, power_kw: 0, current_l1: 0, voltage_l1: 0 },
              definedMetrics: ["rpm", "power_kw", "current_l1", "voltage_l1"],
              capabilities: { start: true, stop: true },
            }
          : gen,
      ),
    });
  });

  await page.route("**/api/generators/*/commands/start", (route) =>
    route.fulfill({
      json: {
        ok: false,
        accepted: true,
        feedback_confirmed: false,
        state: "in_progress",
        reason: "START em andamento, aguarde — não repita",
      },
    }),
  );
  await page.route("**/api/generators/*/commands/stop", (route) =>
    route.fulfill({
      json: {
        ok: false,
        accepted: true,
        feedback_confirmed: false,
        state: "in_progress",
        reason: "STOP em andamento, aguarde — não repita",
      },
    }),
  );

  const created = rows.find((gen: Record<string, unknown>) => gen.tag === "VERTINPROG") as
    { id: string } | undefined;
  expect(created?.id).toBeTruthy();

  await page.clock.install();

  // 1. START in_progress na tela de DETALHE -> aviso + botão START desabilitado
  await page.goto(`/p/geradores/${created!.id}`);
  const detailStartBtn = page.getByRole("button", { name: "START", exact: true });
  await expect(detailStartBtn).toBeEnabled();
  page.once("dialog", (dialog) => dialog.accept());
  await detailStartBtn.click();
  await expect(page.locator('[data-command-tone="warning"]')).toContainText(
    "START em andamento, aguarde — não repita",
  );
  await expect(detailStartBtn).toBeDisabled();

  // 2. Navega para o CARD do mesmo gerador -> aviso e bloqueio PERSISTEM entre telas
  await page.goto("/p/geradores");
  await openGeneratorTools(page);
  await page.locator('input[aria-label="Buscar gerador"]:visible').first().fill("VERTINPROG");
  const card = page.locator('[data-controller-vendor="dse"]').filter({ hasText: "VERTINPROG" });
  await expect(card).toBeVisible();
  const feedback = card.locator("[data-command-tone]");
  const startBtn = card.getByRole("button", { name: "START", exact: true });
  const stopBtn = card.getByRole("button", { name: "STOP", exact: true });
  await expect(feedback).toContainText("START em andamento, aguarde — não repita");
  await expect(feedback).toHaveAttribute("data-command-tone", "warning");
  await expect(startBtn).toBeDisabled();

  // 3. Remonta o DETALHE -> bloqueio e aviso ainda preservados (sessionStorage + timestamp absoluto)
  await page.goto(`/p/geradores/${created!.id}`);
  await expect(page.getByRole("button", { name: "START", exact: true })).toBeDisabled();
  await expect(page.locator('[data-command-tone="warning"]')).toContainText(
    "START em andamento, aguarde — não repita",
  );

  // 4. Volta ao CARD, avança 60 s -> cooldown expira e START volta a habilitar
  await page.goto("/p/geradores");
  await openGeneratorTools(page);
  await page.locator('input[aria-label="Buscar gerador"]:visible').first().fill("VERTINPROG");
  await expect(startBtn).toBeDisabled();
  await page.clock.fastForward(61000);
  await expect(startBtn).toBeEnabled();

  // 5. Motor passa a operar (rpm=1800) e STOP -> in_progress no CARD: aviso + STOP desabilitado
  simulatedRpm = 1800;
  await page.clock.fastForward(15200);
  await expect(stopBtn).toBeEnabled();
  page.once("dialog", (dialog) => dialog.accept());
  await stopBtn.click();
  await expect(feedback).toContainText("STOP em andamento, aguarde — não repita");
  await expect(feedback).toHaveAttribute("data-command-tone", "warning");
  await expect(stopBtn).toBeDisabled();

  // 6. Quando telemetria confirma motor parado (rpm=0), cooldown libera antes dos 60 s
  simulatedRpm = 0;
  await page.clock.fastForward(15200);
  await expect(startBtn).toBeEnabled();

  await page.unrouteAll({ behavior: "wait" });
});

// RCG-08 Q01 rev 105 (P0): o botão de comando, no CARD e no DETALHE, segue commandAvailability.
// Com status=online e RPM conhecido, qualquer sinal negativo ou ausente de comunicação bloqueia
// START/STOP; só a prova positiva (communicating=true, communication=online, não stale) habilita.
test("card e detalhe bloqueiam comando nos conflitos de comunicação com status online", async ({
  page,
}) => {
  await login(page);
  expect(201).toBe(
    await createGenerator(page, {
      tag: "VERTGATE",
      controller: "DSE DSE8620 MKII",
      listenPort: 15131,
      modbusUnit: 95,
      rapidDeviceNum: 702,
    }),
  );
  const rows = await (await page.request.get("/api/generators")).json();
  const created = rows.find((gen: Record<string, unknown>) => gen.tag === "VERTGATE") as
    { id: string } | undefined;
  expect(created?.id).toBeTruthy();

  let scenario: Record<string, unknown> = {};
  await page.route("**/api/generators", async (route) => {
    if (route.request().method() !== "GET") return route.continue();
    await route.fulfill({
      json: rows.map((gen: Record<string, unknown>) => {
        if (gen.tag !== "VERTGATE") return gen;
        const merged: Record<string, unknown> = {
          ...gen,
          status: "online",
          telemetryStale: false,
          powerTopology: "genset_only",
          metrics: { rpm: 0, power_kw: 0, current_l1: 0, voltage_l1: 0 },
          definedMetrics: ["rpm", "power_kw", "current_l1", "voltage_l1"],
          capabilities: { start: true, stop: true },
          ...scenario,
        };
        for (const [key, value] of Object.entries(scenario)) {
          if (value === undefined) delete merged[key];
        }
        return merged;
      }),
    });
  });

  const cases: Array<{ name: string; patch: Record<string, unknown>; enabled: boolean }> = [
    {
      name: "communicating=false",
      patch: { communicating: false, communication: "online" },
      enabled: false,
    },
    {
      name: "communication=offline",
      patch: { communicating: true, communication: "offline" },
      enabled: false,
    },
    {
      name: "communication=degraded",
      patch: { communicating: true, communication: "degraded" },
      enabled: false,
    },
    {
      name: "communication=nao_configurado",
      patch: { communicating: true, communication: "nao_configurado" },
      enabled: false,
    },
    {
      name: "stale",
      patch: { communicating: true, communication: "online", telemetryStale: true },
      enabled: false,
    },
    {
      name: "comunicação ausente",
      patch: { communicating: undefined, communication: undefined },
      enabled: false,
    },
    {
      name: "prova positiva",
      patch: { communicating: true, communication: "online" },
      enabled: true,
    },
  ];

  for (const item of cases) {
    scenario = item.patch;
    await page.goto("/p/geradores");
    await openGeneratorTools(page);
    await page.locator('input[aria-label="Buscar gerador"]:visible').first().fill("VERTGATE");
    const card = page.locator('[data-controller-vendor="dse"]').filter({ hasText: "VERTGATE" });
    await expect(card, item.name).toBeVisible();
    const cardStart = card.getByRole("button", { name: "START", exact: true });
    if (item.enabled) await expect(cardStart, `card: ${item.name}`).toBeEnabled();
    else await expect(cardStart, `card: ${item.name}`).toBeDisabled();
    await expect(
      card.getByRole("button", { name: "STOP", exact: true }),
      `card: ${item.name}`,
    ).toBeDisabled();

    await page.goto(`/p/geradores/${created!.id}`);
    const detailStart = page.getByRole("button", { name: "START", exact: true });
    if (item.enabled) await expect(detailStart, `detalhe: ${item.name}`).toBeEnabled();
    else await expect(detailStart, `detalhe: ${item.name}`).toBeDisabled();
  }
});
