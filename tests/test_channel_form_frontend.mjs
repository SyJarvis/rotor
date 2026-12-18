import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';

const root = new URL('../', import.meta.url);
const helperSource = await readFile(new URL('src/rotor/frontend/channel-form.js', root), 'utf8');
const appSource = await readFile(new URL('src/rotor/frontend/app.js', root), 'utf8');
const channelsSource = await readFile(new URL('src/rotor/frontend/pages/channels.js', root), 'utf8');
// Prefer the project virtualenv, but fall back to any interpreter that can
// import rotor so the test still runs where the venv was built for another OS.
const python = [fileURLToPath(new URL('.venv/bin/python', root)), 'python3', 'python']
  .find((candidate) => {
    try {
      execFileSync(candidate, ['-c', 'import rotor'], { cwd: root, stdio: 'pipe' });
      return true;
    } catch {
      return false;
    }
  });
if (!python) throw new Error('no Python interpreter with rotor installed was found');
const backend = JSON.parse(execFileSync(python, ['-c',
  'import json; from rotor.channels.presets import list_provider_presets, provider_defaults; p=list_provider_presets(); print(json.dumps({"presets":p,"defaults":[[x["id"],s,provider_defaults(x["id"],s)] for x in p for s in ["openai","openai_responses","anthropic","anthropic_messages"]]}))'], { cwd: root, encoding: 'utf8' }));

function element(value = '') {
  const listeners = {};
  let inputValue = String(value);
  const classes = new Set(['hidden']);
  return { get value() { return inputValue; }, set value(next) { inputValue = String(next); },
    listeners, checked: false, disabled: false, innerHTML: '', textContent: '',
    classList: {
      add(name) { classes.add(name); }, remove(name) { classes.delete(name); },
      toggle(name) { classes.has(name) ? classes.delete(name) : classes.add(name); },
      contains(name) { return classes.has(name); },
    },
    addEventListener(name, callback) { listeners[name] = callback; },
    querySelectorAll() { return []; }, setAttribute() {},
  };
}

async function environment({ listedChannels = [], channelDetails = {}, detailErrors = {}, includeTariffsField = true } = {}) {
  const nodes = new Map();
  const getNode = (id) => { if (!nodes.has(id)) nodes.set(id, element()); return nodes.get(id); };
  const form = getNode('channelForm');
  const fieldNames = ['name', 'type', 'protocol', 'base_url', 'models_path', 'request_path', 'auth_type', 'priority', 'weight', 'models', 'model_mapping', 'extra', 'enabled', 'key'];
  if (includeTariffsField) fieldNames.push('tariffs');
  form.elements = Object.fromEntries(fieldNames.map((name) => [name, element()]));
  form.reset = () => {
    for (const field of Object.values(form.elements)) { field.value = ''; field.checked = false; }
    form.elements.type.value = 'openai'; form.elements.protocol.value = 'openai';
  };
  form.reset();
  form.querySelector = () => getNode('saveButton');
  const calls = [];
  const toasts = [];
  const bindings = {
    api: async (url, options = {}) => {
      calls.push([url, options.body ? JSON.parse(options.body) : null]);
      if (url.endsWith('/presets')) return backend.presets;
      if (url.endsWith('/probe-models')) return { models: ['found'], latency_ms: 1 };
      const detailId = url.match(/^\/api\/admin\/channels\/(\d+)$/)?.[1];
      if (detailId && !options.method) {
        if (detailErrors[detailId]) throw new Error(detailErrors[detailId]);
        return channelDetails[detailId];
      }
      if (url === '/api/admin/channels' && !options.method) return listedChannels;
      if (url.endsWith('/routing-state')) return { cooldowns: [] };
      return [];
    },
    t: (key) => key, parseJson: (text, fallback) => text?.trim() ? JSON.parse(text) : fallback,
    parseCsv: (text) => (text || '').split(',').map((item) => item.trim()).filter(Boolean),
    escapeHtml: (text) => String(text), toast: (...args) => toasts.push(args),
  };
  const context = vm.createContext({
    document: { getElementById: getNode, querySelectorAll: () => [], querySelector: () => null, addEventListener() {}, },
    window: { location: { href: "http://localhost/" } }, Element: class {}, URL,
    setTimeout: () => 1, clearTimeout() {},
    FormData: class { constructor(target) { this.target = target; } get(name) { return name === 'enabled' ? (this.target.elements.enabled.checked ? 'on' : null) : this.target.elements[name]?.value; } },
  });
  const helper = new vm.SourceTextModule(helperSource, { context });
  const channels = new vm.SourceTextModule(channelsSource, { context });
  const synthetic = (names) => new vm.SyntheticModule(names, function () {
    for (const name of names) this.setExport(name, bindings[name] || (() => {}));
  }, { context });
  const link = (specifier) => {
    if (specifier.includes('channel-form.js')) return helper;
    if (specifier.includes('pages/channels.js')) return channels;
    if (specifier.includes('api.js')) return synthetic(['api', 'copyText']);
    if (specifier.includes('i18n.js')) return synthetic(['t', 'applyLocale', 'toggleLocale']);
    if (specifier.includes('ui.js')) return synthetic(['parseCsv', 'parseJson', 'refreshIcons', 'toast', 'escapeHtml', 'badge', 'statusBadge', 'skeletonCards', 'showInline', 'hideInline']);
    if (specifier.includes('theme.js')) return synthetic(['toggleTheme']);
    if (specifier.includes('session.js')) return new vm.SyntheticModule(['isAdmin', 'actor'], function () { this.setExport('isAdmin', () => true); this.setExport('actor', () => ({ id: 1, role: 'admin' })); }, { context });
    if (specifier.includes('settings.js')) return synthetic(['initSettings']);
    if (specifier.includes('sidebar.js')) return synthetic(['initSidebar', 'closeSidebar']);
    if (specifier.includes('charts.js')) return synthetic(['refreshTheme']);
    return synthetic(['load', 'unload', 'renderHistory']);
  };
  await helper.link(link);
  await channels.link(link);
  const app = new vm.SourceTextModule(appSource, { context });
  await app.link(link);
  await app.evaluate();
  await Promise.resolve();
  return {
    form, helper: helper.namespace, channels: channels.namespace, calls, getNode, toasts,
    async edit(channel) {
      channelDetails[channel.id] = channel;
      await channels.namespace.openEdit(channel);
    },
  };
}

test('frontend defaults match backend provider and protocol combinations', async () => {
  const env = await environment();
  for (const [provider, protocol, expected] of backend.defaults) {
    const actual = env.helper.channelDefaults(provider, protocol);
    for (const name of ['models_path', 'request_path', 'auth_type']) assert.equal(actual[name], expected[name], `${provider}/${protocol}/${name}`);
  }
});

test('Command Code can be selected from backend presets with API-key defaults', async () => {
  const env = await environment();
  const fields = env.form.elements;
  assert.match(fields.type.innerHTML, /<option value="command">Command Code<\/option>/);
  fields.type.value = 'command';
  fields.type.listeners.change({ target: fields.type });
  assert.equal(fields.protocol.value, 'openai');
  assert.equal(fields.base_url.value, 'https://api.commandcode.ai/provider/v1');
  assert.equal(fields.models_path.value, '/models');
  assert.equal(fields.request_path.value, '/chat/completions');
  assert.equal(fields.auth_type.value, 'bearer');
  const draft = env.helper.channelConnection(env.form);
  assert.equal(draft.type, 'command');
  assert.equal(draft.auth_type, 'api_key');
});

test('editing legacy native/Responses channels fills protocol paths and provider auth', async () => {
  const env = await environment();
  for (const [provider, protocol, path, auth] of [['anthropic', 'anthropic', '/messages', 'x-api-key'], ['zhipu', 'anthropic', '/messages', 'bearer'], ['openai', 'openai_responses', '/responses', 'bearer']]) {
    await env.edit({ id: 7, name: 'legacy', type: provider, protocol, base_url: 'https://saved.example', extra: {} });
    assert.equal(env.form.elements.request_path.value, path);
    assert.equal(env.form.elements.auth_type.value, auth);
    assert.equal(env.form.elements.key.value, '');
    assert.equal(env.form.elements.key.required, false);
  }
});

test('switching protocol and provider migrates defaults but preserves custom connection values', async () => {
  const env = await environment();
  const fields = env.form.elements;
  await env.edit({ id: 1, type: 'zhipu', protocol: 'openai', base_url: 'https://private.example', extra: {
    request_path: '/my/messages', models_path: 'https://catalog.example/custom?tenant=x', auth_type: 'api-key', headers: { 'X-Custom': 'preserved' },
  } });
  fields.protocol.value = 'anthropic';
  fields.protocol.listeners.change({ target: fields.protocol });
  assert.equal(fields.request_path.value, '/my/messages');
  assert.equal(fields.auth_type.value, 'api-key');
  fields.type.value = 'anthropic';
  fields.type.listeners.change({ target: fields.type });
  assert.equal(fields.base_url.value, 'https://private.example');
  assert.equal(fields.models_path.value, 'https://catalog.example/custom?tenant=x');
  assert.equal(fields.request_path.value, '/my/messages');
  assert.equal(fields.auth_type.value, 'api-key');
  assert.equal(JSON.parse(fields.extra.value).headers['X-Custom'], 'preserved');
  await env.edit({ id: 2, type: 'zhipu', protocol: 'openai', base_url: backend.presets.find((p) => p.id === 'zhipu').base_url, extra: {} });
  fields.protocol.value = 'anthropic';
  fields.protocol.listeners.change({ target: fields.protocol });
  assert.equal(fields.request_path.value, '/messages');
  assert.equal(fields.auth_type.value, 'bearer');
  fields.type.value = 'anthropic'; fields.type.listeners.change({ target: fields.type });
  assert.equal(fields.auth_type.value, 'x-api-key');
  assert.equal(fields.base_url.value, 'https://api.anthropic.com/v1');
});

test('saved-key probe sends current draft; replacement-key probe uses unsaved endpoint; save matches draft', async () => {
  const env = await environment();
  const fields = env.form.elements;
  await env.edit({ id: 3, name: 'edit', type: 'zhipu', protocol: 'anthropic', base_url: 'https://old.example', models: ['old'], extra: {} });
  fields.base_url.value = 'https://draft.example/api/anthropic';
  fields.models_path.value = '/custom/models'; fields.request_path.value = ''; fields.auth_type.value = '';
  fields.extra.value = JSON.stringify({ headers: { 'X-Draft': 'value' } });
  const button = env.getNode('probeModels');
  await button.listeners.click({ currentTarget: button });
  const [savedUrl, savedDraft] = env.calls.at(-1);
  assert.equal(savedUrl, '/api/admin/channels/3/probe-models');
  assert.equal(savedDraft.base_url, 'https://draft.example/api/anthropic');
  assert.equal(savedDraft.extra.request_path, '/messages');
  assert.equal(savedDraft.extra.auth_type, 'bearer');
  assert.equal(savedDraft.extra.headers['X-Draft'], 'value');
  assert.ok(!('key' in savedDraft));
  fields.key.value = 'new-secret';
  await button.listeners.click({ currentTarget: button });
  const [unsavedUrl, unsavedDraft] = env.calls.at(-1);
  assert.equal(unsavedUrl, '/api/admin/channels/probe-models');
  assert.equal(unsavedDraft.key, 'new-secret');
  delete unsavedDraft.key;
  assert.deepEqual(unsavedDraft, savedDraft);
  await env.form.listeners.submit({ currentTarget: env.form, preventDefault() {} });
  const [saveUrl, saveBody] = env.calls.at(-1);
  assert.equal(saveUrl, '/api/admin/channels/3');
  for (const field of ['base_url', 'type', 'protocol', 'extra']) assert.deepEqual(saveBody[field], savedDraft[field]);
});

test('editing a card fetches the full channel and a name-only save preserves model mapping', async () => {
  const summary = { id: 7, name: 'saved', type: 'openai', protocol: 'openai', models: ['public-model'], extra: {} };
  const mapping = { 'public-model': 'upstream-model' };
  const env = await environment({
    listedChannels: [summary],
    channelDetails: { 7: { ...summary, base_url: 'https://saved.example', model_mapping: mapping,
      priority: 0, weight: 1, test_only: true, rpm_limit: 42, tpm_limit: 1000 } },
  });
  await env.channels.load();
  await env.channels.onClick({ dataset: { channelEdit: '7' }, closest: () => null });
  assert.ok(env.calls.some(([url]) => url === '/api/admin/channels/7'));
  assert.deepEqual(JSON.parse(env.form.elements.model_mapping.value), mapping);
  assert.equal(env.form.elements.key.value, '');
  assert.equal(env.form.elements.key.required, false);
  assert.equal(env.getNode('channelModal').classList.contains('hidden'), false);
  env.form.elements.name.value = 'renamed';
  await env.form.listeners.submit({ currentTarget: env.form, preventDefault() {} });
  const [url, payload] = env.calls.at(-1);
  assert.equal(url, '/api/admin/channels/7');
  assert.equal(payload.name, 'renamed');
  assert.deepEqual(payload.model_mapping, mapping);
  assert.equal(payload.priority, 0, 'HTML number fields produce string values including "0"');
  for (const field of ['key', 'test_only', 'rpm_limit', 'tpm_limit']) assert.ok(!(field in payload), field);
  env.channels.unload();
});

test('an explicit empty mapping is still saved as a clear operation', async () => {
  const env = await environment();
  await env.edit({ id: 7, name: 'saved', type: 'openai', protocol: 'openai',
    base_url: 'https://saved.example', model_mapping: { public: 'upstream' }, extra: {} });
  env.form.elements.model_mapping.value = '';
  await env.form.listeners.submit({ currentTarget: env.form, preventDefault() {} });
  assert.deepEqual(env.calls.at(-1)[1].model_mapping, {});
});

test('failed detail loading closes the old form and reports the error', async () => {
  const summary = { id: 8, name: 'unavailable' };
  const env = await environment({ listedChannels: [summary], detailErrors: { 8: 'details unavailable' } });
  await env.edit({ id: 7, name: 'previous', type: 'openai', protocol: 'openai', extra: {} });
  assert.equal(env.getNode('channelModal').classList.contains('hidden'), false);
  await env.channels.load();
  await env.channels.onClick({ dataset: { channelEdit: '8' }, closest: () => null });
  assert.equal(env.getNode('channelModal').classList.contains('hidden'), true);
  assert.equal(env.channels.editState.id, null);
  assert.ok(env.toasts.some(([message, type]) => message === 'details unavailable' && type === 'error'));
  env.channels.unload();
});

test('creating a channel while edit details are pending ignores the older response', async () => {
  let resolve;
  const detail = new Promise((done) => { resolve = done; });
  const env = await environment({ channelDetails: { 7: detail } });
  const editing = env.channels.openEdit({ id: 7 });
  assert.equal(env.getNode('channelModal').classList.contains('hidden'), true);
  env.channels.openCreate();
  resolve({ id: 7, name: 'old edit', model_mapping: { public: 'upstream' }, extra: {} });
  await editing;
  assert.equal(env.channels.editState.id, null);
  assert.equal(env.form.elements.name.value, '');
  assert.equal(env.form.elements.key.required, true);
});

test('editing a channel echoes extra.tariffs and saves updated tariffs', async () => {
  const env = await environment();
  const initialTariffs = {
    'gpt-5': { version: 'v1', currency: 'USD', rates: { input: 2, output: 8 } },
  };
  await env.edit({
    id: 11, name: 'priced', type: 'openai', protocol: 'openai',
    base_url: 'https://priced.example/v1', models: ['gpt-5'],
    extra: { headers: { 'X-Keep': '1' }, tariffs: initialTariffs },
  });
  assert.equal(env.form.elements.tariffs.value, JSON.stringify(initialTariffs, null, 2));
  assert.deepEqual(JSON.parse(env.form.elements.extra.value), { headers: { 'X-Keep': '1' } });

  const updatedTariffs = {
    'gpt-5': { version: 'v2', currency: 'USD', rates: { input: 1.5, output: 6 } },
  };
  env.form.elements.tariffs.value = JSON.stringify(updatedTariffs, null, 2);
  await env.form.listeners.submit({ currentTarget: env.form, preventDefault() {} });
  const [url, payload] = env.calls.at(-1);
  assert.equal(url, '/api/admin/channels/11');
  assert.deepEqual(payload.extra.tariffs, updatedTariffs);
  assert.deepEqual(payload.extra.headers, { 'X-Keep': '1' });
});

test('clearing tariffs removes extra.tariffs on save', async () => {
  const env = await environment();
  await env.edit({
    id: 12, name: 'priced', type: 'openai', protocol: 'openai',
    base_url: 'https://priced.example/v1', models: ['gpt-5'],
    extra: { headers: { 'X-Keep': '1' }, tariffs: { '*': { version: 'v1', currency: 'USD', rates: { input: 1, output: 2 } } } },
  });
  env.form.elements.tariffs.value = '   ';
  await env.form.listeners.submit({ currentTarget: env.form, preventDefault() {} });
  const [url, payload] = env.calls.at(-1);
  assert.equal(url, '/api/admin/channels/12');
  assert.equal('tariffs' in payload.extra, false);
  assert.deepEqual(payload.extra.headers, { 'X-Keep': '1' });
});

test('invalid tariffs JSON or non-object value blocks submission with error toast', async () => {
  const env = await environment();
  await env.edit({
    id: 13, name: 'priced', type: 'openai', protocol: 'openai',
    base_url: 'https://priced.example/v1', models: ['gpt-5'], extra: {},
  });
  for (const invalid of ['{bad json', '[]', 'null', '"string"', '123']) {
    const callsBefore = env.calls.length;
    const toastsBefore = env.toasts.length;
    env.form.elements.tariffs.value = invalid;
    await env.form.listeners.submit({ currentTarget: env.form, preventDefault() {} });
    assert.equal(env.calls.length, callsBefore, `expected no submit for ${invalid}`);
    assert.equal(env.toasts.length, toastsBefore + 1);
    assert.equal(env.toasts.at(-1)[1], 'error');
  }
});

test('fill tariff template button populates valid pricing.py-compatible JSON', async () => {
  const env = await environment();
  env.channels.openCreate();
  assert.equal(env.form.elements.tariffs.value, '');

  env.form.elements.models.value = 'claude-sonnet-4, claude-opus-4';
  const fillBtn = env.getNode('fillTariffTemplateBtn');
  fillBtn.listeners.click();
  const parsed = JSON.parse(env.form.elements.tariffs.value);
  assert.ok(parsed['claude-sonnet-4']);
  assert.equal(typeof parsed['claude-sonnet-4'].version, 'string');
  assert.equal(typeof parsed['claude-sonnet-4'].currency, 'string');
  assert.equal(typeof parsed['claude-sonnet-4'].timezone, 'string');
  assert.ok(Array.isArray(parsed['claude-sonnet-4'].tiers));
  assert.ok(Array.isArray(parsed['claude-sonnet-4'].periods));
  assert.ok(Array.isArray(parsed['claude-sonnet-4'].periods[0].weekdays));

  // Verify backend pricing.py accepts the generated template without error.
  const status = execFileSync(python, [
    '-c',
    'import json, sys; from types import SimpleNamespace; from rotor.gateway.pricing import calculate_usage_cost; '
    + 'tariffs = json.loads(sys.argv[1]); '
    + 'ch = SimpleNamespace(extra={"tariffs": tariffs}); '
    + 'usage = SimpleNamespace(usage_source="provider", uncached_input_tokens=1000, cached_tokens=200, cache_write_tokens=100, cache_write_5m_tokens=0, cache_write_1h_tokens=0, completion_tokens=500); '
    + 'print(calculate_usage_cost(ch, logical_model="claude-sonnet-4", provider_model="claude-sonnet-4", usage=usage).status)',
    env.form.elements.tariffs.value,
  ], { cwd: root, encoding: 'utf8' }).trim();
  assert.equal(status, 'calculated');

  // Empty models falls back to "*" wildcard key.
  env.form.elements.models.value = '';
  fillBtn.listeners.click();
  assert.ok(JSON.parse(env.form.elements.tariffs.value)['*']);
});

test('missing tariffs form field degrades safely and preserves existing extra.tariffs', async () => {
  const env = await environment({ includeTariffsField: false });
  const existingTariffs = { '*': { version: 'v1', currency: 'USD', rates: { input: 1, output: 4 } } };
  await env.edit({
    id: 14, name: 'legacy-mock', type: 'openai', protocol: 'openai',
    base_url: 'https://legacy.example/v1', models: ['gpt-5'],
    extra: { tariffs: existingTariffs },
  });
  await env.form.listeners.submit({ currentTarget: env.form, preventDefault() {} });
  const [url, payload] = env.calls.at(-1);
  assert.equal(url, '/api/admin/channels/14');
  assert.deepEqual(payload.extra.tariffs, existingTariffs);
});
