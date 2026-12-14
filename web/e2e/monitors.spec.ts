import { expect, test } from "@playwright/test";

import { signIn, stubApi } from "./support";

test.describe("Monitors", () => {
  test.beforeEach(async ({ page }) => {
    await signIn(page);
    // The page polls `/api/monitor/list`; with no gateway behind the preview server that request goes
    // through vite's proxy and prints an ECONNREFUSED aggregate into the run log for every spec.
    await stubApi(page, { "/api/monitor/list": { items: [], total: 0, limit: 50, offset: 0 } });
  });

  test("monitors page loads", async ({ page }) => {
    await page.goto("/monitors");

    await expect(page.getByRole("heading", { name: /monitors/i })).toBeVisible();
  });

  test("navigate to monitors from sidebar", async ({ page }) => {
    await page.goto("/");

    await page.getByRole("link", { name: /monitors/i }).click();
    await expect(page).toHaveURL(/\/monitors/);
    await expect(page.getByRole("heading", { name: /monitors/i })).toBeVisible();
  });
});

test("a failed monitor list offers retry instead of claiming it is empty", async ({ page }) => {
  await signIn(page);
  await stubApi(page, {});
  let unavailable = true;
  await page.route("**/api/monitor/list?**", (route) => route.fulfill({
    status: unavailable ? 503 : 200,
    json: { items: [], total: 0, limit: 50, offset: 0 },
  }));
  await page.goto("/monitors");

  await expect(page.getByRole("alert")).toContainText("Could not load monitors");
  await expect(page.getByText("No monitors configured.")).toHaveCount(0);
  unavailable = false;
  await page.getByRole("button", { name: "Retry" }).click();
  await expect(page.getByText("No monitors configured.")).toBeVisible();
});

test("a rejected pause does not show a resumed control and can be retried", async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await signIn(page);
  await stubApi(page, {});
  let paused = false;
  let attempts = 0;
  let releaseFirst!: () => void;
  const firstResponse = new Promise<void>((resolve) => { releaseFirst = resolve; });
  await page.route("**/api/monitor/list?**", (route) => route.fulfill({
    json: { items: [{
      id: "m1", name: "Production API", type: "http",
      target: "https://example.invalid/long-service-health-endpoint", interval_seconds: 60,
      status: paused ? "paused" : "active",
      last_check: { status: "up", checked_at: 1700000000 },
    }], total: 1, limit: 50, offset: 0 },
  }));
  await page.route("**/api/monitor/pause/m1", async (route) => {
    attempts++;
    if (attempts === 1) {
      await firstResponse;
      await route.fulfill({ status: 503, json: {} });
      return;
    }
    paused = true;
    await route.fulfill({ json: { ok: true } });
  });
  await page.goto("/monitors");
  const pause = page.getByRole("button", { name: "Pause", exact: true });
  await pause.click();

  try {
    await expect(page.getByRole("button", { name: "Pausing…" })).toBeDisabled();
    await expect(page.getByRole("button", { name: "Resume", exact: true })).toHaveCount(0);
  } finally {
    releaseFirst();
  }

  await expect(page.getByText("Failed to update monitor")).toBeVisible();
  await expect(pause).toBeEnabled();
  await pause.click();
  const resume = page.getByRole("button", { name: "Resume", exact: true });
  await expect(resume).toBeEnabled();
  await expect(page.getByText("Monitor paused")).toBeVisible();
  const bounds = await resume.boundingBox();
  expect(bounds).not.toBeNull();
  expect(bounds!.x + bounds!.width).toBeLessThanOrEqual(390);
  expect(attempts).toBe(2);
});
