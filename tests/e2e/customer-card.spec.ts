import { expect, test } from "@playwright/test";

test("cliente no celular recebe somente o card Vertical em leitura", async ({ page }) => {
  await page.setViewportSize({ width: 375, height: 812 });
  const metrics = {
    rpm: 1800,
    frequency: 60,
    power_kw: 56,
    fuel_level: 73,
    run_hours: 243,
    battery_voltage: 26,
    oil_pressure: 4,
    coolant_temperature: 78,
    voltage_l1: 220,
    voltage_l2: 219,
    voltage_l3: 220,
    current_l1: 95,
    current_l2: 96,
    current_l3: 94,
    gcb_closed: 1,
  };
  const card = {
    id: "G-043",
    tag: "G-043",
    controller: "ComAp",
    powerTopology: "genset_only",
    communication: "online",
    communicating: true,
    status: "online",
    metrics,
    definedMetrics: Object.keys(metrics),
    metricUnits: { fuel_level: "%", oil_pressure: "bar", coolant_temperature: "°C" },
    nominalPower: 100,
    nominalPowerSource: "cadastral",
    mains: {},
    gen: {},
    gcb: true,
  };
  const other: string[] = [];
  await page.route("**/api/**", async (route) => {
    const path = new URL(route.request().url()).pathname;
    if (path === "/api/auth/me")
      return route.fulfill({
        json: { id: "cliente", role: "cliente", active: true, name: "Teste" },
      });
    if (path === "/api/customer/generators")
      return route.fulfill({ json: [{ tag: card.tag, endDate: "2030-12-31", alarms: 0, card }] });
    other.push(path);
    return route.fulfill({ status: 403 });
  });
  await page.goto("/cliente");
  const view = page.locator(".vref-card");
  await expect(view).toHaveCount(1);
  await expect(view).toContainText("G-043");
  await expect(view).toContainText("31/12/2030");
  await expect(view.locator(".vref-gauges")).toBeVisible();
  await expect(view.locator(".vref-flow")).toBeVisible();
  await expect(view.locator(".vref-alarms")).toBeVisible();
  await expect(view.locator("button,a[href],[role=button]")).toHaveCount(0);
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth)).toBe(true);
  expect(other).toEqual([]);
});
