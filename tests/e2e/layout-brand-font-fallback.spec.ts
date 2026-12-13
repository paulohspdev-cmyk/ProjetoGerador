import { expect, test, type Browser, type Page } from "@playwright/test";

// RCG-08 F08-03 (CI do #397): a marca da barra lateral cabia só com "Segoe UI" (Windows),
// com 1 px de folga, e saía cortada a 1920 e 1366px no Linux do CI.
//
// Ambiente de referência (decisão do M01, Q01 rev 132): o Linux do CI. Lá, os nomes forçados
// abaixo são resolvidos pelo fontconfig para as fontes de reserva da pilha: "Arial" ->
// Liberation Sans e "Verdana" -> DejaVu Sans (a mais larga). O teste NÃO é independente do
// sistema operacional: o navegador usa a fonte que o host tem. No Windows, Arial e Verdana
// são as próprias fontes do sistema, de largura parecida (aproximação, não prova). Nenhuma
// fonte é empacotada no produto. Por isso cada caso registra no log e nas anotações a fonte
// realmente usada pelo navegador (CDP CSS.getPlatformFontsForNode): o log do CI prova o que
// foi medido.
const adminEmail = process.env.E2E_ADMIN_EMAIL || "";
const adminPassword = process.env.E2E_ADMIN_PASSWORD || "";

async function renderedFonts(page: Page, selector: string) {
  const cdp = await page.context().newCDPSession(page);
  await cdp.send("DOM.enable");
  await cdp.send("CSS.enable");
  const { root } = await cdp.send("DOM.getDocument", { depth: -1 });
  const { nodeId } = await cdp.send("DOM.querySelector", { nodeId: root.nodeId, selector });
  const { fonts } = await cdp.send("CSS.getPlatformFontsForNode", { nodeId });
  await cdp.detach();
  return fonts.map((font) => `${font.familyName} (${font.glyphCount} glifos)`).join(", ");
}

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
  const used = {
    title: await renderedFonts(page, ".rc-sidebar-brand-title"),
    sub: await renderedFonts(page, ".rc-sidebar-brand-sub"),
  };
  const cut = await page
    .locator(".rc-sidebar-brand-title, .rc-sidebar-brand-sub")
    .evaluateAll((els) =>
      els
        .filter((el) => (el as HTMLElement).offsetParent !== null)
        .filter((el) => (el as HTMLElement).scrollWidth > (el as HTMLElement).clientWidth + 1)
        .map((el) => (el.textContent || "").trim()),
    );
  await context.close();
  return { cut, used };
}

for (const width of [1920, 1366]) {
  for (const font of ["Arial", "Verdana"]) {
    test(`marca sem corte com a fonte de reserva ${font} em ${width}px`, async ({ browser }) => {
      const { cut, used } = await brandTruncated(browser, width, font);
      const line = `pedida=${font} ${width}px | usada: título=${used.title}; subtítulo=${used.sub}`;
      console.log(`[fonte da marca] ${line}`);
      test.info().annotations.push({ type: "fonte-usada", description: line });
      expect(used.title, "o navegador precisa informar a fonte usada").not.toBe("");
      expect(cut).toEqual([]);
    });
  }
}
