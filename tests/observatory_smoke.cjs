// Launched only by observatory_smoke.py, against its temporary loopback server.
const { chromium } = require(process.env.PLAYWRIGHT_MODULE || "playwright");
const assert = require("node:assert/strict");
const path = require("node:path");
const [url, out] = process.argv.slice(2);
assert.equal(new URL(url).hostname, "127.0.0.1");
(async () => {
  const browser = await chromium.launch({ headless: true });
  try {
    const page = await browser.newPage({
      locale: "zh-CN",
      viewport: { width: 1440, height: 980 },
      colorScheme: "light",
    });
    page.setDefaultTimeout(4500);
    const errors = [];
    const requests = [];
    page.on("pageerror", (e) => errors.push(e.message));
    page.on("console", (e) => {
      if (e.type() === "error") errors.push(e.text());
    });
    page.on("request", (r) =>
      requests.push(r.url().startsWith(url) ? r.url().slice(url.length) : r.url()),
    );
    const shot = (name) => page.screenshot({ path: path.join(out, name + ".png") });
    const el = (sel) => page.locator(sel);
    const click = (sel) => el(sel).first().click();
    const focused = () =>
      page.evaluate(
        () =>
          document.activeElement.id ||
          document.activeElement.className ||
          document.activeElement.tagName,
      );
    const count = () => el("#timeline-body article").count();
    await page.goto(url);
    await page.selectOption("#refresh-select", "0");
    await el("#calls-tbody tr").first().waitFor();
    assert.equal(await el("#calls-tbody tr").count(), 2);
    assert.equal(await el("#m-total-calls").innerText(), "2");
    assert.equal(await el("html").getAttribute("data-theme"), "dark");
    await shot("calls");
    await el("#calls-tbody tr").first().press("Enter");
    await el(".session-jump-btn").waitFor();
    assert.equal(await focused(), "drawer-close");
    assert.match(await el("#drawer-body").innerText(), /空闲超时/);
    await click(".session-jump-btn");
    await el("article.is-highlighted").waitFor();
    assert.equal(await count(), 3);
    assert.equal(await el("article[data-seq='2'] button").count(), 0);
    await page.waitForTimeout(350);
    await shot("sessions");
    await click("article[data-seq='1'] .timeline-call-btn");
    await el(".session-jump-btn").waitFor();
    assert(await el("#drawer-prev").isDisabled());
    await page.keyboard.press("Escape");
    await el("#detail-drawer").waitFor({ state: "hidden" });
    assert(
      await el("article[data-seq='1'] .timeline-call-btn").evaluate(
        (node) => node === document.activeElement,
      ),
    );
    await click("#sessions-return-bar button");
    await el(".session-jump-btn").waitFor();
    await page.mouse.click(40, 180);
    await el("#detail-drawer").waitFor({ state: "hidden" });
    const start = requests.length;
    await click("#tab-processes");
    await el(".provider-card").first().waitFor();
    await click("#theme-btn");
    assert.equal(await el("html").getAttribute("data-theme"), "light");
    await click(".sessions-toggle");
    assert.equal(await el(".sessions-toggle").first().getAttribute("aria-expanded"), "true");
    assert.equal(await focused(), "sessions-toggle");
    await page.waitForTimeout(350);
    await shot("processes");
    assert(requests.slice(start).every((r) => r.startsWith("api/status")));
    await click("#tab-sessions");
    await click(".session-index-item");
    await el("#timeline-footer button").waitFor();
    assert.equal(await focused(), "sessions-detail-pane");
    assert.equal(await count(), 50);
    let resume;
    const gate = new Promise((r) => {
      resume = r;
    });
    await page.route("**/events?*before_seq=*", async (route) => {
      await gate;
      await route.continue();
    });
    const requested = page.waitForRequest((r) => r.url().includes("before_seq="));
    await click("#timeline-footer button");
    await requested;
    // Hold the older page until the scheduled poll has refreshed the index.
    const refreshed = page.waitForResponse((r) => r.url().includes("/api/sessions?"), {
      timeout: 6500,
    });
    await page.selectOption("#refresh-select", "3000");
    await (await refreshed).finished();
    await page.selectOption("#refresh-select", "0");
    resume();
    await el("#timeline-body article").nth(64).waitFor();
    const ids = await el("#timeline-body article").evaluateAll((nodes) =>
      nodes.map((node) => Number(node.dataset.seq)),
    );
    assert.equal(ids.length, 65);
    assert(ids.every((seq, i) => i === 0 || seq < ids[i - 1]));
    await click("#sessions-next-page");
    await el(".session-index-item.selected").filter({ hasText: "000001" }).waitFor();
    await el("#timeline-body article[data-seq='4']").waitFor();
    assert.equal(await count(), 1);
    assert.equal(await el(".session-index-item").count(), 2);
    await click("#sessions-prev-page");
    await el(".session-index-item.selected").filter({ hasText: "000051" }).waitFor();
    await el("#timeline-footer button").waitFor();
    await click(".session-index-item");
    await page.setViewportSize({ width: 390, height: 844 });
    await click("#sessions-mobile-back");
    await click("#lang-btn");
    assert.equal(await el("#tab-sessions").innerText(), "Sessions");
    await shot("mobile-index");
    await click(".session-index-item");
    await el("article").first().waitFor();
    await shot("mobile-detail");
    assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), 390);

    // Use real polling and layout. Keep the focused row offscreen as new calls arrive.
    let newest = 50;
    await page.route("**/api/calls?*", async (route) => {
      const response = await route.fetch();
      const data = await response.json();
      const offset = Number(new URL(route.request().url()).searchParams.get("offset"));
      const total = newest++;
      const items = Array.from({ length: Math.min(50, total - offset) }, (_, i) => ({
        ...data.items[0], id: "poll-" + (total - offset - i),
      }));
      await route.fulfill({ response, json: { ...data, items, total } });
    });
    await click("#tab-calls");
    const row = (id) => el(`#calls-tbody tr[data-call-id="poll-${id}"]`);
    await row(50).waitFor();
    for (const [width, next] of [[1536, 51], [390, 52]]) {
      await page.setViewportSize({ width, height: 860 });
      await page.selectOption("#refresh-select", "3000");
      await row(48).focus();
      await page.evaluate(() => window.scrollTo(0, 1450));
      await row(next).waitFor({ timeout: 6500 });
      assert.equal(await page.evaluate(() => window.scrollY), 1450);
      assert(await row(48).evaluate((node) => node === document.activeElement));
      await page.selectOption("#refresh-select", "0");
    }
    await click("#next-page");
    await row(1).waitFor();
    assert.equal(await el("#calls-tbody tr").count(), 3);

    // Force a real grid rebuild on each poll, with focus above the viewport.
    let idle = 0;
    await page.route("**/api/status?*", async (route) => {
      const response = await route.fetch();
      const data = await response.json();
      idle++;
      const providers = Array.from({ length: 24 }, (_, i) => ({
        id: "pool-" + i,
        pool: { warm_count: 1, warm_sessions: [{ session_id: "test", idle_seconds: idle }] },
      }));
      await route.fulfill({ response, json: { ...data, providers } });
    });
    await click("#tab-processes");
    const toggle = el('[data-provider-toggle="pool-0"]');
    await toggle.click();
    for (const width of [1440, 390]) {
      await page.setViewportSize({ width, height: 860 });
      await page.selectOption("#refresh-select", "3000");
      await toggle.focus();
      const oldToggle = await toggle.elementHandle();
      const y = await page.evaluate(() => {
        window.scrollTo(0, document.body.scrollHeight);
        return window.scrollY;
      });
      assert(y > 0);
      await page.waitForFunction((old) => !old.isConnected, oldToggle, { timeout: 6500 });
      assert.equal(await page.evaluate(() => window.scrollY), y);
      assert(await toggle.evaluate((node) => node === document.activeElement));
      assert.equal(await toggle.getAttribute("aria-expanded"), "true");
      await page.selectOption("#refresh-select", "0");
      await oldToggle.dispose();
    }
    assert(requests.every((r) => !r || r.startsWith("api/")));
    assert.deepEqual(errors, []);
  } finally {
    await browser.close();
  }
})().catch((e) => {
  console.error(e);
  process.exitCode = 1;
});
