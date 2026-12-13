import { expect, test, type Browser, type Page } from "@playwright/test";

// RCG-08 F08-03 (CI do #397): a marca da barra lateral cabia só com "Segoe UI" (Windows),
// com 1 px de folga, e saía cortada a 1920 e 1366px no Linux do CI.
//
// Ambiente de referência (decisão do M01, Q01 rev 132): o Linux do CI. A pilha de fontes do
// produto ("Segoe UI Variable Text", "Segoe UI", Roboto, Helvetica, Arial, system-ui,
// sans-serif) cai lá em Liberation Sans (pelo alias de Arial/Helvetica) ou em DejaVu Sans
// (sans-serif genérico, a mais larga). Por isso o teste pede essas duas fontes PELO NOME. O
// log do CI do #398 mostrou que nomes sem a fonte instalada caem em outra fonte ("Verdana"
// virou Liberation Serif), então nenhum nome substituto é usado.
//
// Cada caso registra a fonte realmente usada pelo navegador (CDP CSS.getPlatformFontsForNode).
// No CI (variável CI), a fonte usada tem de ser a pedida; senão o caso falha. Fora do CI, a
// máquina pode não ter a fonte (o Windows não tem nenhuma das duas): o caso é pulado e o
// motivo fica registrado, em vez de medir outra fonte. Nenhuma fonte é empacotada no produto.
const adminEmail = process.env.E2E_ADMIN_EMAIL || "";
const adminPassword = process.env.E2E_ADMIN_PASSWORD || "";
const REFERENCE_FONTS = ["Liberation Sans", "DejaVu Sans"];

async function renderedFonts(page: Page, selector: string) {
  const cdp = await page.context().newCDPSession(page);
  await cdp.send("DOM.enable");
  await cdp.send("CSS.enable");
  const { root } = await cdp.send("DOM.getDocument", { depth: -1 });
  const { nodeId } = await cdp.send("DOM.querySelector", { nodeId: root.nodeId, selector });
  const { fonts } = await cdp.send("CSS.getPlatformFontsForNode", { nodeId });
  await cdp.detach();
  return fonts.map((font) => font.familyName);
}

async function measureBrand(browser: Browser, width: number, font: string) {
  const context = await browser.newContext({ viewport: { width, height: 900 } });
  const page = await context.newPage();
  await page.goto("/login");
  await page.getByLabel("E-mail").fill(adminEmail);
  await page.locator('input[aria-label="Senha"]').fill(adminPassword);
  await page.getByRole("button", { name: "Entrar" }).click();
  await expect(page).not.toHaveURL(/\/login$/);
  await page.goto("/", { waitUntil: "networkidle" });
  await page.addStyleTag({ content: `body, body * { font-family: "${font}" !important; }` });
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

for (const width of [1920, 1366, 1024]) {
  for (const font of REFERENCE_FONTS) {
    test(`marca sem corte com ${font} (fonte de reserva do Linux do CI) em ${width}px`, async ({
      browser,
    }) => {
      const { cut, used } = await measureBrand(browser, width, font);
      const line = `pedida=${font} ${width}px | usada: título=${used.title.join(", ")}; subtítulo=${used.sub.join(", ")}`;
      console.log(`[fonte da marca] ${line}`);
      test.info().annotations.push({ type: "fonte-usada", description: line });
      // Q01 rev 134: every() de lista vazia é true. Sem fonte informada pelo navegador não há
      // prova; o caso falha em qualquer máquina, antes de comparar.
      expect(
        used.title.length,
        `o navegador não informou a fonte do título: ${line}`,
      ).toBeGreaterThan(0);
      expect(
        used.sub.length,
        `o navegador não informou a fonte do subtítulo: ${line}`,
      ).toBeGreaterThan(0);
      const exact = [...used.title, ...used.sub].every((name) => name === font);
      if (!process.env.CI && !exact) {
        test.skip(true, `fonte ${font} ausente nesta máquina (${line}); o CI é a referência`);
      }
      expect(exact, `o CI precisa medir a própria ${font}: ${line}`).toBe(true);
      expect(cut).toEqual([]);
    });
  }
}
