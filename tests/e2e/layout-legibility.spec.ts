import { expect, test, type Browser, type Page } from "@playwright/test";

// RCG-08 Fase 08: texto cortado e sobreposição nas larguras da missão.
const adminEmail = process.env.E2E_ADMIN_EMAIL || "";
const adminPassword = process.env.E2E_ADMIN_PASSWORD || "";

async function pageAt(browser: Browser, width: number): Promise<Page> {
  const context = await browser.newContext({
    viewport: { width, height: width <= 430 ? 844 : 900 },
    isMobile: width <= 430,
    hasTouch: width <= 430,
  });
  const page = await context.newPage();
  await page.goto("/login");
  await page.getByLabel("E-mail").fill(adminEmail);
  await page.locator('input[aria-label="Senha"]').fill(adminPassword);
  await page.getByRole("button", { name: "Entrar" }).click();
  await expect(page).not.toHaveURL(/\/login$/);
  return page;
}

const truncated = (page: Page, selector: string) =>
  page.locator(selector).evaluateAll((els) =>
    els
      .filter((el) => (el as HTMLElement).offsetParent !== null)
      .filter((el) => (el as HTMLElement).scrollWidth > (el as HTMLElement).clientWidth + 1)
      .map((el) => (el.textContent || "").trim()),
  );

// Diagnóstico (RCG-08 F08-03): registra a fonte que o navegador realmente usou na marca e o
// espaço medido, para o log do CI mostrar a fonte real da pilha no Linux. Não muda asserção.
async function logBrandFont(page: Page, width: number) {
  const cdp = await page.context().newCDPSession(page);
  await cdp.send("DOM.enable");
  await cdp.send("CSS.enable");
  const { root } = await cdp.send("DOM.getDocument", { depth: -1 });
  const parts: string[] = [];
  for (const selector of [".rc-sidebar-brand-title", ".rc-sidebar-brand-sub"]) {
    const { nodeId } = await cdp.send("DOM.querySelector", { nodeId: root.nodeId, selector });
    if (!nodeId) continue;
    const { fonts } = await cdp.send("CSS.getPlatformFontsForNode", { nodeId });
    const size = await page
      .locator(selector)
      .evaluate((el) => `${el.clientWidth}/${el.scrollWidth}px`);
    parts.push(`${selector}=${fonts.map((font) => font.familyName).join(", ")} (${size})`);
  }
  await cdp.detach();
  const line = `${width}px | ${parts.join("; ")}`;
  console.log(`[fonte real da marca] ${line}`);
  test.info().annotations.push({ type: "fonte-real-da-marca", description: line });
}

for (const width of [1920, 1366, 1024]) {
  test(`marca e rótulos do Trabalho pendente sem corte em ${width}px`, async ({ browser }) => {
    const page = await pageAt(browser, width);
    await page.goto("/", { waitUntil: "networkidle" });
    await logBrandFont(page, width);
    expect(await truncated(page, ".rc-sidebar-brand-title, .rc-sidebar-brand-sub")).toEqual([]);
    expect(await truncated(page, "[data-work-label]")).toEqual([]);
    await expect(page.locator("[data-work-label]")).toHaveCount(4);
    // rótulo e número não podem se encostar ("Planejadas0")
    const touching = await page.locator("[data-work-label]").evaluateAll((labels) =>
      labels
        .map((label) => {
          const value = label.closest("div")?.querySelector("[data-work-value]");
          if (!value) return "sem valor: " + label.textContent;
          const a = label.getBoundingClientRect();
          const b = value.getBoundingClientRect();
          const ix = Math.min(a.right, b.right) - Math.max(a.left, b.left);
          const iy = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
          return ix > -2 && iy > -2 ? (label.textContent || "").trim() : "";
        })
        .filter(Boolean),
    );
    expect(touching, "rótulo encostado no número").toEqual([]);
    await page.context().close();
  });
}

for (const width of [1024, 768, 390, 360]) {
  test(`aviso de falha parcial não cobre os indicadores em ${width}px`, async ({ browser }) => {
    const page = await pageAt(browser, width);
    await page.route("**/api/system/health", (route) => route.fulfill({ status: 503, json: {} }));
    await page.goto("/", { waitUntil: "networkidle" });
    const toast = page.locator(".rc-decision-toast");
    await expect(toast).toBeVisible();
    const box = await toast.boundingBox();
    const covered = await page
      .locator(".rc-decision-screen section, .rc-decision-screen article")
      .evaluateAll(
        (els, t) =>
          els
            .filter((el) => !el.contains(document.querySelector(".rc-decision-toast")))
            .map((el) => el.getBoundingClientRect())
            .filter(
              (r) =>
                r.width > 0 &&
                t &&
                Math.min(r.right, t.x + t.width) - Math.max(r.left, t.x) > 4 &&
                Math.min(r.bottom, t.y + t.height) - Math.max(r.top, t.y) > 4,
            ).length,
        box,
      );
    expect(covered, "aviso sobre os indicadores").toBe(0);
    await page.context().close();
  });
}
