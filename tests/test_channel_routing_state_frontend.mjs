import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import test from 'node:test';
import vm from 'node:vm';

const source = await readFile(new URL('../src/rotor/frontend/pages/channels.js', import.meta.url), 'utf8');
const translations = await readFile(new URL('../src/rotor/frontend/config.js', import.meta.url), 'utf8');

const channel = {
  id: 1, name: 'openai-pro', type: 'openai', protocol: 'openai_responses',
  base_url: 'http://192.168.4.1:9090/v1', enabled: true, priority: 1, weight: 1,
  models: ['gpt-5.6-terra'], extra: {},
  total_requests: 4, success_requests: 3, failed_requests: 1,
};

// Mount the production page module with controlled timers so polling behavior is
// observable without waiting on wall-clock time.
async function mount({
  language, routingResponses, routingError = null, timers = [],
  failReset = null, confirmResult = true, channels = [channel],
  elements = {}, activeElement = null,
}) {
  let html = '';
  let renders = 0;
  const container = {
    get innerHTML() { return html; },
    set innerHTML(value) { html = value; renders += 1; },
  };
  const window = {};
  vm.runInNewContext(translations, { window });
  const pending = [...routingResponses];
  const listeners = {};
  const document = {
    hidden: false,
    activeElement,
    getElementById: (id) => (id === 'channels' ? container : (elements[id] ?? null)),
    querySelector: () => null,
    querySelectorAll: () => [],
    addEventListener(name, fn) { listeners[name] = fn; },
  };
  const context = vm.createContext({
    document,
    window: {},
    Element: class {},
    setTimeout: (fn, ms) => { timers.push({ fn, ms }); return timers.length; },
    clearTimeout: (id) => { if (timers[id - 1]) timers[id - 1].cancelled = true; },
    confirm: () => confirmResult,
    setImmediate,
  });
  const requests = [];
  const apiCalls = [];
  const toasts = [];
  const bindings = {
    api: async (url, options = {}) => {
      requests.push(url);
      apiCalls.push({ url, method: options.method || 'GET' });
      if (url.endsWith('/routing-state')) {
        if (routingError) throw new Error(routingError);
        const response = pending.length > 1 ? pending.shift() : pending[0] ?? { cooldowns: [] };
        if (response instanceof Error) throw response;
        return typeof response === 'function' ? response() : response;
      }
      if (url.endsWith('/cooldown/reset')) {
        if (failReset) throw new Error(failReset);
        return { channel_id: 1, released: ['gpt-5.6-terra'] };
      }
      if (url.endsWith('/test')) {
        return { ok: true, latency_ms: 12, models: ['gpt-5.6-terra'] };
      }
      if (/\/api\/admin\/channels\/\d+$/.test(url) && !options.method) {
        return channels.find((entry) => url.endsWith(`/${entry.id}`)) ?? channels[0];
      }
      return channels;
    },
    t: (key) => window.ROTOR_UI_CONFIG.locales[language][key] ?? key,
    escapeHtml: (value) => String(value ?? '')
      .replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;')
      .replaceAll('"', '&quot;'),
    parseCsv: () => [], parseJson: () => ({}),
    refreshIcons() {}, toast: (...args) => toasts.push(args), badge: () => '',
    statusBadge: () => '',
    skeletonCards() {}, showInline() {}, hideInline() {},
  };
  const module = new vm.SourceTextModule(source, { context });
  await module.link((specifier) => {
    const names = specifier.includes('api.js') ? ['api', 'copyText']
      : specifier.includes('i18n.js') ? ['t']
        : specifier.includes('channel-form.js') ? ['channelDefaults', 'rememberChannelDefaults', 'applyChannelDefaults']
          : ['escapeHtml', 'parseCsv', 'parseJson', 'badge', 'statusBadge', 'skeletonCards', 'showInline', 'hideInline', 'refreshIcons', 'toast'];
    return new vm.SyntheticModule(names, function () {
      names.forEach((name) => this.setExport(name, bindings[name] ?? (() => {})));
    }, { context });
  });
  await module.evaluate();
  return {
    namespace: module.namespace, container, requests, apiCalls, timers, toasts, document,
    get renders() { return renders; },
    setHidden(value) { document.hidden = value; return listeners.visibilitychange?.(); },
    dispatchKeydown(key) { return listeners.keydown?.({ key }); },
  };
}

async function render(language, cooldowns, options = {}) {
  const page = await mount({ language, routingResponses: [{ cooldowns }], ...options });
  await page.namespace.load();
  const html = page.container.innerHTML;
  page.namespace.unload();
  return html;
}

const cooldown = (overrides = {}) => ({
  model: 'gpt-5.6-terra', channel_id: 1, channel_name: 'openai-pro',
  phase: 'cooldown', remaining_seconds: 17, cooldown_seconds: 30,
  known_channel: true, ...overrides,
});

const openDetail = (page, id = '1') => page.namespace.onClick({
  dataset: {},
  closest: (selector) => (selector === '[data-channel-detail]' ? { dataset: { channelDetail: String(id) } } : null),
});

test('main channels table omits cooldown badges and cooling status filter option', async () => {
  const html = await render('zh-CN', [cooldown()]);
  assert.match(html, /<table class="channels-table">/);
  assert.match(html, /<thead>/);
  assert.match(html, /<tbody>/);
  assert.equal((html.match(/<tr class="channel-row/g) || []).length, 1);
  assert.doesNotMatch(html, /cooldown-badge/);
  assert.doesNotMatch(html, /data-channel-cooldown-reset/);
  assert.doesNotMatch(html, /<option value="cooling"/);
});

test('detail modal merges cooling and healthy models with one-click cooldown reset', async () => {
  const richChannel = {
    ...channel,
    models: ['healthy-alpha', 'gpt-5.6-terra', 'healthy-beta'],
  };
  const page = await mount({
    language: 'en',
    routingResponses: [{ cooldowns: [cooldown()] }],
    channels: [richChannel],
  });
  await page.namespace.load();
  assert.doesNotMatch(page.container.innerHTML, /cooldown-badge/);
  assert.doesNotMatch(page.container.innerHTML, /data-channel-cooldown-reset/);

  await openDetail(page, '1');
  const html = page.container.innerHTML;
  const modalHtml = html.slice(html.indexOf('channel-detail-modal'));
  assert.match(modalHtml, /data-channel-cooldown-reset="1"/);
  assert.match(modalHtml, /Clear cooldown/);
  assert.match(modalHtml, /btn-tiny/);
  assert.match(modalHtml, /ch-model-item cooling/);
  assert.match(modalHtml, /Cooling · 17s/);
  assert.ok(modalHtml.indexOf('gpt-5.6-terra') < modalHtml.indexOf('healthy-alpha'), 'cooling model should appear before healthy models');
  assert.ok(modalHtml.indexOf('healthy-alpha') < modalHtml.indexOf('healthy-beta'));
  page.namespace.unload();
});

test('reset clears the channel via the API and refreshes detail modal state', async () => {
  const timers = [];
  const page = await mount({
    language: 'en',
    routingResponses: [{ cooldowns: [cooldown()] }, { cooldowns: [] }],
    timers,
  });
  await page.namespace.load();
  await openDetail(page, '1');
  assert.match(page.container.innerHTML, /cooldown-badge/);

  await page.namespace.onClick({
    closest: (selector) => (selector.includes('cooldown-reset')
      ? { dataset: { channelCooldownReset: '1' } }
      : null),
  });

  const reset = page.requests.findIndex((url) => url.endsWith('/cooldown/reset'));
  assert.ok(reset >= 0, page.requests.join(', '));
  assert.doesNotMatch(page.container.innerHTML, /cooldown-badge/);
  assert.doesNotMatch(page.container.innerHTML, /data-channel-cooldown-reset/);
  page.namespace.unload();
});

test('a rejected reset surfaces the error and keeps the badge in detail modal', async () => {
  const timers = [];
  const page = await mount({
    language: 'en',
    routingResponses: [{ cooldowns: [cooldown()] }],
    timers,
    failReset: '404 No cooldown for model',
  });
  await page.namespace.load();
  await openDetail(page, '1');
  await page.namespace.onClick({
    closest: (selector) => (selector.includes('cooldown-reset')
      ? { dataset: { channelCooldownReset: '1' } }
      : null),
  });
  assert.match(page.container.innerHTML, /cooldown-badge/);
  assert.ok(page.toasts.some(([message, type]) => type === 'error'
    && message.includes('No cooldown for model')));
  page.namespace.unload();
});

test('a declined confirmation sends no reset request', async () => {
  const page = await mount({
    language: 'en',
    routingResponses: [{ cooldowns: [cooldown()] }],
    confirmResult: false,
  });
  await page.namespace.load();
  await openDetail(page, '1');
  await page.namespace.onClick({
    closest: (selector) => (selector.includes('cooldown-reset')
      ? { dataset: { channelCooldownReset: '1' } }
      : null),
  });
  assert.ok(!page.requests.some((url) => url.includes('/cooldown/reset')));
  assert.match(page.container.innerHTML, /cooldown-badge/);
  page.namespace.unload();
});

test('every runtime-state message exists in both locales', () => {
  const window = {};
  vm.runInNewContext(translations, { window });
  const keys = [
    'coolingDown', 'coolingDownHint', 'coolingDownBadge', 'coolingDownShort',
    'coolingDownUnknownChannel', 'recoveryProbeBadge', 'recoveryProbeShort',
    'routingStateUnavailable', 'modelsAndCooldown', 'modelHealthy', 'coolingModelsCount',
  ];
  for (const key of keys) {
    for (const language of ['zh-CN', 'en']) {
      const value = window.ROTOR_UI_CONFIG.locales[language][key];
      assert.equal(typeof value, 'string', `${language}.${key} missing`);
      assert.ok(value.length > 0, `${language}.${key} empty`);
    }
  }
});

test('detail modal surfaces cooldown state with model and remaining seconds in zh-CN', async () => {
  const page = await mount({ language: 'zh-CN', routingResponses: [{ cooldowns: [cooldown()] }] });
  await page.namespace.load();
  assert.doesNotMatch(page.container.innerHTML, /cooldown-badge/);
  await openDetail(page, '1');
  const html = page.container.innerHTML;
  assert.match(html, /ch-model-item cooling/);
  assert.match(html, /cooldown-badge/);
  assert.match(html, /gpt-5\.6-terra/);
  assert.match(html, /17s/);
  assert.match(html, /冷却中/);
  page.namespace.unload();
});

test('recovery probe and cooling phases use distinct badges in detail modal', async () => {
  const page = await mount({
    language: 'en',
    routingResponses: [{ cooldowns: [cooldown({ model: 'glm-5.3', phase: 'probe', remaining_seconds: 0 })] }],
  });
  await page.namespace.load();
  await openDetail(page, '1');
  const html = page.container.innerHTML;
  assert.match(html, /ch-model-item probing/);
  assert.match(html, /badge info cooldown-badge/);
  assert.match(html, /glm-5\.3/);
  assert.match(html, /Recovery probe/);
  page.namespace.unload();
});

test('a cooling channel renders cooling and probe phases ordered by severity before healthy models', async () => {
  const page = await mount({
    language: 'en',
    channels: [{ ...channel, models: ['healthy-model', 'probe-model', 'cool-model'] }],
    routingResponses: [{
      cooldowns: [
        cooldown({ model: 'probe-model', phase: 'probe', remaining_seconds: 0 }),
        cooldown({ model: 'cool-model', remaining_seconds: 9 }),
      ],
    }],
  });
  await page.namespace.load();
  await openDetail(page, '1');
  const html = page.container.innerHTML;
  const modalHtml = html.slice(html.indexOf('channel-detail-modal'));
  assert.ok(modalHtml.indexOf('cool-model') < modalHtml.indexOf('probe-model'));
  assert.ok(modalHtml.indexOf('probe-model') < modalHtml.indexOf('healthy-model'));
  assert.equal((modalHtml.match(/cooldown-badge/g) || []).length, 2);
  page.namespace.unload();
});

test('channels without cooldown entries render no badge or reset button in detail modal', async () => {
  const page = await mount({ language: 'en', routingResponses: [{ cooldowns: [] }] });
  await page.namespace.load();
  await openDetail(page, '1');
  const html = page.container.innerHTML;
  assert.doesNotMatch(html, /cooldown-badge/);
  assert.doesNotMatch(html, /data-channel-cooldown-reset/);
  assert.doesNotMatch(html, /inline-result error/);
  page.namespace.unload();
});

test('unknown runtime error is reported without breaking the channel table', async () => {
  const html = await render('en', [], { routingError: 'boom' });
  assert.match(html, /Could not read runtime cooldown state/);
  assert.match(html, /boom/);
  assert.match(html, /<table class="channels-table">/);
  assert.match(html, /openai-pro/);
});

test('cooldown entries for deleted channels are surfaced separately', async () => {
  const html = await render('en', [cooldown({ model: 'gone-model', channel_id: 42, channel_name: null, known_channel: false })]);
  assert.match(html, /Deleted channel #42/);
  assert.match(html, /gone-model/);
  assert.doesNotMatch(html, /cooldown-badge/);
});

test('active cooldowns switch to slower polling once they clear', async () => {
  const timers = [];
  const page = await mount({
    language: 'en',
    routingResponses: [{ cooldowns: [cooldown()] }, { cooldowns: [] }],
    timers,
  });
  await page.namespace.load();
  await openDetail(page, '1');
  assert.equal(timers.length, 1);
  assert.equal(timers[0].ms, 5000);
  assert.match(page.container.innerHTML, /cooldown-badge/);

  // The poll replaces stale badges once the backend reports the channel healthy.
  await timers[0].fn();
  assert.doesNotMatch(page.container.innerHTML, /cooldown-badge/);
  assert.equal(timers.length, 2);
  assert.equal(timers[1].ms, 15000, 'healthy channels continue polling at a slower rate');
  page.namespace.unload();
});

test('leaving the page cancels pending polling', async () => {
  const timers = [];
  const page = await mount({ language: 'en', routingResponses: [{ cooldowns: [cooldown()] }], timers });
  await page.namespace.load();
  assert.equal(timers.length, 1);
  page.namespace.unload();
  const before = page.requests.length;
  await timers[0].fn();
  assert.equal(page.requests.length, before, 'no refetch after unload');
});

test('cooldowns are keyed by model and channel, not by channel alone', async () => {
  const timers = [];
  const page = await mount({
    language: 'en',
    routingResponses: [{ cooldowns: [
      cooldown({ model: 'alpha', remaining_seconds: 4 }),
      cooldown({ model: 'beta', remaining_seconds: 12 }),
      cooldown({ model: 'alpha', channel_id: 9, channel_name: null, known_channel: false }),
    ] }],
    timers,
  });
  await page.namespace.load();
  await openDetail(page, '1');
  const html = page.container.innerHTML;
  assert.equal((html.match(/cooldown-badge/g) || []).length, 2);
  assert.match(html, /Deleted channel #9/);
  page.namespace.unload();
});

test('a routing-state failure schedules another read and recovers', async () => {
  const timers = [];
  const page = await mount({
    language: 'en', routingResponses: [new Error('down'), { cooldowns: [cooldown()] }], timers,
  });
  await page.namespace.load();
  await openDetail(page, '1');
  assert.equal(timers.length, 1);
  assert.equal(timers[0].ms, 15000);
  assert.match(page.container.innerHTML, /Could not read runtime cooldown state/);
  await timers[0].fn();
  assert.doesNotMatch(page.container.innerHTML, /Could not read runtime cooldown state/);
  assert.match(page.container.innerHTML, /cooldown-badge/);
  assert.equal(timers[1].ms, 5000);
  page.namespace.unload();
});

test('an initially healthy page discovers a later cooldown', async () => {
  const page = await mount({
    language: 'en', routingResponses: [{ cooldowns: [] }, { cooldowns: [cooldown()] }],
  });
  await page.namespace.load();
  await openDetail(page, '1');
  assert.doesNotMatch(page.container.innerHTML, /cooldown-badge/);
  assert.equal(page.timers[0]?.ms, 15000);
  await page.timers[0].fn();
  assert.match(page.container.innerHTML, /cooldown-badge/);
  assert.equal(page.timers[1].ms, 5000);
  page.namespace.unload();
});

test('unchanged routing snapshots keep the existing toolbar in place', async () => {
  const page = await mount({ language: 'en', routingResponses: [{ cooldowns: [cooldown()] }] });
  await page.namespace.load();
  const before = page.renders;
  await page.timers[0].fn();
  assert.equal(page.renders, before, 'unchanged polling must not replace the search input');
  page.namespace.unload();
});

test('a polling response received after unload does not render or restart polling', async () => {
  let resolve;
  const response = new Promise((done) => { resolve = done; });
  const page = await mount({
    language: 'en', routingResponses: [{ cooldowns: [cooldown()] }, () => response],
  });
  await page.namespace.load();
  await openDetail(page, '1');
  const request = page.timers[0].fn();
  page.namespace.unload();
  const before = page.renders;
  resolve({ cooldowns: [] });
  await request;
  assert.equal(page.renders, before);
  assert.equal(page.timers.length, 1);
  assert.match(page.container.innerHTML, /cooldown-badge/);
});

test('an initial routing response received after unload does not render or schedule polling', async () => {
  let resolve;
  const response = new Promise((done) => { resolve = done; });
  const page = await mount({ language: 'en', routingResponses: [() => response] });
  const loading = page.namespace.load();
  page.namespace.unload();
  const before = page.renders;
  resolve({ cooldowns: [cooldown()] });
  await loading;
  assert.equal(page.renders, before);
  assert.equal(page.timers.length, 0);
});

test('hidden pages pause polling and refresh when visible again', async () => {
  const page = await mount({
    language: 'en', routingResponses: [{ cooldowns: [cooldown()] }, { cooldowns: [] }],
  });
  await page.namespace.load();
  await openDetail(page, '1');
  await page.setHidden(true);
  assert.equal(page.timers[0].cancelled, true);
  const before = page.requests.length;
  await page.timers[0].fn();
  assert.equal(page.requests.length, before);
  await page.setHidden(false);
  assert.doesNotMatch(page.container.innerHTML, /cooldown-badge/);
  assert.equal(page.timers[1].ms, 15000);
  page.namespace.unload();
  await page.setHidden(true);
  await page.setHidden(false);
  assert.equal(page.requests.length, before + 1, 'visibility events do not restart an unloaded page');
});

test('provider filter options escape HTML special characters', async () => {
  const xssProvider = '"><script>alert(1)</script>';
  const html = await render('en', [], { channels: [{ ...channel, type: xssProvider }] });
  assert.doesNotMatch(html, /<script>alert\(1\)<\/script>/);
  assert.match(html, /<option value="&quot;&gt;&lt;script&gt;alert\(1\)&lt;\/script&gt;"\s*>&quot;&gt;&lt;script&gt;alert\(1\)&lt;\/script&gt;<\/option>/);
});

test('onClick resolves channel actions when clicking nested svg/path icons', async () => {
  const modalClasses = new Set(['hidden']);
  const channelModal = {
    classList: {
      add(name) { modalClasses.add(name); },
      remove(name) { modalClasses.delete(name); },
      contains(name) { return modalClasses.has(name); },
    },
  };
  const probeResult = { className: '' };
  const page = await mount({
    language: 'en',
    routingResponses: [{ cooldowns: [] }],
    elements: { channelModal, probeResult },
  });
  await page.namespace.load();

  const svgChild = (attr, dataset) => ({
    dataset: {},
    closest: (selector) => (selector === `[${attr}]` ? { dataset } : null),
  });

  assert.equal(await page.namespace.onClick(svgChild('data-channel-edit', { channelEdit: '1' })), true);
  assert.ok(page.apiCalls.some((c) => c.url === '/api/admin/channels/1' && c.method === 'GET'));

  assert.equal(await page.namespace.onClick(svgChild('data-channel-toggle', { channelToggle: '1', enabled: 'true' })), true);
  assert.ok(page.apiCalls.some((c) => c.url === '/api/admin/channels/1/disable' && c.method === 'POST'));

  assert.equal(await page.namespace.onClick(svgChild('data-channel-test', { channelTest: '1' })), true);
  assert.ok(page.apiCalls.some((c) => c.url === '/api/admin/channels/1/test' && c.method === 'POST'));

  assert.equal(await page.namespace.onClick(svgChild('data-channel-delete', { channelDelete: '1' })), true);
  assert.ok(page.apiCalls.some((c) => c.url === '/api/admin/channels/1' && c.method === 'DELETE'));

  page.namespace.unload();
});

test('render preserves focus and caret selection on #chSearch', async () => {
  let focused = false;
  let selection = null;
  const searchInput = {
    id: 'chSearch',
    selectionStart: 2,
    selectionEnd: 5,
    addEventListener() {},
    focus() { focused = true; },
    setSelectionRange(start, end) { selection = [start, end]; },
  };
  const page = await mount({
    language: 'en',
    routingResponses: [{ cooldowns: [] }],
    elements: { chSearch: searchInput },
    activeElement: searchInput,
  });
  await page.namespace.load();
  assert.equal(focused, true);
  assert.deepEqual(selection, [2, 5]);
  page.namespace.unload();
});

test('channel table row omits full base_url and model list in favor of summary and detail button', async () => {
  const richChannel = {
    ...channel,
    id: 5,
    name: 'multi-model-upstream',
    base_url: 'https://api.compact-example.test/v1/deep/path',
    models: ['model-1', 'model-2', 'model-3', 'model-4', 'model-5', 'model-6'],
    extra: {
      tariffs: {
        'model-1': { version: 'v1', currency: 'USD', rates: { input: 1, output: 2 } },
        'model-2': { version: 'v1', currency: 'USD', rates: { input: 2, output: 4 } },
      },
    },
  };
  const html = await render('en', [], { channels: [richChannel] });
  assert.match(html, /<table class="channels-table">/);
  assert.doesNotMatch(html, /api\.compact-example\.test/);
  assert.doesNotMatch(html, /model-5/);
  assert.doesNotMatch(html, /model-6/);
  assert.match(html, /data-channel-detail="5"/);
  assert.match(html, /data-channel-test="5"/);
  assert.match(html, /data-channel-edit="5"/);
  assert.match(html, /6 models/);
  assert.match(html, /75%/);
  assert.match(html, /P1/);
  assert.doesNotMatch(html, /channel-detail-modal/);
});

test('channel detail modal opens from nested icon click, shows full details, and closes via button or Escape', async () => {
  const richChannel = {
    ...channel,
    id: 9,
    name: 'detail-upstream',
    protocol: 'openai_responses',
    base_url: 'https://api.detail-example.test/v1/responses',
    models: ['m-alpha', 'm-beta', 'm-gamma', 'm-delta', 'm-epsilon', 'm-zeta'],
    extra: {
      tariffs: {
        'm-alpha': { version: 'v1', currency: 'USD', rates: { input: 1, output: 3 } },
        'm-beta': { version: 'v1', currency: 'USD', rates: { input: 2, output: 6 } },
      },
    },
  };
  const page = await mount({
    language: 'en',
    routingResponses: [{ cooldowns: [] }],
    channels: [richChannel],
  });
  await page.namespace.load();
  assert.doesNotMatch(page.container.innerHTML, /channel-detail-modal/);

  const nestedDetailIcon = {
    dataset: {},
    closest: (selector) => (selector === '[data-channel-detail]' ? { dataset: { channelDetail: '9' } } : null),
  };
  assert.equal(await page.namespace.onClick(nestedDetailIcon), true);

  const modalHtml = page.container.innerHTML;
  assert.match(modalHtml, /channel-detail-modal/);
  assert.match(modalHtml, /https:\/\/api\.detail-example\.test\/v1\/responses/);
  for (const model of richChannel.models) {
    assert.ok(modalHtml.includes(model), `expected detail modal to list ${model}`);
  }
  assert.match(modalHtml, /openai_responses/);
  assert.match(modalHtml, /Configured \(2\)/);

  const nestedCloseIcon = {
    dataset: {},
    closest: (selector) => (selector === '[data-channel-detail-close]' ? { dataset: { channelDetailClose: '' } } : null),
  };
  assert.equal(await page.namespace.onClick(nestedCloseIcon), true);
  assert.doesNotMatch(page.container.innerHTML, /channel-detail-modal/);

  assert.equal(await page.namespace.onClick(nestedDetailIcon), true);
  assert.match(page.container.innerHTML, /channel-detail-modal/);
  page.dispatchKeydown('Escape');
  assert.doesNotMatch(page.container.innerHTML, /channel-detail-modal/);

  page.namespace.unload();
});

test('channel table and detail modal i18n keys exist in both locales', () => {
  const window = {};
  vm.runInNewContext(translations, { window });
  const keys = [
    'channelDetails', 'details', 'modelsCount', 'tariffsBadge',
    'tariffsStatus', 'tariffsConfigured', 'tariffsNotConfigured',
    'quotaDetails', 'requestStats', 'close',
    'channelCol', 'statusCol', 'quotaCol', 'modelsCol',
    'trafficCol', 'priorityCol', 'actionsCol',
    'modelsAndCooldown', 'modelHealthy', 'coolingModelsCount',
    'coolingDownShort', 'recoveryProbeShort',
  ];
  for (const key of keys) {
    for (const language of ['zh-CN', 'en']) {
      const value = window.ROTOR_UI_CONFIG.locales[language][key];
      assert.equal(typeof value, 'string', `${language}.${key} missing`);
      assert.ok(value.length > 0, `${language}.${key} empty`);
    }
  }
});
