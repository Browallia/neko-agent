import test from 'node:test';
import assert from 'node:assert/strict';
import { quotaProviders, quotaOrbit, providerOrder, mainPluginModels, dispatchPattern, subtaskProviders, resolveProviderMeta } from '../src/lib/model-meta.ts';

test('plugin models use backend metadata without modifying built-in choices', () => {
  const gateway = { display_name: 'Gateway', tagline: 'Test gateway', badge_color: '#123456', models: ['sample'], health: { available: true }, capabilities: { supports_main_chat: true, supports_subtasks: false } };
  const dynamic = { gateway, worker: { ...gateway, capabilities: { supports_main_chat: false, supports_subtasks: true } } };
  assert.ok(providerOrder(dynamic).includes('gateway'));
  assert.ok(!providerOrder(dynamic).includes('worker'));
  assert.ok(!providerOrder().includes('gateway'));
  assert.equal(resolveProviderMeta('gateway', dynamic).name, 'Gateway');
  assert.equal(resolveProviderMeta('gateway', dynamic).color, '#123456');
  assert.equal(resolveProviderMeta('codex', dynamic).name, 'Codex');
  assert.equal(resolveProviderMeta('removed', dynamic).name, 'removed');
});

test('routing respects health, notices, capabilities and longest dispatch ID', () => {
  const gw = { display_name: 'GW', tagline: '', models: ['model'], health: {available: true}, capabilities: {supports_main_chat: true, supports_subtasks: true} };
  const providers = { gw, 'gw-fast': gw, offline: {...gw, health: {available: false}}, worker: {...gw, capabilities: {...gw.capabilities, supports_main_chat: false}}, main: {...gw, capabilities: {...gw.capabilities, supports_subtasks: false}} };
  assert.deepEqual(mainPluginModels(providers, {gw: 'disabled'}), {gw: [], 'gw-fast': ['model'], offline: [], worker: [], main: ['model']});
  assert.ok(!subtaskProviders(providers).includes('main'));
  assert.equal(dispatchPattern(providers).exec('/dispatch gw-fast hello')?.[1], 'gw-fast');
});

test('quota glyph keeps CLI order and distinct radii, not cloud balances or local models', () => {
  assert.deepEqual(quotaProviders({ ollama: 'local', deepseek: 'api' }, {}, { agy: { source: '未配置' } }), []);
  assert.deepEqual(quotaProviders({ codex: 'model', dsh: 'default' }, { claude: ['model'], custom: ['model'] },
    { agy: { source: '订阅', rings: [{ percent: 0 }] }, codex: { source: '订阅' } }),
    ['agy', 'codex', 'claude', 'dsh', 'custom']);
  for (const count of [1, 2, 3, 4, 8]) {
    let edge = 14;
    for (let i = 0; i < count; ++i) {
      const { r, strokeWidth } = quotaOrbit(count, i);
      assert.ok(strokeWidth > 0 && r + strokeWidth / 2 < edge);
      edge = r - strokeWidth / 2;
    }
    assert.ok(edge > 3);
  }
});
