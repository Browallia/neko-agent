import test from 'node:test';
import assert from 'node:assert/strict';
import { providerOrder, resolveProviderMeta } from '../src/lib/model-meta.ts';

test('plugin models use backend metadata without modifying built-in choices', () => {
  const gateway = { display_name: 'Gateway', tagline: 'Test gateway', badge_color: '#123456', models: ['sample'], capabilities: { supports_main_chat: true } };
  const dynamic = { gateway, worker: { ...gateway, capabilities: { supports_main_chat: false } } };
  assert.ok(providerOrder(dynamic).includes('gateway'));
  assert.ok(!providerOrder(dynamic).includes('worker'));
  assert.ok(!providerOrder().includes('gateway'));
  assert.equal(resolveProviderMeta('gateway', dynamic).name, 'Gateway');
  assert.equal(resolveProviderMeta('gateway', dynamic).color, '#123456');
  assert.equal(resolveProviderMeta('codex', dynamic).name, 'Codex');
  assert.equal(resolveProviderMeta('removed', dynamic).name, 'removed');
});
