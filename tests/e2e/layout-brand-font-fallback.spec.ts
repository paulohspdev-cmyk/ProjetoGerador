import { expect, test, type Browser } from "@playwright/test";

// RCG-08 F08-03 (CI do #397): a marca da barra lateral cabia só com "Segoe UI" (Windows),
// com 1 px de folga. No Linux do CI a pilha de fontes cai em Liberation Sans (métrica da
// Arial) e "RC GERADORES" saía cortado a 1920 e 1366px. Aqui a marca é medida com as fontes
// de reserva da pilha, forçadas: Arial (= Liberation Sans no Linux) e Verdana (largura da
// DejaVu Sans, o pior caso). O mesmo teste roda igual no Windows e no Linux.
const adminEmail = process.env.E2E_ADMIN_EMAIL || "";
const adminPassword = process.env.E2E_ADMIN_PASSWORD || "";

async function brandTruncated(browser: Browser, width: number, font: string) {
  const context = await browser.newContext({ viewport: { width, height: 900 } });
  const page = await context.newPage();
  await page.goto("/login");
  await page.getByLabel("E-mail").fill(adminEmail);
  await page.locator('input[aria-label="Senha"]').fill(adminPassword);
  await page.getByRole("button", { name: "Entrar" }).click();
  await expect(page).not.toHaveURL(/\/login$/);
  await page.goto("/", { waitUntil: "networkidle" });
  await page.addStyleTag({ content: `body, body * { font-family: ${font} !important; }` });
  await expect(page.locator(".rc-sidebar-brand-title")).toBeVisible();
  const cut = await page
    .locator(".rc-sidebar-brand-title, .rc-sidebar-brand-sub")
    .evaluateAll((els) =>
      els
        .filter((el) => (el as HTMLElement).offsetParent !== null)
        .filter((el) => (el as HTMLElement).scrollWidth > (el as HTMLElement).clientWidth + 1)
        .map((el) => (el.textContent || "").trim()),
    );
  await context.close();
  return cut;
}

for (const width of [1920, 1366]) {
  for (const font of ["Arial", "Verdana"]) {
    test(`marca sem corte com a fonte de reserva ${font} em ${width}px`, async ({ browser }) => {
      expect(await brandTruncated(browser, width, font)).toEqual([]);
    });
  }
}
