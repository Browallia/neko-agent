import test from 'node:test';
import assert from 'node:assert/strict';
import { providerOrder, mainPluginModels, dispatchPattern, subtaskProviders, resolveProviderMeta } from '../src/lib/model-meta.ts';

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
