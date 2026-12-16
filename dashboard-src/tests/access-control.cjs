const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const Module = require("node:module");
const test = require("node:test");
const ts = require("typescript");

const projectRequire = Module.createRequire(path.resolve(__dirname, "../../package.json"));
const React = projectRequire("react");
const { renderToStaticMarkup } = projectRequire("react-dom/server");

let route = "/settings/security";
let accessStateOverride = null;
let securityStateOverride = null;
let credentialsStateOverride = null;

const cache = new Map();
function load(filename) {
  filename = path.resolve(__dirname, "../src", filename);
  if (cache.has(filename)) return cache.get(filename);
  const mod = new Module(filename, module);
  mod.filename = filename;
  mod.paths = module.paths;
  mod.require = (name) => {
    if (name === "react") {
      return {
        ...React,
        useState(initial) {
          if (accessStateOverride && initial && typeof initial === "object" && "users" in initial && "tokens" in initial) {
            return [accessStateOverride, () => {}];
          }
          if (securityStateOverride && initial && typeof initial === "object" && "passkeys" in initial && "sessions" in initial) {
            return [securityStateOverride, () => {}];
          }
          if (credentialsStateOverride && initial && typeof initial === "object" && "secrets" in initial && "registries" in initial) {
            return [credentialsStateOverride, () => {}];
          }
          if (initial instanceof Set) return [new Set(["global:other"]), () => {}];
          return [typeof initial === "function" ? initial() : initial, () => {}];
        },
      };
    }
    if (name.endsWith("/router") || name === "../router" || name === "./router") {
      return {
        useRouter: () => ({ path: route, search: "", navigate() {} }),
        useSearchParams: () => new URLSearchParams(""),
        toHref: (value) => `/dashboard${value}`,
        isPlainLeftClick: () => true,
        spaLink: (to) => ({ href: `/dashboard${to}`, onClick() {} }),
      };
    }
    if (name.endsWith("/ConfirmDialog") || name === "./ConfirmDialog") {
      return { useConfirm: () => ({ confirm: async () => true, element: null }) };
    }
    if (name.endsWith(".css") || name.endsWith(".png")) return {};
    if (name.startsWith("@/")) {
      const base = path.resolve(__dirname, "../src", name.slice(2));
      const resolved = [base, `${base}.ts`, `${base}.tsx`].find((file) => fs.existsSync(file) && fs.statSync(file).isFile());
      if (resolved) return load(resolved);
    }
    if (name.startsWith(".")) {
      const base = path.resolve(path.dirname(filename), name);
      const resolved = [base, `${base}.ts`, `${base}.tsx`].find((file) => fs.existsSync(file) && fs.statSync(file).isFile());
      if (resolved) return load(resolved);
    }
    return projectRequire(name);
  };
  mod._compile(
    ts.transpileModule(fs.readFileSync(filename, "utf8"), {
      compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX },
    }).outputText,
    filename,
  );
  cache.set(filename, mod.exports);
  return mod.exports;
}

const { PrincipalProvider } = load("lib/rbacContext.tsx");
const { AccessControlSection } = load("components/AccessControlSection.tsx");
const { SecurityPage } = load("pages/SecurityPage.tsx");
const { OverviewPage } = load("pages/OverviewPage.tsx");
const { ApplicationsPage } = load("pages/ApplicationsPage.tsx");
const { DeployPage } = load("pages/DeployPage.tsx");
const { CredentialsPage } = load("pages/CredentialsPage.tsx");
const { NodesPage } = load("pages/NodesPage.tsx");
const { ResourceDetailPage } = load("pages/ResourceDetailPage.tsx");
const { AppSidebar } = load("Sidebar.tsx");
const { SidebarProvider } = load("components/ui/sidebar.tsx");
const { TooltipProvider } = load("components/ui/tooltip.tsx");
const { buildPaletteEntries } = load("components/CommandPalette.tsx");
const { buildNavGroups } = load("navItems.ts");

const OWNER = {
  id: "usr_owner",
  username: "owner",
  displayName: "Owner",
  role: "owner",
  appScopes: ["*"],
  permissions: ["*"],
};

const DEPLOYER = {
  id: "usr_dep",
  username: "bob",
  displayName: "Bob Deployer",
  role: "deployer",
  appScopes: ["bidai-*"],
  permissions: [
    "cluster:read", "app:read", "app:deploy", "app:operate",
    "app:secrets:read", "app:secrets:write", "app:logs:read", "app:shell",
    "observe:read", "tokens:self",
  ],
};

const VIEWER = {
  id: "usr_view",
  username: "carol",
  displayName: "Carol Viewer",
  role: "viewer",
  appScopes: ["bidai-*"],
  permissions: ["cluster:read", "app:read", "app:logs:read", "observe:read", "tokens:self"],
};

const SAMPLE_USERS = [
  {
    id: "usr_owner",
    username: "owner",
    displayName: "Owner",
    email: "",
    role: "owner",
    appScopes: ["*"],
    status: "active",
    builtin: true,
    passkeyCount: 2,
    sessionCount: 1,
    tokenCount: 1,
    createdAt: 1700000000,
    updatedAt: 1700000000,
  },
  {
    id: "usr_dep",
    username: "bob",
    displayName: "Bob Deployer",
    email: "bob@example.com",
    role: "deployer",
    appScopes: ["bidai-*"],
    status: "active",
    builtin: false,
    passkeyCount: 1,
    sessionCount: 2,
    tokenCount: 1,
    createdAt: 1700000100,
    updatedAt: 1700000100,
  },
  {
    id: "usr_old",
    username: "dave",
    displayName: "Dave",
    email: "",
    role: "viewer",
    appScopes: ["demo-*"],
    status: "disabled",
    builtin: false,
    passkeyCount: 0,
    sessionCount: 0,
    tokenCount: 0,
    createdAt: 1700000200,
    updatedAt: 1700000200,
  },
];

const SAMPLE_TOKENS = [
  {
    id: "tok_ci",
    name: "ci-bidai-deploy",
    tokenPrefix: "ltk_tok_ci",
    userId: "usr_dep",
    username: "bob",
    kind: "service",
    role: "deployer",
    appScopes: ["bidai-*"],
    permissions: ["app:deploy"],
    status: "active",
    expiresAt: 1800000000,
    lastUsedAt: 1750000000,
    revokedAt: null,
    createdBy: "usr_owner",
    createdAt: 1700000000,
  },
  {
    id: "tok_old",
    name: "retired-token",
    tokenPrefix: "ltk_tok_old",
    userId: "usr_owner",
    username: "owner",
    kind: "user",
    role: "owner",
    appScopes: ["*"],
    permissions: ["*"],
    status: "revoked",
    expiresAt: null,
    lastUsedAt: null,
    revokedAt: 1710000000,
    createdBy: "usr_owner",
    createdAt: 1700000000,
  },
];

function renderAs(principal, element) {
  return renderToStaticMarkup(React.createElement(PrincipalProvider, { principal }, element));
}

test("AccessControlSection renders Members & Roles and Scoped API Tokens for owner", () => {
  accessStateOverride = { users: SAMPLE_USERS, tokens: SAMPLE_TOKENS, loading: false, unsupported: false, error: "" };
  try {
    const html = renderAs(OWNER, React.createElement(AccessControlSection, { lang: "en", token: "test", view: "all" }));
    assert.match(html, /Members &amp; roles/);
    assert.match(html, /Add member/);
    assert.match(html, /Bob Deployer/);
    assert.match(html, /@bob/);
    assert.match(html, /bidai-\*/);
    assert.match(html, /1 passkey · 2 sess · 1 token/);
    assert.match(html, /Passkey invite/);
    // Builtin owner cannot be disabled; non-builtin active user can be disabled; disabled user shows Enable.
    assert.ok(!html.includes('aria-label="Disable owner"'));
    assert.ok(html.includes('aria-label="Disable bob"'));
    assert.ok(html.includes('aria-label="Enable dave"'));

    // Scoped API Tokens section
    assert.match(html, /Scoped API tokens/);
    assert.match(html, /Create token/);
    assert.match(html, /ci-bidai-deploy/);
    assert.match(html, /ltk_tok_ci/);
    assert.match(html, /Service/);
    assert.match(html, /Never/);
    assert.ok(html.includes('aria-label="Revoke ci-bidai-deploy"'));
    assert.ok(!html.includes('aria-label="Revoke retired-token"'));
  } finally {
    accessStateOverride = null;
  }
});

test("AccessControlSection restricts non-owner with tokens:self to personal tokens only", () => {
  accessStateOverride = { users: [], tokens: [SAMPLE_TOKENS[0]], loading: false, unsupported: false, error: "" };
  try {
    const html = renderAs(DEPLOYER, React.createElement(AccessControlSection, { lang: "en", token: "test", view: "all" }));
    assert.ok(!html.includes("Members &amp; roles"));
    assert.match(html, /My API tokens/);
    assert.match(html, /Create token/);
    assert.match(html, /ci-bidai-deploy/);
    assert.ok(html.includes('aria-label="Revoke ci-bidai-deploy"'));
  } finally {
    accessStateOverride = null;
  }
});

test("AccessControlSection shows graceful upgrade notice when older Control lacks /v1/rbac", () => {
  accessStateOverride = { users: [], tokens: [], loading: false, unsupported: true, error: "" };
  try {
    const html = renderAs(OWNER, React.createElement(AccessControlSection, { lang: "zh", token: "test", view: "all" }));
    assert.match(html, /访问控制（RBAC）尚未启用/);
    assert.match(html, /\/v1\/rbac/);
  } finally {
    accessStateOverride = null;
  }
});

test("SecurityPage adapts tabs, identity badge, and policy controls by role", () => {
  securityStateOverride = {
    passkeys: [],
    sessions: [],
    settings: { requirePasskey: false, passkeyCount: 1, sessionAbsoluteSeconds: 86400, sessionIdleSeconds: 3600 },
    loading: false,
    error: "",
  };
  route = "/settings/security";
  try {
    const ownerHtml = renderAs(OWNER, React.createElement(SecurityPage, { lang: "en", token: "session:1", onUnauthorized() {} }));
    assert.match(ownerHtml, /Members &amp; roles/);
    assert.match(ownerHtml, /API tokens/);
    assert.match(ownerHtml, /@owner/);
    assert.match(ownerHtml, /All apps \(\*\)/);

    const viewerHtml = renderAs(VIEWER, React.createElement(SecurityPage, { lang: "en", token: "session:2", onUnauthorized() {} }));
    assert.ok(!viewerHtml.includes("Members &amp; roles"));
    assert.match(viewerHtml, /API tokens/);
    assert.match(viewerHtml, /Carol Viewer/);
    assert.match(viewerHtml, /@carol/);
    assert.match(viewerHtml, /Viewer/);
    assert.match(viewerHtml, /bidai-\*/);
    assert.match(viewerHtml, /Only cluster owners can modify the cluster-wide sign-in policy/);
  } finally {
    securityStateOverride = null;
  }
});

test("permission-gated pages hide mutations for viewer and enforce app scopes for deployer", () => {
  const prevWindow = global.window;
  const prevStorage = global.localStorage;
  const storageStub = { getItem: () => null, setItem() {}, removeItem() {} };
  global.window = { location: { hostname: "control.example.com" }, localStorage: storageStub };
  global.localStorage = storageStub;
  try {
  const services = [
    { name: "bidai-api", fullName: "bidai-api", stack: "bidai-api", status: "running", running: 1, desired: 1, region: "cn", node: "n1" },
    { name: "other-app", fullName: "other-app", stack: "other-app", status: "running", running: 1, desired: 1, region: "cn", node: "n1" },
  ];
  const vm = {
    clusterId: "cluster-1",
    nodes: [{ name: "n1", region: "cn", state: "ready", agentStatus: "ready", terminalConnected: true }],
    regions: [{ name: "cn", builtin: true, egress: "proxy" }],
    services,
    applications: [
      { stack: "bidai-api", status: "healthy", services: [services[0]], running: 1, desired: 1, regions: ["cn"], nodes: ["n1"], domains: [], exposure: "cn-edge" },
      { stack: "other-app", status: "healthy", services: [services[1]], running: 1, desired: 1, regions: ["cn"], nodes: ["n1"], domains: [], exposure: "cn-edge" },
    ],
    trafficPaths: [],
    issues: [],
    storageVolumes: [],
    storageWarnings: [],
    activeNodes: 1,
    healthyServices: 2,
    issueCounts: { critical: 0, warning: 0, info: 0 },
    metricNodes: 1,
    builderNodes: 0,
    templateCount: 2,
    deployServiceTemplates: 1,
    deployComposeTemplates: 1,
    healthScore: 100,
  };

  // OverviewPage: viewer sees no Create App CTA; owner sees Create App CTA.
  route = "/";
  const viewerOverview = renderAs(VIEWER, React.createElement(OverviewPage, { lang: "en", payload: { services }, vm, onNavigate() {}, onSelectNode() {} }));
  const ownerOverview = renderAs(OWNER, React.createElement(OverviewPage, { lang: "en", payload: { services }, vm, onNavigate() {}, onSelectNode() {} }));
  assert.ok(!viewerOverview.includes("Create App"));
  assert.ok(ownerOverview.includes("Create App"));

  // ApplicationsPage: deployer scoped to bidai-* sees bidai-api and NOT other-app; viewer cannot Create App or Update.
  route = "/apps";
  const deployerApps = renderAs(DEPLOYER, React.createElement(ApplicationsPage, {
    lang: "en", token: "test", payload: { services }, onRefresh() {}, onCreateApplication() {}, onUpdateApplication() {},
  }));
  assert.ok(deployerApps.includes("bidai-api"));
  assert.ok(!deployerApps.includes("other-app"));
  assert.ok(deployerApps.includes("Create App"));
  assert.ok(deployerApps.includes("Update"));

  const viewerApps = renderAs(VIEWER, React.createElement(ApplicationsPage, {
    lang: "en", token: "test", payload: { services }, onRefresh() {}, onCreateApplication() {}, onUpdateApplication() {},
  }));
  assert.ok(viewerApps.includes("bidai-api"));
  assert.ok(!viewerApps.includes("other-app"));
  assert.ok(!viewerApps.includes("Create App"));

  // DeployPage: viewer gets PermissionNotice instead of deploy workspace.
  route = "/create";
  const viewerDeploy = renderAs(VIEWER, React.createElement(DeployPage, {
    lang: "en", token: "test", payload: {}, vm, updateContext: null, deployTemplateLanding: true, onRefresh() {}, onTemplateLandingChange() {},
  }));
  assert.match(viewerDeploy, /Permission required/);
  assert.match(viewerDeploy, /app:deploy/);

  // CredentialsPage: viewer cannot see Add/Rotate/Remove buttons on secrets or access /new form.
  credentialsStateOverride = { secrets: ["DATABASE_URL"], registries: [], gitProviders: [], loading: false, error: "" };
  try {
    route = "/settings/secrets";
    const viewerCreds = renderAs(VIEWER, React.createElement(CredentialsPage, { lang: "en", token: "test" }));
    assert.ok(viewerCreds.includes("DATABASE_URL"));
    assert.ok(!viewerCreds.includes("Add / rotate credential"));
    assert.ok(!viewerCreds.includes("Rotate"));

    route = "/settings/secrets/new";
    const viewerCredsNew = renderAs(VIEWER, React.createElement(CredentialsPage, { lang: "en", token: "test" }));
    assert.match(viewerCredsNew, /Permission required/);
  } finally {
    credentialsStateOverride = null;
  }

  // NodesPage: viewer cannot see Join node button and /fleet/join renders PermissionNotice.
  route = "/fleet";
  const viewerFleet = renderAs(VIEWER, React.createElement(NodesPage, {
    lang: "en", vm, theme: "light", token: "test", onSelectNode() {}, onTerminal() {}, onRefresh() {},
  }));
  assert.ok(!viewerFleet.includes("Join node"));

  route = "/fleet/join";
  const viewerJoin = renderAs(VIEWER, React.createElement(NodesPage, {
    lang: "en", vm, theme: "light", token: "test", onSelectNode() {}, onTerminal() {}, onRefresh() {},
  }));
  assert.match(viewerJoin, /cluster:nodes:write/);

  // ResourceDetailPage: viewer has no Open shell button on node; owner does.
  route = "/fleet/nodes/n1";
  const viewerNode = renderAs(VIEWER, React.createElement(ResourceDetailPage, {
    lang: "en", token: "test", node: vm.nodes[0], services, applicationNames: ["bidai-api"], onTerminal() {},
  }));
  const ownerNode = renderAs(OWNER, React.createElement(ResourceDetailPage, {
    lang: "en", token: "test", node: vm.nodes[0], services, applicationNames: ["bidai-api"], onTerminal() {},
  }));
  assert.ok(!viewerNode.includes("Open shell"));
  assert.ok(ownerNode.includes("Open shell"));
  } finally {
    global.window = prevWindow;
    global.localStorage = prevStorage;
  }
});

test("AppSidebar displays current user identity and role badge, and CommandPalette filters by permission & app scopes", () => {
  route = "/apps";
  const vm = {
    clusterId: "prod-1",
    nodes: [{ name: "n1", region: "cn", state: "ready", agentStatus: "ready" }],
    regions: [],
    services: [],
    applications: [],
    trafficPaths: [],
    issues: [],
    storageVolumes: [],
    storageWarnings: [],
    activeNodes: 1,
    healthyServices: 0,
    issueCounts: { critical: 0, warning: 0, info: 0 },
    metricNodes: 0,
    builderNodes: 0,
    templateCount: 0,
    deployServiceTemplates: 0,
    deployComposeTemplates: 0,
    healthScore: 100,
  };
  const sidebarHtml = renderToStaticMarkup(
    React.createElement(
      TooltipProvider,
      null,
      React.createElement(
        SidebarProvider,
        { open: true },
        React.createElement(AppSidebar, {
          lang: "en",
          clusterId: "prod-1",
          vm,
          principal: VIEWER,
          activeNavPage: "applications",
          onNavigate() {},
          onOpenPalette() {},
        }),
      ),
    ),
  );
  assert.match(sidebarHtml, /Carol Viewer/);
  assert.match(sidebarHtml, /Viewer/);
  assert.ok(!sidebarHtml.includes("First install"));

  const deployerEntries = buildPaletteEntries(
    "en",
    buildNavGroups("en", vm, DEPLOYER),
    ["bidai-api", "other-app"],
    ["n1"],
    undefined,
    DEPLOYER,
  );
  const deployerHrefs = deployerEntries.map((e) => e.href);
  assert.ok(deployerHrefs.includes("/create"));
  assert.ok(!deployerHrefs.includes("/fleet/join"));
  assert.ok(deployerHrefs.includes("/apps/bidai-api/overview"));
  assert.ok(!deployerHrefs.includes("/apps/other-app/overview"));

  const viewerEntries = buildPaletteEntries(
    "en",
    buildNavGroups("en", vm, VIEWER),
    ["bidai-api", "other-app"],
    ["n1"],
    undefined,
    VIEWER,
  );
  const viewerHrefs = viewerEntries.map((e) => e.href);
  assert.ok(!viewerHrefs.includes("/create"));
  assert.ok(!viewerHrefs.includes("/fleet/join"));
  assert.ok(viewerHrefs.includes("/apps/bidai-api/overview"));
  assert.ok(!viewerHrefs.includes("/apps/other-app/overview"));
});
