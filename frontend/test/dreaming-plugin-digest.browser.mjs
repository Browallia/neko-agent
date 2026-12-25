import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
import { chromium } from "playwright";
import { createServer } from "vite";

const fixture = `<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><div id="fixture"></div>
<style>#fixture { container-type: inline-size; width: min(100% - 24px, 940px); margin: auto; }
html, body { height: auto !important; overflow-y: auto !important; }</style>
<script type="module">
import React from 'react';
import ReactDOM from 'react-dom/client';
import '/src/styles/style.css';
import '/src/components/plugins.css';
import { DreamReportView } from '/src/components/dream-report.tsx';
import { PluginConfigPage } from '/src/components/plugin-config-page.tsx';
document.documentElement.dataset.resolvedTheme = new URLSearchParams(location.search).get('theme');
const h = React.createElement, noop = () => {};
const source = { plugin_id: 'service-check', plugin_name: '服务状态' };
const report = {
  day: '2026-12-24', version: 2, headline: '先处理发布前的阻塞项', topics: [], todos: [], insights: [], proposals: [],
  stats: { active_topics: 0, open_todos: 0, reclassified_turns: 0, proposals: 0 }, brief_note: '', conflicts_text: '',
  plugin_signals: [{ ...source, facts: [{ fact_id: 'release-queue', domain: 'ops', sensitivity: 'normal',
    kind: 'blocker', tone: 'warn', text: '发布队列 4 项待审核，已持续 2 天。' }] }],
  cross_domain_notes: [{ text: '发布队列和本周排期有重叠，先核对仍需审核的条目。',
    evidence: [{ ...source, source: 'plugin_fact', fact_id: 'release-queue', quote: '4 项待审核' }] }],
  plugin_signal_meta: { cloud_skipped: [{ plugin_id: 'other', plugin_name: '账目核对' }] },
};
const daily = { daily_enabled: true, weekly_enabled: false, density: 'detailed', show_metrics: true,
  show_highlights: true, show_alerts: true, show_sparkline: true };
const api = async () => Response.json({ kind: 'cloud' });
function Fixture() {
  const [digest, save] = React.useState({ ...daily, dreaming_enabled: false, allow_cloud_dreaming: false });
  return h(React.Fragment, null, h(DreamReportView, {
    entries: [{ day: report.day, memory: 'fixture', report }], space: '', select: noop, clearSpace: noop, expanded: true,
    toggleExpanded: noop, locate: noop, enter: noop, toggle: noop, todoStates: new Map(), resolveProposal: noop,
    resolving: null, updateTopic: noop, dismissTopicAction: noop,
  }), h(PluginConfigPage, {
    plugin: { manifest: { id: 'service-check', name: '服务状态', version: '2.0.0', permissions: [], capabilities: ['digest'],
      digest: { scopes: { dreaming: { sensitivity: 'sensitive', enabled_by_default: false } } } }, config: {}, enabled: true,
      status: 'active', fingerprint: 'fixture', actions: {}, actions_without_config: [], missing: [],
      host_preferences: { briefing: daily, digest, views: { quick_entry_enabled: true, default_renderer: 'auto' } } },
    api, busy: false, leave: noop, toggle: noop, initiallyOpenDocs: false, patch: { config: {}, clear_secrets: [] }, setPatch: noop,
    reset: noop, formVersion: 0, save: noop, savePreferences: async ({ digest: patch }) => save(previous => ({ ...previous, ...patch })),
    blockedAction: false, canAct: () => false, runAction: noop, source: '本地', update: noop, uninstall: noop,
  }));
}
ReactDOM.createRoot(document.getElementById('fixture')).render(h(Fixture));
</script></html>`;

test("Dreaming privacy and evidence controls at desktop and 390px in Tide light and dark", async () => {
  const server = await createServer({ root: fileURLToPath(new URL("..", import.meta.url)),
    server: { host: "127.0.0.1", port: 0, hmr: false, watch: null },
    plugins: [{ name: "digest-fixture", configureServer(dev) {
      dev.middlewares.use(async (req, res, next) => {
        if (!req.url.startsWith("/digest-fixture.html?") || req.url.includes("html-proxy")) return next();
        res.setHeader("Content-Type", "text/html");
        res.end(await dev.transformIndexHtml(req.url, fixture));
      });
    } }],
  });
  await server.listen();
  const browser = await chromium.launch();
  try {
    for (const width of [1200, 390]) for (const theme of ["light", "dark"]) {
      const page = await browser.newPage({ viewport: { width, height: 844 } });
      const errors = [];
      page.on("pageerror", error => errors.push(error.message));
      try {
        await page.goto(`${server.resolvedUrls.local[0]}digest-fixture.html?theme=${theme}`);
        const summary = page.locator(".dream-plugin-signals summary");
        await summary.waitFor({ timeout: 8000 });
        assert.ok((await summary.boundingBox()).height >= 44);
        assert.equal(await page.getByText("发布队列 4 项待审核，已持续 2 天。").isVisible(), false);
        assert.equal(await page.getByText("为保护隐私，云端整理已跳过这些来源：账目核对。").isVisible(), true);
        await summary.focus();
        await summary.press("Enter");
        assert.equal(await page.getByText("发布队列 4 项待审核，已持续 2 天。").isVisible(), true);
        assert.equal(await page.getByText("为保护隐私，云端整理已跳过这些来源：账目核对。").isVisible(), true);
        const participation = page.getByRole("switch", { name: "参与 Dreaming 夜间复盘" });
        const cloud = page.getByRole("switch", { name: "允许云端模型处理敏感记录" });
        assert.equal(await cloud.isDisabled(), true);
        await participation.locator("..").click(); // exercises the 44px+ label hit area
        assert.equal(await participation.isChecked(), true);
        await cloud.focus();
        await cloud.press("Space");
        assert.equal(await cloud.isChecked(), true);
        assert.ok(await page.getByText("Dreaming 使用：云端").isVisible());
        assert.equal(await page.evaluate(() => document.documentElement.scrollWidth), width);
        assert.deepEqual(errors, []);
        if (process.env.NEKO_DREAMING_SCREENSHOTS) {
          await page.screenshot({ path: `${process.env.NEKO_DREAMING_SCREENSHOTS}/digest-${width}-${theme}.png`, fullPage: true });
        }
      } finally { await page.close(); }
    }
  } finally {
    await browser.close();
    await server.close();
  }
});
