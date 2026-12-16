import assert from 'node:assert/strict';
import test from 'node:test';
import {
  LEGACY_OWNER_PRINCIPAL,
  assignableRoles,
  canAccessApp,
  formatAppScopes,
  hasAnyPermission,
  hasPermission,
  matchAppScope,
  parseAppScopes,
  principalLabel,
  resolvePrincipal,
  roleBadgeVariant,
  roleLabel,
} from '../../dashboard-src/src/lib/rbac.ts';
import { buildNavGroups } from '../../dashboard-src/src/navItems.ts';
import { ApiError } from '../../dashboard-src/src/apiClient.ts';
import {
  createRbacToken,
  createRbacUser,
  disableRbacUser,
  enableRbacUser,
  fetchCurrentPrincipal,
  inviteRbacUser,
  listRbacTokens,
  listRbacUsers,
  revokeRbacToken,
  updateRbacUser,
} from '../../dashboard-src/src/rbacApi.ts';
import { exchangeToken, fetchCurrentSession } from '../../dashboard-src/src/authApi.ts';

const OWNER = {
  id: 'usr_owner',
  username: 'owner',
  displayName: 'Owner',
  role: 'owner',
  appScopes: ['*'],
  permissions: ['*'],
};

const ADMIN = {
  id: 'usr_admin',
  username: 'alice',
  displayName: 'Alice',
  role: 'admin',
  appScopes: ['*'],
  permissions: [
    'cluster:read', 'cluster:nodes:write', 'cluster:settings:write', 'cluster:maintenance:write', 'cluster:addons:write',
    'app:read', 'app:deploy', 'app:operate', 'app:secrets:read', 'app:secrets:write', 'app:logs:read', 'app:shell',
    'node:shell', 'observe:read', 'observe:write', 'rbac:read', 'tokens:self',
  ],
};

const DEPLOYER = {
  id: 'usr_dep',
  username: 'bob',
  displayName: 'Bob',
  role: 'deployer',
  appScopes: ['bidai-*', 'demo-app'],
  permissions: [
    'cluster:read', 'app:read', 'app:deploy', 'app:operate',
    'app:secrets:read', 'app:secrets:write', 'app:logs:read', 'app:shell',
    'observe:read', 'tokens:self',
  ],
};

const VIEWER = {
  id: 'usr_view',
  username: 'carol',
  displayName: 'Carol',
  role: 'viewer',
  appScopes: ['bidai-*'],
  permissions: ['cluster:read', 'app:read', 'app:logs:read', 'observe:read', 'tokens:self'],
};

test('resolvePrincipal preserves backward compatibility when principal is absent', () => {
  for (const missing of [undefined, null]) {
    const resolved = resolvePrincipal(missing);
    assert.equal(resolved.role, 'owner');
    assert.deepEqual(resolved.permissions, ['*']);
    assert.deepEqual(resolved.appScopes, ['*']);
    assert.equal(hasPermission(missing, 'rbac:write'), true);
    assert.equal(canAccessApp(missing, 'anything'), true);
  }
  assert.equal(LEGACY_OWNER_PRINCIPAL.id, 'usr_owner');

  // An explicit principal with empty permissions/scopes fails closed.
  const empty = { id: 'usr_none', username: 'none', displayName: 'None', role: 'viewer', appScopes: [], permissions: [] };
  assert.equal(hasPermission(empty, 'app:read'), false);
  assert.equal(canAccessApp(empty, 'bidai-api'), false);
});

test('hasPermission and hasAnyPermission respect wildcard owner and atomic permissions', () => {
  assert.equal(hasPermission(OWNER, 'rbac:write'), true);
  assert.equal(hasPermission(OWNER, 'cluster:security:write'), true);
  assert.equal(hasPermission(OWNER, ''), false);

  assert.equal(hasPermission(ADMIN, 'cluster:addons:write'), true);
  assert.equal(hasPermission(ADMIN, 'rbac:read'), true);
  assert.equal(hasPermission(ADMIN, 'rbac:write'), false);
  assert.equal(hasPermission(ADMIN, 'cluster:security:write'), false);

  assert.equal(hasPermission(DEPLOYER, 'app:deploy'), true);
  assert.equal(hasPermission(DEPLOYER, 'app:shell'), true);
  assert.equal(hasPermission(DEPLOYER, 'node:shell'), false);
  assert.equal(hasPermission(DEPLOYER, 'cluster:nodes:write'), false);

  assert.equal(hasPermission(VIEWER, 'app:read'), true);
  assert.equal(hasPermission(VIEWER, 'app:deploy'), false);
  assert.equal(hasPermission(VIEWER, 'app:secrets:read'), false);
  assert.equal(hasPermission(VIEWER, 'tokens:self'), true);
  assert.equal(hasAnyPermission(VIEWER, ['rbac:read', 'tokens:self']), true);
  assert.equal(hasAnyPermission(VIEWER, ['rbac:read', 'rbac:write']), false);
});

test('matchAppScope and canAccessApp support wildcard, exact match, globs, and regex escaping', () => {
  assert.equal(matchAppScope('*', 'bidai-api'), true);
  assert.equal(matchAppScope('bidai-*', 'bidai-api'), true);
  assert.equal(matchAppScope('bidai-*', 'bidai-'), true);
  assert.equal(matchAppScope('bidai-*', 'tifenxia-api'), false);
  assert.equal(matchAppScope('*-staging', 'web-staging'), true);
  assert.equal(matchAppScope('*-staging', 'web-prod'), false);
  assert.equal(matchAppScope('app-?', 'app-1'), true);
  assert.equal(matchAppScope('app-?', 'app-12'), false);
  assert.equal(matchAppScope('my.app+1', 'my.app+1'), true);
  assert.equal(matchAppScope('my.app+1', 'myXapp1'), false);
  assert.equal(matchAppScope('', 'bidai-api'), false);
  assert.equal(matchAppScope('bidai-*', ''), false);

  assert.equal(canAccessApp(DEPLOYER, 'bidai-worker'), true);
  assert.equal(canAccessApp(DEPLOYER, 'demo-app'), true);
  assert.equal(canAccessApp(DEPLOYER, 'tifenxia-api'), false);
  assert.equal(canAccessApp(VIEWER, 'bidai-web'), true);
  assert.equal(canAccessApp(VIEWER, 'demo-app'), false);
});

test('role and scope formatting helpers cover zh/en and role bounds', () => {
  assert.deepEqual(assignableRoles(OWNER), ['owner', 'admin', 'deployer', 'viewer']);
  assert.deepEqual(assignableRoles(ADMIN), ['admin', 'deployer', 'viewer']);
  assert.deepEqual(assignableRoles(DEPLOYER), ['deployer', 'viewer']);
  assert.deepEqual(assignableRoles(VIEWER), ['viewer']);

  assert.deepEqual(parseAppScopes('bidai-*, demo-app, bidai-*'), ['bidai-*', 'demo-app']);
  assert.deepEqual(parseAppScopes('   '), ['*']);
  assert.equal(formatAppScopes(['*'], 'zh'), '全部应用 (*)');
  assert.equal(formatAppScopes(['*'], 'en'), 'All apps (*)');
  assert.equal(formatAppScopes(['bidai-*', 'demo'], 'en'), 'bidai-*, demo');
  assert.equal(formatAppScopes([], 'en'), 'No apps');

  assert.equal(roleLabel('owner', 'zh'), '所有者');
  assert.equal(roleLabel('viewer', 'en'), 'Viewer');
  assert.equal(roleBadgeVariant('owner'), 'default');
  assert.equal(roleBadgeVariant('admin'), 'info');
  assert.equal(roleBadgeVariant('deployer'), 'secondary');
  assert.equal(roleBadgeVariant('viewer'), 'outline');
  assert.equal(principalLabel(OWNER, 'zh'), '所有者');
  assert.equal(principalLabel(DEPLOYER, 'zh'), 'Bob');
});

test('buildNavGroups gates platform and settings entries per role while preserving legacy fallback', () => {
  const vm = {
    issueCounts: { critical: 0, warning: 0, info: 0 },
    addons: {
      known: true,
      active: ['observe'],
      capabilities: ['observe.status', 'observe.apps', 'observe.settings'],
      urls: {},
    },
  };
  const hrefsFor = (principal) => {
    const items = buildNavGroups('en', vm, principal).flatMap((g) => g.items);
    return {
      ids: items.map((i) => i.id),
      settings: (items.find((i) => i.id === 'credentials')?.children || []).map((c) => c.href),
      observe: (items.find((i) => i.id === 'observability')?.children || []).map((c) => c.href),
    };
  };

  const ownerNav = hrefsFor(OWNER);
  assert.deepEqual(hrefsFor(undefined), ownerNav);
  assert.ok(ownerNav.ids.includes('setup'));
  assert.ok(ownerNav.observe.includes('/observe/settings'));
  assert.deepEqual(ownerNav.settings, [
    '/settings/secrets',
    '/settings/registries',
    '/settings/git',
    '/settings/security',
    '/settings/maintenance',
  ]);

  const deployerNav = hrefsFor(DEPLOYER);
  assert.ok(!deployerNav.ids.includes('setup'));
  assert.ok(!deployerNav.observe.includes('/observe/settings'));
  assert.deepEqual(deployerNav.settings, ['/settings/secrets', '/settings/security']);

  const viewerNav = hrefsFor(VIEWER);
  assert.ok(!viewerNav.ids.includes('setup'));
  assert.ok(!viewerNav.observe.includes('/observe/settings'));
  assert.deepEqual(viewerNav.settings, ['/settings/security']);
});

test('rbacApi calls exact shared contract endpoints and parses 403 forbidden error codes', async () => {
  const prevFetch = global.fetch;
  const calls = [];
  global.fetch = async (url, options = {}) => {
    calls.push({ url, method: options.method || 'GET', body: options.body ? JSON.parse(options.body) : undefined });
    if (url === '/v1/rbac/forbidden-check') {
      return {
        ok: false,
        status: 403,
        text: async () => JSON.stringify({ error: 'forbidden', errorInfo: { code: 'forbidden' } }),
      };
    }
    return {
      ok: true,
      status: 200,
      text: async () => JSON.stringify({
        principal: OWNER,
        users: [],
        user: { id: 'usr_1', username: 'alice' },
        enrollment: { url: 'https://luma.example.com/dashboard/enroll#code=abc', token: 'abc', expiresAt: 1700000900, userId: 'usr_1', username: 'alice' },
        tokens: [],
        token: 'ltk_t1_secret',
        record: { id: 't1', name: 'ci', tokenPrefix: 'ltk_t1' },
        revoked: true,
        id: 't1',
      }),
    };
  };
  try {
    await fetchCurrentPrincipal('tok');
    await listRbacUsers('tok');
    await createRbacUser('tok', { username: 'alice', displayName: 'Alice', role: 'deployer', appScopes: ['bidai-*'] });
    await updateRbacUser('tok', 'usr_1', { role: 'admin', appScopes: ['*'] });
    await inviteRbacUser('tok', 'usr_1', { name: 'MacBook' });
    await disableRbacUser('tok', 'usr_1');
    await enableRbacUser('tok', 'usr_1');
    await listRbacTokens('tok');
    await createRbacToken('tok', { name: 'ci-deploy', kind: 'service', role: 'deployer', appScopes: ['bidai-*'], expiresInDays: 30 });
    await revokeRbacToken('tok', 't1');

    assert.deepEqual(
      calls.map((c) => `${c.method} ${c.url}`),
      [
        'GET /v1/rbac/me',
        'GET /v1/rbac/users',
        'POST /v1/rbac/users',
        'POST /v1/rbac/users/usr_1',
        'POST /v1/rbac/users/usr_1/invite',
        'POST /v1/rbac/users/usr_1/disable',
        'POST /v1/rbac/users/usr_1/enable',
        'GET /v1/rbac/tokens',
        'POST /v1/rbac/tokens',
        'POST /v1/rbac/tokens/t1/revoke',
      ],
    );
    assert.deepEqual(calls[2].body, { username: 'alice', displayName: 'Alice', role: 'deployer', appScopes: ['bidai-*'] });
    assert.deepEqual(calls[8].body, { name: 'ci-deploy', kind: 'service', role: 'deployer', appScopes: ['bidai-*'], expiresInDays: 30 });

    // Confirm 403 ApiError captures errorInfo.code = "forbidden"
    global.fetch = async () => ({
      ok: false,
      status: 403,
      text: async () => JSON.stringify({ error: 'permission denied', errorInfo: { code: 'forbidden' } }),
    });
    await assert.rejects(
      listRbacUsers('tok'),
      (err) => err instanceof ApiError && err.status === 403 && err.code === 'forbidden',
    );
  } finally {
    global.fetch = prevFetch;
  }
});

test('authApi attaches principal when present and omits it cleanly on legacy Control responses', async () => {
  const prevFetch = global.fetch;
  try {
    global.fetch = async () => ({
      ok: true,
      status: 200,
      text: async () => JSON.stringify({ authenticated: true, session: { id: 's1', method: 'passkey' }, principal: DEPLOYER }),
    });
    const session = await fetchCurrentSession();
    assert.equal(session?.principal?.role, 'deployer');
    assert.deepEqual(session?.principal?.appScopes, ['bidai-*', 'demo-app']);

    global.fetch = async () => ({
      ok: true,
      status: 200,
      text: async () => JSON.stringify({ session: { id: 's2', method: 'token' } }),
    });
    const legacy = await exchangeToken('root_tok');
    assert.equal(legacy.id, 's2');
    assert.equal(legacy.principal, undefined);
    assert.equal(resolvePrincipal(legacy.principal).role, 'owner');
  } finally {
    global.fetch = prevFetch;
  }
});
