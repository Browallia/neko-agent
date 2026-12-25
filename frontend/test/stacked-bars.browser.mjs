import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import { createServer } from "vite";

const fixture = `<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><div id="fixture"></div>
<style>
html, body { height: auto; overflow: visible; }
#fixture { width: min(100% - 24px, 1120px); margin: 12px auto; }
.fixture-grid { display: grid; gap: 12px; grid-template-columns: minmax(0, 1fr); }
@media (min-width: 900px) { .fixture-grid { grid-template-columns: minmax(0, 1fr) minmax(0, 1fr); } }
</style>
<script type="module">
import React from 'react';
import ReactDOM from 'react-dom/client';
import '/src/styles/style.css';
import '/src/components/morning-briefing-card.css';
import { BriefingPluginSections } from '/src/components/briefing-plugin-sections.tsx';
import { PluginViewCard } from '/src/components/plugin-view-card.tsx';
const params = new URLSearchParams(location.search);
document.documentElement.dataset.resolvedTheme = params.get('theme');
const h = React.createElement;
const series = [
  { key: 'build', label: '开发', tone_slot: 'deep' }, { key: 'test', label: '验证', tone_slot: 'mid' },
  { key: 'review', label: '评审', tone_slot: 'accent' }, { key: 'support', label: '支持', tone_slot: 'warm', optional: true },
];
const items = [7.4, 8.1, 6.3, 7.3, 5.2, 7.2, 7.6].map((total, index) => ({
  date: '2026-12-' + (19 + index), total,
  segments: { build: index === 4 ? .8 : 1.4, test: index === 4 ? 3.3 : total - 3.2, review: 1.1, support: .5 },
  detail: {
    summary: index === 4 ? '当日安排以验证为主' : undefined,
    meta: [{ label: '开始', value: '09:30' }, { label: '结束', value: '17:30' }, '已核对'],
    breakdown: [{ key: 'review', note: '含异步评审' }],
  },
}));
const common = { series, items, target: { value: 7.5, label: '目标' }, unit: 'h', show_average: true };
const plugin = { plugin_id: 'metrics', section_id: 'allocation' };
const briefing = h('div', { className: 'fixture-grid thread' }, h('div', { className: 'morning-briefing' },
  h(BriefingPluginSections, { endDate: '2027-01-30', items: [
    { ...plugin, title: '每日工时汇总', sparkline: { ...common, kind: 'stacked_bars', label: '近 7 日工时分布' } },
  ] })), h('div', { className: 'morning-briefing' }, h(BriefingPluginSections, { items: [
    { ...plugin, title: '旧版趋势', sparkline: { label: '历史折线', values: [3, 4, 5], dates: ['2026-12-14', '2026-12-17', '2026-12-18'] } },
    { ...plugin, section_id: 'hidden', title: '不显示趋势', display: { show_sparkline: false }, sparkline: { ...common, kind: 'stacked_bars' } },
  ] })));
const dashboard = h(PluginViewCard, { card: {
  ...plugin, view_id: 'board', mode: 'declarative', title: '工时概览看板', spec: { blocks: [
    { type: 'kpi_grid', title: '关键数据', items: [{ label: '已登记', value: '49.1', unit: 'h' }, { label: '参与者', value: '4' }] },
    { ...common, type: 'stacked_bars', label: '近 7 日工时与支持', title: '工时构成',
      toggle_optional_series: { key: 'support', label: '含支持工时', default_visible: true } },
  ] },
} });
const longSeries = Array.from({ length: 31 }, (_, i) => ({ date: '2026-12-' + String(i + 1).padStart(2, '0'),
  total: i + 1, segments: { build: i + 1, test: .01, review: 0, support: .15 },
  detail: { meta: [{ label: '长文本', value: 'A'.repeat(80) }] } }));
const paged = h(BriefingPluginSections, { items: [{ ...plugin, title: '月度记录', sparkline: {
  ...common, kind: 'stacked_bars', items: longSeries, unit: '单位名称'.repeat(4) } }] });
ReactDOM.createRoot(document.getElementById('fixture')).render(params.has('paged') ? paged : params.has('dashboard') ? dashboard : briefing);
</script></html>`;

async function assertLayout(chart, width) {
  assert.equal(await chart.page().evaluate(() => document.documentElement.scrollWidth), width);
  assert.deepEqual(await chart.evaluate(el => {
    const bounds = el.getBoundingClientRect();
    return [...el.querySelectorAll("button")].flatMap(button => {
      const { width, height, left, right } = button.getBoundingClientRect();
      return width < 43.99 || height < 43.99 || left < bounds.left || right > bounds.right
        ? [{ button: button.getAttribute("aria-label"), width, height }] : [];
    });
  }), []);
  assert.equal(await chart.evaluate(el => el.scrollWidth <= el.clientWidth), true);
}

async function assertInline(chart) {
  const offsets = await chart.evaluate(el => {
    const selected = el.querySelector('[aria-expanded="true"].sbc-column').getBoundingClientRect();
    const date = el.querySelector('[aria-expanded="true"].sbc-column time').getBoundingClientRect();
    const detail = el.querySelector('.sbc-detail').getBoundingClientRect();
    const { left, width } = el.querySelector('.sbc-pointer-grid span').getBoundingClientRect();
    const center = selected.left + selected.width / 2;
    return { vertical: detail.top - selected.bottom, pointer: left + width / 2 - center, date: date.left + date.width / 2 - center };
  });
  assert.ok(offsets.vertical >= 0 && offsets.vertical <= 12, JSON.stringify(offsets));
  assert.ok(Math.abs(offsets.pointer) < 1, JSON.stringify(offsets));
  assert.ok(Math.abs(offsets.date) < 1, JSON.stringify(offsets));
}

async function screenshot(page, name) {
  if (process.env.NEKO_STACKED_BARS_SCREENSHOTS) {
    await page.screenshot({ path: `${process.env.NEKO_STACKED_BARS_SCREENSHOTS}/${name}.png`, fullPage: true });
  }
}

test("stacked bars on both host surfaces: 390px touch, desktop, themes and bounded pagination", async (t) => {
  const server = await createServer({ root: fileURLToPath(new URL("..", import.meta.url)),
    cacheDir: "node_modules/.vite-stacked-bars-fixture",
    server: { host: "127.0.0.1", port: 0, hmr: false, watch: null },
    plugins: [{ name: "stacked-bars-fixture", configureServer(dev) {
      dev.middlewares.use(async (req, res, next) => {
        if (!req.url.startsWith("/stacked-bars-fixture.html?") || req.url.includes("html-proxy")) return next();
        res.setHeader("Content-Type", "text/html");
        res.end(await dev.transformIndexHtml(req.url, fixture));
      });
    } }],
  });
  t.after(() => server.close());
  await server.listen();
  const browser = await chromium.launch();
  t.after(() => browser.close());
  const url = `${server.resolvedUrls.local[0]}stacked-bars-fixture.html`;

  for (const width of [390, 1200]) for (const dashboard of [false, true]) {
    await t.test(`${dashboard ? "dashboard" : "briefing"} at ${width}px`, async () => {
      const mobile = width === 390;
      const page = await browser.newPage({ viewport: { width, height: 844 }, hasTouch: mobile,
        timezoneId: "America/Los_Angeles", reducedMotion: "reduce", deviceScaleFactor: 2 });
      page.setDefaultTimeout(8000);
      const errors = [];
      page.on("pageerror", error => errors.push(error.message));
      try {
        await page.goto(`${url}?theme=light${dashboard ? "&dashboard=1" : ""}`);
        const chart = page.locator(".stacked-bars");
        const bar = chart.getByRole("button", { name: /^2026-12-23 周三：5.2h$/ });
        await bar.waitFor({ timeout: 8000 });
        assert.equal(await bar.locator("time").textContent(), "周三12-23");
        assert.equal(await bar.locator("time").innerText(), mobile ? "三\n23" : "周三\n12-23");
        assert.equal(await bar.locator("time").getAttribute("datetime"), "2026-12-23");
        assert.equal(await bar.locator(".sbc-fill").count(), 4);
        assert.ok(await chart.getByText(/7 日均值/).isVisible());
        assert.match(await chart.locator('.sbc-guides [data-reference="target"]').evaluate(el => getComputedStyle(el).borderTopStyle), /dashed/);
        assert.match(await chart.locator('.sbc-guides [data-reference="average"]').evaluate(el => getComputedStyle(el).borderTopStyle), /dotted/);
        assert.equal(await chart.locator(".sbc-detail").count(), 0);
        const dates = chart.locator("button.sbc-column");
        assert.equal(await dates.count(), mobile ? 6 : 7);
        await assertLayout(chart, width);
        if (!dashboard) {
          const old = page.getByRole("img", { name: /历史折线/ });
          assert.equal(await old.locator("circle").count(), 3);
          assert.equal(await page.locator(".briefing-trend-axis").textContent(), "一四五");
          assert.equal(await chart.count(), 1);
          if (mobile) await screenshot(page, "briefing-mobile-collapsed");
        }
        const band = bar.locator(".sbc-stack");
        assert.ok((await band.boundingBox()).width >= 20, "bar must have visible width, not just a column hit area");
        if (mobile) await band.tap(); else await band.click();
        const detail = chart.locator(".sbc-detail");
        await detail.getByText("当日安排以验证为主").waitFor();
        assert.match(await detail.textContent(), /较目标 -2.3h/);
        assert.match(await detail.textContent(), /09:30.*17:30.*已核对/);
        assert.match(await detail.locator(".sbc-breakdown li").first().textContent(), /开发14%0.8h/);
        assert.equal(await bar.locator(".sbc-total").evaluate(el => el.scrollWidth <= el.clientWidth), true);
        assert.equal(await chart.locator("[data-dimmed]").count(), (await dates.count()) - 1);
        assert.equal(await chart.locator("[data-dimmed]").first().evaluate(el => getComputedStyle(el).opacity), "0.42");
        await assertInline(chart);
        await assertLayout(chart, width);
        if (!mobile) assert.equal(await chart.evaluate(el => {
          const labels = [...el.querySelectorAll('.sbc-reference-rail > span, .sbc-target-tick')];
          return labels.every(label => [...el.querySelectorAll('.sbc-total')].every(total => {
            const a = label.getBoundingClientRect(), b = total.getBoundingClientRect();
            return a.right <= b.left || a.left >= b.right || a.top >= b.bottom || a.bottom <= b.top;
          }));
        }), true);
        await screenshot(page, `${dashboard ? "dashboard" : "briefing"}-${width}-expanded`);
        await detail.getByRole("button", { name: "下一列" }).click();
        const next = chart.getByRole("button", { name: /^2026-12-24 周四/ });
        assert.equal(await next.getAttribute("aria-expanded"), "true");
        await assertInline(chart);
        await detail.getByRole("button", { name: "上一列" }).click();
        assert.equal(await bar.getAttribute("aria-expanded"), "true");
        if (mobile) await bar.locator("time").tap(); else await bar.locator("time").click();
        assert.equal(await detail.count(), 0);
        await bar.locator("time").click();
        await detail.getByRole("button", { name: "关闭详情" }).click();
        assert.equal(await bar.evaluate(el => el === document.activeElement), true);
        await bar.press("Enter");
        assert.equal(await bar.getAttribute("aria-expanded"), "true");
        await bar.press("Escape");
        assert.equal(await detail.count(), 0);

        if (dashboard) {
          const toggle = chart.getByRole("button", { name: "含支持工时" });
          await toggle.click();
          assert.equal(await toggle.getAttribute("aria-pressed"), "false");
          assert.equal(await bar.locator(".sbc-fill").count(), 3);
          await bar.click();
          assert.equal(await detail.locator(".sbc-breakdown li").count(), 3);
          assert.match(await detail.textContent(), /5.2h.*较目标 -2.3h/);
        }
        if (!mobile && !dashboard) {
          await bar.click();
          await bar.evaluate(el => el.blur());
          const palettes = {};
          for (const palette of ["tide", "hearth", "ink"]) for (const mode of ["light", "dark"]) {
            await page.evaluate(([palette, mode]) => {
              document.documentElement.dataset.palette = palette;
              document.documentElement.dataset.resolvedTheme = mode;
            }, [palette, mode]);
            const fills = await bar.locator(".sbc-fill").evaluateAll(elements =>
              elements.map(el => getComputedStyle(el).backgroundColor));
            assert.equal(new Set(fills).size, 4);
            assert.ok(fills.every(color => color !== "rgba(0, 0, 0, 0)"));
            palettes[`${palette}:${mode}`] = fills;
            await assertLayout(chart, width);
            if (palette === "tide" && mode === "dark") await screenshot(page, "briefing-tide-dark");
          }
          assert.deepEqual(palettes["tide:light"], ["rgb(31, 99, 92)", "rgb(100, 175, 162)", "rgb(122, 99, 153)", "rgb(217, 155, 94)"]);
          assert.deepEqual(palettes["tide:dark"], ["rgb(61, 154, 141)", "rgb(134, 211, 197)", "rgb(184, 156, 224)", "rgb(235, 180, 120)"]);
        }
        assert.deepEqual(errors, []);
      } finally { await page.close(); }
    });
  }

  await t.test("31 records cross a page boundary without clipping controls or losing selection", async () => {
    const page = await browser.newPage({ viewport: { width: 390, height: 844 }, reducedMotion: "reduce" });
    page.setDefaultTimeout(8000);
    try {
      await page.goto(`${url}?theme=dark&paged=1`);
      const chart = page.locator(".stacked-bars");
      const dates = chart.locator("button.sbc-column");
      await dates.last().waitFor();
      const first = await dates.first().getAttribute("aria-label");
      await dates.first().click();
      await chart.getByRole("button", { name: "上一列" }).click();
      const selected = chart.locator(".sbc-column[aria-expanded=true]");
      assert.notEqual(await selected.getAttribute("aria-label"), first);
      await assertInline(chart);
      await assertLayout(chart, 390);
      await chart.getByRole("button", { name: "下一列" }).click();
      assert.equal(await selected.getAttribute("aria-label"), first);
      await chart.getByRole("button", { name: "上一页数据" }).click();
      assert.equal(await chart.locator(".sbc-detail").count(), 0);
      assert.notEqual(await dates.first().getAttribute("aria-label"), first);
      await chart.getByRole("button", { name: "下一页数据" }).click();
      assert.equal(await dates.first().getAttribute("aria-label"), first);
    } finally { await page.close(); }
  });
});
