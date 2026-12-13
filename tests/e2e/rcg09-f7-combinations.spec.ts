import { expect, test, type Page } from "@playwright/test";

import { ensureApprovedModem } from "./modem-fixture";

// RCG-09 Fase 7: as 8 combinações pelo formulário real (DSE/ComAp x POR PORTA/POR IP x com/sem
// rede). Depois de salvar, o diálogo mostra a ativação em 7 passos e nunca "Online" só por ter
// salvado; o cadastro guarda o transporte e a topologia respondidos.
const adminEmail = process.env.E2E_ADMIN_EMAIL || "";
const adminPassword = process.env.E2E_ADMIN_PASSWORD || "";

async function login(page: Page) {
  await page.goto("/login");
  await page.getByLabel("E-mail").fill(adminEmail);
  await page.locator('input[aria-label="Senha"]').fill(adminPassword);
  await page.getByRole("button", { name: "Entrar" }).click();
  await expect(page).not.toHaveURL(/\/login$/);
}

type Row = {
  id: string;
  name?: string;
  transport?: string;
  listenPort?: number;
  powerTopology?: string;
};

const listGenerators = (page: Page) =>
  page.evaluate(async () => {
    const response = await fetch("/api/generators", { credentials: "include" });
    return (await response.json()) as Row[];
  });

const COMBINATIONS = ["DSE GenComm Genset", "InteliGen 200"].flatMap((controller) =>
  (["porta", "ip"] as const).flatMap((mode) =>
    (["sim", "nao"] as const).map((mains) => ({ controller, mode, mains })),
  ),
);

test("8 combinações: cadastro real, ativação em 7 passos, sem sucesso falso", async ({ page }) => {
  test.setTimeout(300_000);
  await login(page);
  const run = Date.now().toString(36).slice(-5);
  const existing = await listGenerators(page);
  let nextPort =
    Math.max(
      16000,
      ...existing
        .filter((item) => item.transport === "reverse_tcp")
        .map((item) => Number(item.listenPort || 0)),
    ) + 1;
  const ipBase = Number.parseInt(run, 36) % 200;

  for (const [index, combo] of COMBINATIONS.entries()) {
    const name = `F7 ${run} ${combo.controller} ${combo.mode} ${combo.mains}`;
    const port = combo.mode === "porta" ? nextPort++ : 0;
    if (port) await ensureApprovedModem(page, port);
    await page.goto("/p/geradores");
    await page
      .getByRole("button", { name: /Adicionar gerador/i })
      .first()
      .click();
    const dialog = page.getByRole("dialog");
    await expect(dialog).toBeVisible();
    await dialog.getByLabel("Nome do gerador").fill(name);
    await dialog.getByLabel("Unidade").fill("F7 Site");
    await dialog.getByLabel("Controladora").selectOption(combo.controller);
    await dialog.getByRole("button", { name: combo.mains === "sim" ? /^SIM/ : /^NÃO/ }).click();
    await dialog.getByRole("button", { name: /Continuar/i }).click();

    if (combo.mode === "porta") {
      await dialog.getByRole("button", { name: /POR PORTA/ }).click();
      const modem = dialog.getByLabel("Modem aprovado");
      const value = await modem
        .locator("option", { hasText: `TCP ${port}` })
        .first()
        .getAttribute("value");
      expect(value, `modem da porta ${port}`).toBeTruthy();
      await modem.selectOption(value ?? "");
    } else {
      await dialog.getByRole("button", { name: /POR IP/ }).click();
      await dialog.getByLabel("IP da controladora").fill(`10.97.${ipBase}.${index + 10}`);
    }
    await dialog.getByRole("button", { name: /Continuar/i }).click();
    await expect(dialog.getByRole("heading", { name: "Confirmar cadastro" })).toBeVisible();
    await dialog.locator('[data-rc-register-confirm="true"]').click();

    // salvo: o diálogo continua aberto com os 7 passos e um estado que não é Online
    const panel = dialog.getByRole("region", { name: "Ativação do gerador" });
    await expect(panel).toBeVisible();
    await expect(panel.locator("[data-step-status]")).toHaveCount(7);
    await expect(panel.locator("li").first()).toHaveAttribute("data-step-status", "done");
    const state = await panel.getAttribute("data-activation-state");
    expect(["provisionando", "aguardando_comunicacao", "falha_configuracao"], name).toContain(
      state,
    );
    await expect(panel.getByText("Online", { exact: true })).toHaveCount(0);

    const saved = (await listGenerators(page)).find((item) => item.name === name);
    expect(saved, name).toBeTruthy();
    expect(saved?.transport).toBe(combo.mode === "porta" ? "reverse_tcp" : "modbus_tcp_direct");
    expect(saved?.powerTopology).toBe(combo.mains === "sim" ? "mains_genset" : "genset_only");

    // fechar não cancela nem duplica
    await dialog.getByRole("button", { name: /^(Fechar|Tentar configuração novamente)$/ }).click();
    if (state !== "falha_configuracao") await expect(dialog).toBeHidden();
    expect((await listGenerators(page)).filter((item) => item.name === name)).toHaveLength(1);
  }
});
