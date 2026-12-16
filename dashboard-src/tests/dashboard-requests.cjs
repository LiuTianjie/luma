const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const Module = require('node:module');
const test = require('node:test');
const ts = require('typescript');
function load(name, imports = {}) {
  const filename = path.resolve(__dirname, '../src', name.replace(/\.ts$/, '') + '.ts');
  const mod = new Module(filename, module);
  mod.paths = module.paths;
  mod.require = (id) => imports[id] || imports[id.replace(/\.ts$/, '')] || require(id);
  mod._compile(ts.transpileModule(fs.readFileSync(filename, 'utf8'), { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 } }).outputText, filename);
  return mod.exports;
}
test('independent pages skip fleet queries and node consumers use the light scope', () => {
  const { dashboardScopeForPage: scope } = load('dashboardScope');
  for (const page of ['deployments', 'addons', 'credentials', 'security']) assert.equal(scope(page), 'none');
  assert.equal(scope('builder'), 'nodes');
  for (const path of ['/fleet/join', '/fleet/regions', '/terminal/node/manager']) assert.equal(scope('nodes', path), 'nodes');
  assert.equal(scope('maintenance', '/settings/maintenance'), 'nodes');
  assert.equal(scope('nodes', '/fleet'), 'fleet');
  assert.equal(scope('nodes', '/fleet/nodes/manager'), 'full');
  assert.equal(scope('nodes', '/fleet/network'), 'network');
  assert.equal(scope('setup'), 'setup');
  for (const [page, expected] of [['overview', 'overview'], ['applications', 'applications'], ['deploy', 'none'], ['storage', 'storage'], ['observability', 'directory']]) assert.equal(scope(page), expected);
  assert.equal(scope('applications', '/apps/my-app/metrics'), 'application');
  assert.equal(scope('storage', '/storage/governance'), 'none');
  assert.equal(scope('deploy', '/create/image'), 'deploy');
  assert.equal(scope('observability', '/observe/metrics'), 'metrics');
  const { dashboardQueryForRoute: query } = load('dashboardScope');
  assert.equal(query('application', '/apps/app%2Fone/overview', ''), 'app=app%2Fone');
  assert.equal(query('applications', '/apps', '?q=api&offset=50&tab=ignored'), 'q=api&offset=50');
});
test('alert tabs fetch only displayed resources, preserving auth and cancellation', async () => {
  const calls = [];
  const { fetchAlertTab } = load('alertingApi', { './apiClient': { apiGet: async (...args) => { calls.push(args); return { items: [] }; } } });
  const signal = new AbortController().signal;
  for (const [tab, paths] of [
    ['alerts', ['overview', 'incidents?limit=50&status=firing', 'source-silences']],
    ['rules', ['overview', 'presets', 'rules', 'channels']],
    ['notifications', ['overview', 'channels', 'deliveries?limit=50']],
  ]) {
    calls.length = 0;
    await fetchAlertTab(tab, 'token', 'firing', signal);
    assert.deepEqual(calls.map(c => c[0]), paths.map(p => '/v1/alerting/' + p));
    assert.ok(calls.every(c => c[1] === 'token' && c[2] === signal));
  }
});

// Small hook runner backed by real TanStack Query QueryClient + QueryObserver:
// exercises effects, cleanup, caching and pending network responses without a browser.
const rq = require('@tanstack/react-query');
let activeManagedTimers = new Map();
let nextManagedTimerId = 0;
rq.timeoutManager.setTimeoutProvider({
  setTimeout(fn, delay) { const id = ++nextManagedTimerId; activeManagedTimers.set(id, { fn, delay }); return id; },
  clearTimeout(id) { activeManagedTimers.delete(id); },
  setInterval(fn, delay) { const id = ++nextManagedTimerId; activeManagedTimers.set(id, { fn, delay, interval: true }); return id; },
  clearInterval(id) { activeManagedTimers.delete(id); },
});

function hookRunner() {
  const managedTimers = new Map();
  activeManagedTimers = managedTimers;
  const slots = []; let cursor = 0; const effects = [];
  const react = {
    useContext() { return undefined; },
    useState(initial) { const i = cursor++; if (!(i in slots)) slots[i] = typeof initial === 'function' ? initial() : initial; return [slots[i], v => { slots[i] = typeof v === 'function' ? v(slots[i]) : v; }]; },
    useRef(initial) { const i = cursor++; return slots[i] ||= { current: initial }; },
    useMemo(fn, deps) { const i = cursor++; const old = slots[i]; if (!old || deps.some((v, n) => v !== old.deps[n])) slots[i] = { deps, value: fn() }; return slots[i].value; },
    useCallback(fn, deps) { const i = cursor++; const old = slots[i]; if (!old || deps.some((v, n) => v !== old.deps[n])) slots[i] = { deps, fn }; return slots[i].fn; },
    useEffect(fn, deps) { const i = cursor++; const old = slots[i]; if (!old || !deps || deps.some((v, n) => v !== old.deps[n])) effects.push(() => { old?.cleanup?.(); slots[i] = { deps, cleanup: fn() }; }); },
  };
  const apiClient = load('apiClient');
  const queryClientModule = load('queryClient', { react, '@tanstack/react-query': rq, './apiClient': apiClient });
  const testClient = queryClientModule.createDashboardQueryClient();
  const observers = [];
  const reactQuery = {
    ...rq,
    useQuery(options, client) {
      const activeClient = client || testClient;
      const defaulted = activeClient.defaultQueryOptions(options);
      const [observer] = react.useState(() => {
        const created = new rq.QueryObserver(activeClient, defaulted);
        observers.push(created);
        return created;
      });
      const result = observer.getOptimisticResult(defaulted);
      react.useEffect(() => {
        observer.setOptions(defaulted);
      }, [defaulted, observer]);
      react.useEffect(() => {
        const unsub = observer.subscribe(() => {});
        return () => unsub();
      }, [observer]);
      return result;
    },
  };
  const { useDashboardData } = load('useDashboardData', {
    react,
    '@tanstack/react-query': reactQuery,
    './apiClient': apiClient,
    './queryClient': { ...queryClientModule, queryClient: testClient, useDashboardQueryClient: () => testClient },
  });
  return {
    render(scope, query, token = 'token', onUnauthorized) {
      cursor = 0;
      const value = useDashboardData(scope, query, token, onUnauthorized);
      effects.splice(0).forEach(fn => fn());
      return value;
    },
    close() {
      slots.forEach(s => s?.cleanup?.());
      observers.forEach(o => { o.destroy(); o.getCurrentQuery()?.destroy(); });
      testClient.clear();
      managedTimers.clear();
    },
  };
}
test('dashboard deduplicates refreshes, aborts old scope, ignores stale responses, skips independent pages', async () => {
  const previous = { window: global.window, document: global.document, localStorage: global.localStorage, fetch: global.fetch };
  const timers = new Map(); let timerId = 0; const calls = [];
  global.window = { location: { hostname: 'example.com' }, setTimeout(fn) { timers.set(++timerId, fn); return timerId; }, clearTimeout(id) { timers.delete(id); } };
  global.document = { visibilityState: 'visible', addEventListener() {}, removeEventListener() {} };
  global.localStorage = { getItem: () => 'token', setItem() {}, removeItem() {} };
  global.fetch = (url, options) => new Promise(resolve => calls.push({ url, options, resolve }));
  const runner = hookRunner();
  try {
    const first = runner.render('full');
    const waiting = first.loadDashboard();
    assert.equal(first.loadDashboard(), waiting);
    assert.equal(calls.length, 1);
    const second = runner.render('nodes');
    assert.ok(calls[0].options.signal.aborted);
    assert.equal(calls[1].url, '/v1/dashboard?scope=nodes');
    const current = second.loadDashboard();
    calls[1].resolve({ ok: true, text: async () => JSON.stringify({ nodes: [{ name: 'new' }] }) });
    await current;
    calls[0].resolve({ ok: true, text: async () => JSON.stringify({ nodes: [{ name: 'old' }] }) });
    await waiting;
    assert.equal(runner.render('nodes').payload.nodes[0].name, 'new');
    const list = runner.render('applications', 'offset=0');
    const listRequest = list.loadDashboard();
    calls[2].resolve({ ok: true, text: async () => JSON.stringify({ services: [{ name: 'first' }] }) });
    await listRequest;
    const filtered = runner.render('applications', 'q=next');
    assert.equal(filtered.payload.services[0].name, 'first');
    const filteredRequest = filtered.loadDashboard();
    assert.ok(calls[3].url.endsWith('&q=next'));
    calls[3].resolve({ ok: true, text: async () => JSON.stringify({ services: [{ name: 'next' }] }) });
    await filteredRequest;
    assert.equal(runner.render('applications', 'q=next').payload.services[0].name, 'next');
    const independent = runner.render('none');
    await independent.loadDashboard();
    assert.equal(calls.length, 4);
    assert.equal(independent.payload, null);
  } finally { runner.close(); Object.assign(global, previous); }
});

test('recent pages render immediately on return while refreshing, with expiry and token isolation', async () => {
  const previous = { window: global.window, document: global.document, localStorage: global.localStorage, fetch: global.fetch };
  const originalNow = Date.now;
  let now = 1000;
  Date.now = () => now;
  const calls = [];
  global.window = { location: { hostname: 'example.com' }, setTimeout() { return 1; }, clearTimeout() {} };
  global.document = { visibilityState: 'visible', addEventListener() {}, removeEventListener() {} };
  global.localStorage = { getItem: () => 'token', setItem() {}, removeItem() {} };
  global.fetch = (url, options) => new Promise(resolve => calls.push({ url, options, resolve }));
  const runner = hookRunner();
  const complete = async (view, payload) => {
    const request = view.loadDashboard();
    calls.at(-1).resolve({ ok: true, text: async () => JSON.stringify(payload) });
    await request;
  };
  try {
    await complete(runner.render('applications'), { services: [{ name: 'cached-app' }] });
    await complete(runner.render('fleet'), { nodes: [{ name: 'cached-node' }] });
    const returning = runner.render('applications');
    assert.equal(returning.payload.services[0].name, 'cached-app');
    assert.equal(calls.at(-1).url, '/v1/dashboard?scope=applications');
    await complete(returning, { services: [{ name: 'fresh-app' }] });
    assert.equal(runner.render('applications').payload.services[0].name, 'fresh-app');
    await complete(runner.render('fleet'), { nodes: [{ name: 'node' }] });
    assert.equal(runner.render('applications', 'q=different').payload, null, 'a different filter cannot restore the previous page');
    runner.render('none');
    now += 60001;
    const expired = runner.render('applications');
    assert.equal(expired.payload, null, 'old pages must return to a loading state');
    await complete(expired, { services: [{ name: 'fresh-app' }] });
    runner.render('none', undefined, 'other-token');
    assert.equal(runner.render('applications', undefined, 'other-token').payload, null, 'credentials cannot reuse the old account snapshot');
    assert.equal(calls.at(-1).options.headers.Authorization, 'Bearer other-token');
  } finally {
    runner.close(); Date.now = originalNow; Object.assign(global, previous);
  }
});

test('a rejected credential clears all saved pages', async () => {
  const previous = { window: global.window, document: global.document, localStorage: global.localStorage, fetch: global.fetch };
  const calls = [];
  global.window = { location: { hostname: 'example.com' }, setTimeout() { return 1; }, clearTimeout() {} };
  global.document = { visibilityState: 'visible', addEventListener() {}, removeEventListener() {} };
  global.localStorage = { getItem: () => 'token', setItem() {}, removeItem() {} };
  global.fetch = (url, options) => new Promise(resolve => calls.push({ url, options, resolve }));
  const runner = hookRunner();
  try {
    const apps = runner.render('applications');
    const request = apps.loadDashboard();
    calls[0].resolve({ ok: true, text: async () => JSON.stringify({ services: [{ name: 'app' }] }) });
    await request;
    const nodes = runner.render('fleet');
    const rejected = nodes.loadDashboard();
    calls[1].resolve({ ok: false, status: 401, text: async () => JSON.stringify({ error: 'unauthorized' }) });
    await rejected;
    assert.equal(runner.render('applications').payload, null);
  } finally { runner.close(); Object.assign(global, previous); }
});

test('a browser session sends no Authorization header and a rejected session signs the browser out', async () => {
  const previous = { window: global.window, document: global.document, fetch: global.fetch };
  const calls = [];
  let signedOut = 0;
  global.window = { location: { hostname: 'example.com' }, setTimeout() { return 1; }, clearTimeout() {} };
  global.document = { visibilityState: 'visible', addEventListener() {}, removeEventListener() {} };
  global.fetch = (url, options) => new Promise(resolve => calls.push({ url, options, resolve }));
  const { sessionCredential, isSessionCredential, authHeaders } = load('apiClient');
  const runner = hookRunner();
  try {
    const session = sessionCredential();
    assert.ok(isSessionCredential(session));
    assert.deepEqual(authHeaders(session, true), { 'Content-Type': 'application/json' });
    assert.deepEqual(authHeaders('luma_token'), { Authorization: 'Bearer luma_token' });
    const view = runner.render('fleet', undefined, session, () => { signedOut += 1; });
    const request = view.loadDashboard();
    assert.equal(calls.length, 1);
    assert.equal(calls[0].options.headers.Authorization, undefined);
    calls[0].resolve({ ok: false, status: 401, text: async () => JSON.stringify({ error: 'unauthorized' }) });
    await request;
    assert.equal(signedOut, 1);
  } finally { runner.close(); Object.assign(global, previous); }
});
