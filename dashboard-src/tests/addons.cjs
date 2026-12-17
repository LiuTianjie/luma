const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const Module = require("node:module");
const test = require("node:test");
const ts = require("typescript");

const projectRequire = Module.createRequire(path.resolve(__dirname, "../../package.json"));
const React = projectRequire("react");
const { renderToStaticMarkup } = projectRequire("react-dom/server");

let addonsState = {
  data: null,
  loading: false,
  error: "",
  notice: "",
  builderStatus: null,
  editing: null,
  preset: "",
  formConfig: {},
  bundleUpdates: {},
  placementNodeDetails: null,
  registerOpen: false,
};
let addonsStateSlot = 0;
let routerSearch = "";
let routerNavCalls = [];
let captureEffects = false;
let capturedEffects = [];
let setEditingCalls = [];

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
          const slot = addonsStateSlot++;
          if (slot === 0) return [addonsState.data, () => {}];
          if (slot === 1) return [addonsState.loading, () => {}];
          if (slot === 2) return [addonsState.error, () => {}];
          if (slot === 3) return [addonsState.notice, () => {}];
          if (slot === 4) return ["", () => {}];
          if (slot === 5) return [addonsState.builderStatus, () => {}];
          if (slot === 7 && addonsState.editing !== undefined) {
            return [addonsState.editing, (v) => setEditingCalls.push(v)];
          }
          if (slot === 8 && addonsState.preset !== undefined) return [addonsState.preset, () => {}];
          if (slot === 9 && addonsState.formConfig !== undefined) return [addonsState.formConfig, () => {}];
          if (slot === 23) return [addonsState.bundleUpdates, () => {}];
          if (slot === 25 && addonsState.placementNodeDetails !== undefined) {
            return [addonsState.placementNodeDetails, () => {}];
          }
          if (slot === 27 && addonsState.registerOpen !== undefined) return [addonsState.registerOpen, () => {}];
          return [typeof initial === "function" ? initial() : initial, () => {}];
        },
        useEffect(fn, deps) {
          if (captureEffects) capturedEffects.push({ fn, deps });
          return React.useEffect(fn, deps);
        },
      };
    }
    if (name.endsWith("/router") || name === "../router") {
      return {
        useRouter: () => ({
          path: "/addons",
          search: routerSearch,
          navigate(to, opts) {
            routerNavCalls.push({ to, opts });
          },
        }),
        useSearchParams: () => new URLSearchParams(routerSearch),
        toHref: (value) => `/dashboard${value}`,
        isPlainLeftClick: () => true,
        spaLink: (to) => ({ href: `/dashboard${to}`, onClick() {} }),
      };
    }
    if (name.endsWith(".css")) return {};
    if (name === "@/components/ui/dialog") {
      return {
        Dialog: ({ open, children }) => (open ? React.createElement("div", { "data-slot": "dialog-open" }, children) : null),
        DialogContent: ({ children, ...props }) => React.createElement("div", { "data-slot": "dialog-content", ...props }, children),
        DialogHeader: ({ children, ...props }) => React.createElement("div", { "data-slot": "dialog-header", ...props }, children),
        DialogFooter: ({ children, ...props }) => React.createElement("div", { "data-slot": "dialog-footer", ...props }, children),
        DialogTitle: ({ children, ...props }) => React.createElement("h2", { "data-slot": "dialog-title", ...props }, children),
        DialogDescription: ({ children, ...props }) => React.createElement("p", { "data-slot": "dialog-description", ...props }, children),
      };
    }
    if (name === "@/components/ui/alert-dialog") {
      return {
        AlertDialog: ({ open, children }) => (open ? React.createElement("div", { "data-slot": "alert-dialog-open" }, children) : null),
        AlertDialogContent: ({ children, ...props }) => React.createElement("div", { "data-slot": "alert-dialog-content", ...props }, children),
        AlertDialogHeader: ({ children, ...props }) => React.createElement("div", { "data-slot": "alert-dialog-header", ...props }, children),
        AlertDialogFooter: ({ children, ...props }) => React.createElement("div", { "data-slot": "alert-dialog-footer", ...props }, children),
        AlertDialogTitle: ({ children, ...props }) => React.createElement("h2", { "data-slot": "alert-dialog-title", ...props }, children),
        AlertDialogDescription: ({ children, ...props }) => React.createElement("p", { "data-slot": "alert-dialog-description", ...props }, children),
        AlertDialogAction: ({ children, ...props }) => React.createElement("button", { type: "button", ...props }, children),
        AlertDialogCancel: ({ children, ...props }) => React.createElement("button", { type: "button", ...props }, children),
      };
    }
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
const {
  AddonsPage,
  CUSTOM_ADDON_YAML_TEMPLATE,
  addonSupportsCredentialReuse,
  fieldTier,
  fmtMemory,
  hasBuilderRunsCapability,
  loc,
  pickBestNode,
  resolveAutoInstallAddon,
  resolveCapabilityLabel,
  resolveEffectiveRequirements,
  resolveNodeStrategy,
  resolveOrderedRegionNodes,
  resolveRegionStrategy,
  sortNodesForAddon,
} = load("pages/AddonsPage.tsx");

const OWNER = {
  id: "usr_owner",
  username: "owner",
  displayName: "Owner",
  role: "owner",
  appScopes: ["*"],
  permissions: ["*"],
};

const ADMIN = {
  id: "usr_admin",
  username: "alice",
  displayName: "Alice",
  role: "admin",
  appScopes: ["*"],
  permissions: [
    "cluster:read",
    "cluster:nodes:write",
    "cluster:settings:write",
    "cluster:maintenance:write",
    "cluster:addons:write",
    "app:read",
    "app:deploy",
    "app:operate",
    "observe:read",
    "observe:write",
    "rbac:read",
    "tokens:self",
  ],
};

const DEPLOYER = {
  id: "usr_dep",
  username: "bob",
  displayName: "Bob",
  role: "deployer",
  appScopes: ["*"],
  permissions: ["cluster:read", "app:read", "app:deploy", "app:operate", "observe:read", "tokens:self"],
};

const VIEWER = {
  id: "usr_view",
  username: "carol",
  displayName: "Carol",
  role: "viewer",
  appScopes: ["*"],
  permissions: ["cluster:read", "app:read", "observe:read", "tokens:self"],
};

const SAMPLE_ADDONS_PAYLOAD = {
  controlUrl: "https://luma.example.com",
  managerNode: "mgr-1",
  availableRegions: ["cn", "global"],
  availableNodes: ["mgr-1", "worker-1"],
  addons: [
    {
      id: "dashboard",
      name: "Luma Dashboard",
      kind: "static-bundle",
      required: true,
      category: "core",
      description: { zh: "Web 控制台静态热更新包。", en: "Web console static hot-swap bundle." },
      stack: "luma-dashboard",
      sourceDir: "dashboard-src",
      installed: true,
      configured: true,
      autoDiscovered: false,
      status: "running",
      preset: "default",
      url: "https://luma.example.com/dashboard/",
      consoleUrl: "https://luma.example.com/dashboard/",
      auth: { mode: "builtin" },
      ssoReady: true,
      ui: { icon: "dashboard", openMode: "internal" },
      uiCapabilities: [],
      bundleStatus: {
        mode: "bundle",
        activeRelease: {
          id: "rel-2",
          version: "v0.3.0",
          sha256: "abcdef1234567890",
          source: "github-release",
          installedAt: 1700000000,
          fileCount: 24,
          totalBytes: 2048000,
          active: true,
        },
        embeddedAvailable: true,
        storeDir: "/opt/luma/dashboard",
        releases: [
          { id: "rel-2", version: "v0.3.0", sha256: "abcdef1234567890", source: "github-release", installedAt: 1700000000, fileCount: 24, totalBytes: 2048000, active: true },
          { id: "rel-1", version: "v0.2.9", sha256: "1234567890abcdef", source: "github-release", installedAt: 1699000000, fileCount: 24, totalBytes: 2000000, active: false },
        ],
      },
      presets: [{ id: "default" }],
      configSchema: [],
      autoSecrets: [],
      config: {},
      secretsStatus: {},
      canApplyInPlace: true,
    },
    {
      id: "builder",
      name: "Luma Build",
      kind: "compose",
      required: false,
      category: "delivery",
      description: { zh: "Git 仓库构建与多 Runner 队列。", en: "Git builds and multi-runner queue." },
      stack: "luma-build",
      sourceDir: "builder",
      installed: true,
      configured: true,
      autoDiscovered: false,
      status: "running",
      preset: "default",
      url: "https://build.example.com",
      consoleUrl: "https://build.example.com",
      auth: { mode: "control-sso" },
      ssoReady: true,
      ui: { icon: "builder", openMode: "external" },
      uiCapabilities: ["builder.git_import", "builder.runs"],
      requirements: { minMemoryMb: 512, recommendedMemoryMb: 1024, pinPolicy: "manager" },
      presets: [{ id: "default" }],
      configSchema: [],
      autoSecrets: [],
      config: { node: "mgr-1" },
      secretsStatus: {},
      canApplyInPlace: true,
    },
    {
      id: "observe",
      name: "Luma Observe",
      kind: "compose",
      required: false,
      category: "observability",
      description: { zh: "全栈指标、日志与链路追踪。", en: "Full-stack metrics, logs, and traces." },
      stack: "luma-observe",
      sourceDir: "observe",
      installed: false,
      configured: false,
      autoDiscovered: false,
      status: "not_installed",
      preset: "single-node",
      url: "",
      consoleUrl: "",
      auth: { mode: "forward-auth" },
      ssoReady: false,
      ui: { icon: "observe", openMode: "internal" },
      uiCapabilities: ["observe.apps", "observe.logs", "observe.traces"],
      requirements: { minMemoryMb: 2048, recommendedMemoryMb: 4096, stateful: true, pinPolicy: "required" },
      presets: [{ id: "single-node" }],
      configSchema: [],
      autoSecrets: [],
      config: {},
      secretsStatus: {},
      canApplyInPlace: true,
    },
  ],
};

test("AddonsPage pure helpers format memory, classify tiers, and resolve preset requirements", () => {
  assert.equal(fmtMemory(0), "0 GiB");
  assert.equal(fmtMemory(512), "512 MiB");
  assert.equal(fmtMemory(2048), "2 GiB");
  assert.equal(fmtMemory(1536), "1.5 GiB");

  assert.equal(loc({ zh: "中文", en: "English" }, "zh"), "中文");
  assert.equal(loc({ zh: "中文", en: "English" }, "en"), "English");
  assert.equal(loc({ en: "Only EN" }, "zh"), "Only EN");
  assert.equal(loc(undefined, "en", "fallback"), "fallback");

  assert.equal(fieldTier({ key: "a", type: "string", tier: "recommended" }), "recommended");
  assert.equal(fieldTier({ key: "b", type: "string", required: true }), "basic");
  assert.equal(fieldTier({ key: "c", type: "region", group: "placement" }), "basic");
  assert.equal(fieldTier({ key: "d", type: "string" }), "advanced");

  const addon = {
    requirements: {
      minMemoryMb: 1024,
      recommendedMemoryMb: 2048,
      minCpu: 1,
      stateful: true,
      pinPolicy: "required",
      byPreset: {
        ha: { minMemoryMb: 4096, recommendedMemoryMb: 8192, minCpu: 4 },
      },
    },
  };
  const baseReqs = resolveEffectiveRequirements(addon, "default");
  assert.equal(baseReqs.minMemoryMb, 1024);
  assert.equal(baseReqs.recommendedMemoryMb, 2048);
  assert.equal(baseReqs.stateful, true);
  assert.equal(baseReqs.pinPolicy, "required");

  const haReqs = resolveEffectiveRequirements(addon, "ha");
  assert.equal(haReqs.minMemoryMb, 4096);
  assert.equal(haReqs.recommendedMemoryMb, 8192);
  assert.equal(haReqs.minCpu, 4);

  // Declarative strategy helpers
  assert.equal(resolveNodeStrategy({ placement: { nodeStrategy: "manager" } }), "manager");
  assert.equal(
    resolveNodeStrategy({
      presetId: "edge",
      placement: { nodeStrategy: "max-memory", byPreset: { edge: { nodeStrategy: "public-ingress" } } },
    }),
    "public-ingress",
  );
  assert.equal(resolveNodeStrategy({ exposure: "node-edge" }), "public-ingress");
  assert.equal(resolveNodeStrategy({ pinPolicy: "manager" }), "manager");
  assert.equal(resolveNodeStrategy({}), "max-memory");

  assert.equal(
    resolveRegionStrategy({
      presetId: "edge",
      placement: { regionStrategy: "any", byPreset: { edge: { regionStrategy: "public-ingress" } } },
    }),
    "public-ingress",
  );
  assert.equal(resolveRegionStrategy({ exposure: "node-edge" }), "public-ingress");
  assert.equal(resolveRegionStrategy({ placement: { regionStrategy: "manager" } }), "manager");

  // Declarative capability labels (capabilityMeta first, CAPABILITY_LABELS fallback, raw id last)
  assert.equal(
    resolveCapabilityLabel({ capabilityMeta: { "acme.pipelines": { en: "Acme Pipelines", zh: "Acme 流水线" } } }, "acme.pipelines", "en"),
    "Acme Pipelines",
  );
  assert.equal(
    resolveCapabilityLabel({ capabilityMeta: { "acme.pipelines": { en: "Acme Pipelines", zh: "Acme 流水线" } } }, "acme.pipelines", "zh"),
    "Acme 流水线",
  );
  assert.equal(resolveCapabilityLabel({}, "builder.git_import", "en"), "Git import");
  assert.equal(resolveCapabilityLabel({}, "builder.git_import", "zh"), "从 Git 构建");
  assert.equal(resolveCapabilityLabel({}, "thirdparty.custom_cap", "en"), "thirdparty.custom_cap");

  // Declarative credential reuse & safe schema fallback for older Control
  assert.equal(addonSupportsCredentialReuse({ integrations: { credentialReuse: ["registry"] }, configSchema: [] }, "registry"), true);
  assert.equal(addonSupportsCredentialReuse({ integrations: { credentialReuse: ["registry"] }, configSchema: [] }, "git-provider"), false);
  assert.equal(addonSupportsCredentialReuse({ integrations: { credentialReuse: [] }, configSchema: [{ key: "registryHost", type: "string" }] }, "registry"), false);
  assert.equal(addonSupportsCredentialReuse({ configSchema: [{ key: "registryHost", type: "string" }] }, "registry"), true);
  assert.equal(addonSupportsCredentialReuse({ configSchema: [{ key: "githubToken", type: "secret", env: "GITHUB_TOKEN" }] }, "git-provider"), true);

  // Runner onboarding capability gate
  assert.equal(hasBuilderRunsCapability({ uiCapabilities: ["builder.runs"] }), true);
  assert.equal(hasBuilderRunsCapability({ uiCapabilities: ["acme.pipelines"] }), false);
});

test("sortNodesForAddon and pickBestNode use declarative placement.nodeStrategy and deprioritize disk pressure (>= 85%)", () => {
  const nodes = [
    { name: "offline-big", displayName: "offline-big", region: "cn", isManager: false, agentStatus: "offline", ready: false, memoryTotalMb: 32768, memoryAvailableMb: 30000, cpuCount: 8, publicIngressReady: true, diskUsedPercent: 20 },
    { name: "worker-small", displayName: "worker-small", region: "cn", isManager: false, agentStatus: "ready", ready: true, memoryTotalMb: 4096, memoryAvailableMb: 2048, cpuCount: 2, publicIngressReady: true, diskUsedPercent: 35 },
    { name: "mgr-1", displayName: "mgr-1", region: "cn", isManager: true, agentStatus: "ready", ready: true, memoryTotalMb: 8192, memoryAvailableMb: 4096, cpuCount: 4, publicIngressReady: false, diskUsedPercent: 45 },
    { name: "worker-big", displayName: "worker-big", region: "cn", isManager: false, agentStatus: "ready", ready: true, memoryTotalMb: 16384, memoryAvailableMb: 12000, cpuCount: 4, publicIngressReady: false, diskUsedPercent: 50 },
    { name: "global-only", displayName: "global-only", region: "global", isManager: false, agentStatus: "ready", ready: true, memoryTotalMb: 16384, memoryAvailableMb: 14000, cpuCount: 4, publicIngressReady: true, diskUsedPercent: 30 },
  ];

  // Declarative manager strategy prefers manager node over larger worker (independent of addonId)
  const forManager = sortNodesForAddon(nodes.filter((n) => n.region === "cn"), {
    addonId: "custom-control-helper",
    presetId: "default",
    exposure: "cn-edge",
    managerNode: "mgr-1",
    placement: { nodeStrategy: "manager" },
  });
  assert.equal(forManager[0].name, "mgr-1");
  assert.equal(forManager.at(-1).name, "offline-big");

  // Declarative byPreset public-ingress strategy prefers publicIngressReady node
  const forPresetIngress = sortNodesForAddon(nodes.filter((n) => n.region === "cn"), {
    addonId: "custom-edge-analytics",
    presetId: "edge-mode",
    exposure: "cn-edge",
    managerNode: "mgr-1",
    placement: {
      nodeStrategy: "max-memory",
      byPreset: { "edge-mode": { nodeStrategy: "public-ingress" } },
    },
  });
  assert.equal(forPresetIngress[0].name, "worker-small");

  // Older Control fallback: exposure === "node-edge" prefers publicIngressReady even without placement
  const forNodeEdgeFallback = sortNodesForAddon(nodes.filter((n) => n.region === "cn"), {
    addonId: "any-plugin",
    presetId: "default",
    exposure: "node-edge",
    managerNode: "mgr-1",
  });
  assert.equal(forNodeEdgeFallback[0].name, "worker-small");

  // Declarative max-memory picks highest free memory ready node in target region
  assert.equal(
    pickBestNode(nodes, { region: "cn", addonId: "custom-db", presetId: "single-node", exposure: "cn-edge", managerNode: "mgr-1", placement: { nodeStrategy: "max-memory" } }),
    "worker-big",
  );
  assert.equal(pickBestNode(nodes, { region: "global", addonId: "custom-db", presetId: "single-node", exposure: "external-edge", managerNode: "mgr-1" }), "global-only");
  assert.equal(pickBestNode(nodes, { region: "home", addonId: "custom-db", presetId: "single-node", exposure: "none", managerNode: "mgr-1" }), "");

  // Disk-pressure deprioritization (diskUsedPercent >= 85)
  const diskNodes = [
    { name: "full-disk-huge", displayName: "full-disk-huge", region: "cn", isManager: true, agentStatus: "ready", ready: true, memoryTotalMb: 32768, memoryAvailableMb: 28000, cpuCount: 8, publicIngressReady: true, diskUsedPercent: 85 },
    { name: "healthy-edge", displayName: "healthy-edge", region: "cn", isManager: false, agentStatus: "ready", ready: true, memoryTotalMb: 4096, memoryAvailableMb: 2048, cpuCount: 2, publicIngressReady: true, diskUsedPercent: 84.9 },
    { name: "healthy-worker", displayName: "healthy-worker", region: "cn", isManager: false, agentStatus: "ready", ready: true, memoryTotalMb: 8192, memoryAvailableMb: 6000, cpuCount: 4, publicIngressReady: false, diskUsedPercent: 40 },
    { name: "offline-clean", displayName: "offline-clean", region: "cn", isManager: false, agentStatus: "offline", ready: false, memoryTotalMb: 65536, memoryAvailableMb: 60000, cpuCount: 16, publicIngressReady: true, diskUsedPercent: 10 },
  ];
  // max-memory deprioritizes 85%+ disk node behind healthy nodes, while staying ahead of offline nodes
  const maxMemSorted = sortNodesForAddon(diskNodes, { placement: { nodeStrategy: "max-memory" } });
  assert.deepEqual(
    maxMemSorted.map((n) => n.name),
    ["healthy-worker", "healthy-edge", "full-disk-huge", "offline-clean"],
  );
  // public-ingress ranks disk_healthy ABOVE publicIngressReady (matching backend recommend_addon_placement)
  const pubSorted = sortNodesForAddon(diskNodes, { placement: { nodeStrategy: "public-ingress" } });
  assert.deepEqual(
    pubSorted.map((n) => n.name),
    ["healthy-edge", "healthy-worker", "full-disk-huge", "offline-clean"],
  );
  // manager strategy ranks disk_healthy ABOVE isManager (matching backend recommend_addon_placement)
  const mgrSorted = sortNodesForAddon(diskNodes, { managerNode: "full-disk-huge", placement: { nodeStrategy: "manager" } });
  assert.deepEqual(
    mgrSorted.map((n) => n.name),
    ["healthy-worker", "healthy-edge", "full-disk-huge", "offline-clean"],
  );
  // When both nodes are disk-pressured with equal memory, lower diskUsedPercent ranks higher
  const tiedDiskNodes = [
    { name: "disk-95", displayName: "disk-95", region: "cn", isManager: false, agentStatus: "ready", ready: true, memoryTotalMb: 8192, memoryAvailableMb: 4096, cpuCount: 4, publicIngressReady: false, diskUsedPercent: 95 },
    { name: "disk-86", displayName: "disk-86", region: "cn", isManager: false, agentStatus: "ready", ready: true, memoryTotalMb: 8192, memoryAvailableMb: 4096, cpuCount: 4, publicIngressReady: false, diskUsedPercent: 86 },
  ];
  assert.deepEqual(
    sortNodesForAddon(tiedDiskNodes, { placement: { nodeStrategy: "max-memory" } }).map((n) => n.name),
    ["disk-86", "disk-95"],
  );

  // resolveOrderedRegionNodes preserves authoritative server order from POST /recommend-placement without re-sorting
  const serverOrdered = [diskNodes[1], diskNodes[0], diskNodes[2]];
  const preserved = resolveOrderedRegionNodes(diskNodes, serverOrdered, {
    region: "cn",
    placement: { nodeStrategy: "max-memory" },
  });
  assert.deepEqual(
    preserved.map((n) => n.name),
    ["healthy-edge", "full-disk-huge", "healthy-worker", "offline-clean"],
  );
  // Falls back to aligned local sortNodesForAddon when server recommendation is absent or for another region
  const fallbackOrdered = resolveOrderedRegionNodes(diskNodes, null, {
    region: "cn",
    placement: { nodeStrategy: "public-ingress" },
  });
  assert.deepEqual(
    fallbackOrdered.map((n) => n.name),
    ["healthy-edge", "healthy-worker", "full-disk-huge", "offline-clean"],
  );
});

function renderAddons(principal, lang = "en") {
  addonsStateSlot = 0;
  return renderToStaticMarkup(
    React.createElement(PrincipalProvider, { principal }, React.createElement(AddonsPage, { lang, token: "test" })),
  );
}

test("AddonsPage renders loading skeletons, error banners, compose cards, and static-bundle controls", () => {
  // Loading state
  addonsState = { data: null, loading: true, error: "", notice: "", builderStatus: null, bundleUpdates: {} };
  const loadingHtml = renderAddons(OWNER);
  assert.match(loadingHtml, /data-slot="skeleton"/);

  // Loaded state with static-bundle, installed builder (0 online runners -> onboarding card), and uninstalled observe
  addonsState = {
    data: SAMPLE_ADDONS_PAYLOAD,
    loading: false,
    error: "temporary upstream warning",
    notice: "Addon updated",
    builderStatus: { runners: [] },
    bundleUpdates: { dashboard: { updateAvailable: true, latestVersion: "v0.3.1", latestSha: "deadbeef" } },
  };
  const ownerHtml = renderAddons(OWNER);

  assert.match(ownerHtml, /2 \/ 3/);
  assert.match(ownerHtml, /temporary upstream warning/);
  assert.match(ownerHtml, /Addon updated/);

  // Static-bundle card (dashboard)
  assert.match(ownerHtml, /Luma Dashboard/);
  assert.match(ownerHtml, /Core/);
  assert.match(ownerHtml, /Update available/);
  assert.match(ownerHtml, /v0\.3\.0 · abcdef12/);
  assert.match(ownerHtml, /2 release\(s\)/);
  assert.match(ownerHtml, /Hot-swap update/);
  assert.match(ownerHtml, /Upload bundle/);
  assert.match(ownerHtml, /Rollback/);
  assert.match(ownerHtml, /Source/);
  assert.ok(!ownerHtml.includes('aria-label="Uninstall Luma Dashboard"'));

  // Installed compose card (builder)
  assert.match(ownerHtml, /Luma Build/);
  assert.match(ownerHtml, /Git import/);
  assert.match(ownerHtml, /0 \(action needed\)/);
  assert.match(ownerHtml, /Open console/);
  assert.match(ownerHtml, /Configure/);
  assert.ok(ownerHtml.includes('aria-label="Uninstall Luma Build"'));

  // Uninstalled compose card (observe)
  assert.match(ownerHtml, /Luma Observe/);
  assert.match(ownerHtml, /luma addon install observe/);
  assert.match(ownerHtml, /&gt;= 4 GiB RAM · Pin required/);
  assert.match(ownerHtml, /Install/);
});

test("AddonsPage hides addon management mutations for roles without cluster:addons:write", () => {
  addonsState = {
    data: SAMPLE_ADDONS_PAYLOAD,
    loading: false,
    error: "",
    notice: "",
    builderStatus: { runners: [{ name: "r1", online: true, revoked: false }] },
    bundleUpdates: {},
  };
  const viewerHtml = renderAddons(VIEWER);

  // Viewer still sees addons inventory and Open console link for installed addons
  assert.match(viewerHtml, /Luma Dashboard/);
  assert.match(viewerHtml, /Luma Build/);
  assert.match(viewerHtml, /Luma Observe/);
  assert.match(viewerHtml, /Open console/);
  assert.match(viewerHtml, /1 online/);

  // Viewer cannot see install, configure, uninstall, hot-swap, upload, rollback, source, or CLI install snippet
  assert.ok(!viewerHtml.includes("Hot-swap update"));
  assert.ok(!viewerHtml.includes("Upload bundle"));
  assert.ok(!viewerHtml.includes(">Rollback<"));
  assert.ok(!viewerHtml.includes(">Source<"));
  assert.ok(!viewerHtml.includes(">Configure<"));
  assert.ok(!viewerHtml.includes(">Install<"));
  assert.ok(!viewerHtml.includes('aria-label="Uninstall Luma Build"'));
  assert.ok(!viewerHtml.includes("luma addon install observe"));
  // Read-only rollback cache info remains visible
  assert.match(viewerHtml, /Rollback cache/);
  assert.ok(!viewerHtml.includes("Register Plugin"));
});

test("AddonsPage renders custom third-party plugins, capabilityMeta, source badges, unregister action, and declarative integrations", () => {
  const customUninstalled = {
    id: "acme-ci",
    name: "Acme CI",
    kind: "compose",
    source: "custom",
    required: false,
    category: "delivery",
    description: { zh: "第三方自定义流水线插件。", en: "Third-party custom pipeline plugin." },
    stack: "acme-ci",
    sourceDir: "acme-ci",
    installed: false,
    configured: false,
    autoDiscovered: false,
    status: "not_installed",
    preset: "default",
    url: "",
    consoleUrl: "",
    auth: { mode: "control-sso" },
    ssoReady: false,
    ui: { icon: "package", openMode: "external" },
    uiCapabilities: ["acme.pipelines"],
    capabilityMeta: {
      "acme.pipelines": { en: "Acme Pipelines", zh: "Acme 流水线" },
    },
    placement: { nodeStrategy: "max-memory" },
    integrations: { credentialReuse: ["registry", "git-provider"] },
    requirements: { minMemoryMb: 512, recommendedMemoryMb: 1024, pinPolicy: "recommended" },
    presets: [{ id: "default" }],
    configSchema: [
      { key: "domain", type: "domain", group: "placement", tier: "basic", required: true },
      { key: "registryHost", type: "string", group: "integrations", tier: "recommended" },
    ],
    autoSecrets: [],
    config: {},
    secretsStatus: {},
    canApplyInPlace: true,
  };
  const localPlugin = {
    ...customUninstalled,
    id: "local-dev-tool",
    name: "Local Dev Tool",
    source: "local",
    stack: "local-dev-tool",
    uiCapabilities: [],
    capabilityMeta: {},
    integrations: { credentialReuse: [] },
  };
  const customInstalledRunner = {
    ...customUninstalled,
    id: "acme-runner-hub",
    name: "Acme Runner Hub",
    source: "custom",
    stack: "acme-runner-hub",
    installed: true,
    configured: true,
    status: "running",
    url: "https://runners.example.com",
    consoleUrl: "https://runners.example.com",
    uiCapabilities: ["builder.runs"],
    capabilityMeta: {
      "builder.runs": { en: "Custom Runner Queue", zh: "自定义构建队列" },
    },
  };

  const payload = {
    ...SAMPLE_ADDONS_PAYLOAD,
    availableCredentials: {
      registries: [{ host: "registry.example.com", username: "ci-bot", configured: true }],
      gitProviders: [{ id: "gh-1", type: "github", account: "acme-org", baseUrl: "https://github.com", username: "acme", configured: true }],
    },
    addons: [customUninstalled, localPlugin, customInstalledRunner],
  };

  addonsState = {
    data: payload,
    loading: false,
    error: "",
    notice: "",
    builderStatus: { runners: [] },
    editing: null,
    preset: "",
    formConfig: {},
    bundleUpdates: {},
    registerOpen: false,
  };

  const ownerEn = renderAddons(OWNER, "en");
  assert.match(ownerEn, /Register Plugin/);
  assert.match(ownerEn, /Acme CI/);
  assert.match(ownerEn, /Custom/);
  assert.match(ownerEn, /Local/);
  assert.match(ownerEn, /Acme Pipelines/);
  assert.match(ownerEn, /Custom Runner Queue/);
  // Unregister button shown ONLY for uninstalled custom plugin
  assert.ok(ownerEn.includes('aria-label="Unregister Acme CI"'));
  assert.match(ownerEn, />Unregister</);
  assert.ok(!ownerEn.includes('aria-label="Unregister Local Dev Tool"'));
  assert.ok(!ownerEn.includes('aria-label="Unregister Acme Runner Hub"'));
  // Runner onboarding card triggered declaratively via uiCapabilities: ["builder.runs"] on a custom addon
  assert.match(ownerEn, /0 \(action needed\)/);

  const ownerZh = renderAddons(OWNER, "zh");
  assert.match(ownerZh, /注册自定义插件/);
  assert.match(ownerZh, /自定义/);
  assert.match(ownerZh, /本地/);
  assert.match(ownerZh, /Acme 流水线/);
  assert.match(ownerZh, /移除插件定义/);

  const viewerEn = renderAddons(VIEWER, "en");
  assert.match(viewerEn, /Custom/);
  assert.match(viewerEn, /Local/);
  assert.match(viewerEn, /Acme Pipelines/);
  assert.ok(!viewerEn.includes("Register Plugin"));
  assert.ok(!viewerEn.includes('aria-label="Unregister Acme CI"'));

  // Admin has cluster:addons:write (can install/configure/uninstall) but lacks cluster:security:write (owner-only register/unregister)
  const adminEn = renderAddons(ADMIN, "en");
  assert.match(adminEn, />Install</);
  assert.match(adminEn, />Configure</);
  assert.ok(adminEn.includes('aria-label="Uninstall Acme Runner Hub"'));
  assert.ok(!adminEn.includes("Register Plugin"));
  assert.ok(!adminEn.includes('aria-label="Unregister Acme CI"'));
  assert.ok(!adminEn.includes(">Unregister<"));

  const adminZh = renderAddons(ADMIN, "zh");
  assert.ok(!adminZh.includes("注册自定义插件"));
  assert.ok(!adminZh.includes("移除插件定义"));

  // Declarative credential reuse panels inside configuration modal (enabled by integrations.credentialReuse, not addon.id)
  addonsState = {
    ...addonsState,
    editing: customUninstalled,
    preset: "default",
    formConfig: { domain: "ci.example.com" },
  };
  const modalHtml = renderAddons(OWNER, "en");
  assert.match(modalHtml, /Reuse saved Control registry credential/);
  assert.match(modalHtml, /Reuse saved Control Git credentials/);
  assert.match(modalHtml, /github:acme-org/);

  // And NOT rendered when integrations.credentialReuse is empty
  addonsState = {
    ...addonsState,
    editing: localPlugin,
    preset: "default",
    formConfig: { domain: "local.example.com" },
  };
  const noReuseModalHtml = renderAddons(OWNER, "en");
  assert.ok(!noReuseModalHtml.includes("Reuse saved Control registry credential"));
  assert.ok(!noReuseModalHtml.includes("Reuse saved Control Git credentials"));

  // Register Plugin modal renders luma.addon/v1 YAML textarea for owner, and stays closed for admin/viewer
  addonsState = {
    ...addonsState,
    editing: null,
    registerOpen: true,
  };
  const registerModalHtml = renderAddons(OWNER, "en");
  assert.match(registerModalHtml, /Register Custom Plugin/);
  assert.match(registerModalHtml, /luma\.addon\/v1/);
  assert.match(registerModalHtml, /custom-addon-manifest/);
  const adminRegisterModalHtml = renderAddons(ADMIN, "en");
  assert.ok(!adminRegisterModalHtml.includes("custom-addon-manifest"));
});

test("CUSTOM_ADDON_YAML_TEMPLATE is a valid declarative luma.addon/v1 compose manifest with defaultImages and render", () => {
  assert.match(CUSTOM_ADDON_YAML_TEMPLATE, /^apiVersion:\s*luma\.addon\/v1$/m);
  assert.match(CUSTOM_ADDON_YAML_TEMPLATE, /^kind:\s*compose$/m);
  assert.match(CUSTOM_ADDON_YAML_TEMPLATE, /^auth:\n\s+mode:\s*none$/m);
  assert.match(CUSTOM_ADDON_YAML_TEMPLATE, /^defaultImages:\n\s+app:\s*traefik\/whoami:v1\.10\.3$/m);
  assert.match(CUSTOM_ADDON_YAML_TEMPLATE, /^placement:/m);
  assert.match(CUSTOM_ADDON_YAML_TEMPLATE, /^presets:/m);
  assert.match(CUSTOM_ADDON_YAML_TEMPLATE, /^configSchema:/m);
  assert.match(CUSTOM_ADDON_YAML_TEMPLATE, /^render:\n\s+mode:\s*declarative$/m);
  assert.match(CUSTOM_ADDON_YAML_TEMPLATE, /\bservices:\n\s+app:/m);
  assert.match(CUSTOM_ADDON_YAML_TEMPLATE, /\bsidecar:/m);
  assert.match(CUSTOM_ADDON_YAML_TEMPLATE, /\bexposure:\s*"\{exposure\}"/);
  assert.match(CUSTOM_ADDON_YAML_TEMPLATE, /\bdomain:\s*"\{domain\}"/);
  assert.match(CUSTOM_ADDON_YAML_TEMPLATE, /\bport:\s*80\b/);
  assert.match(CUSTOM_ADDON_YAML_TEMPLATE, /\breplicas:\s*1\b/);
  assert.match(CUSTOM_ADDON_YAML_TEMPLATE, /\brestart:\s*unless-stopped\b/);
});

test("AddonsPage guards /addons?install=<id> deep-link for viewer and deployer roles without triggering recommend-placement", () => {
  const observeWithNode = {
    ...SAMPLE_ADDONS_PAYLOAD.addons[2],
    configSchema: [
      { key: "region", type: "region", group: "placement", tier: "basic", required: true, default: "cn" },
      { key: "node", type: "node", group: "placement", tier: "basic", required: true, default: "" },
    ],
  };
  const payload = {
    ...SAMPLE_ADDONS_PAYLOAD,
    nodeDetails: [
      { name: "mgr-1", displayName: "mgr-1", region: "cn", isManager: true, agentStatus: "ready", ready: true, memoryTotalMb: 8192, memoryAvailableMb: 4096, cpuCount: 4, publicIngressReady: true, diskUsedPercent: 30 },
      { name: "worker-1", displayName: "worker-1", region: "cn", isManager: false, agentStatus: "ready", ready: true, memoryTotalMb: 16384, memoryAvailableMb: 12000, cpuCount: 4, publicIngressReady: false, diskUsedPercent: 35 },
    ],
    addons: [SAMPLE_ADDONS_PAYLOAD.addons[0], SAMPLE_ADDONS_PAYLOAD.addons[1], observeWithNode],
  };

  // Pure helper guard
  assert.equal(resolveAutoInstallAddon(payload.addons, "observe", false), null);
  assert.equal(resolveAutoInstallAddon(payload.addons, "observe", true)?.id, "observe");
  assert.equal(resolveAutoInstallAddon(payload.addons, "missing", true), null);

  // Effect-level guard: viewer and deployer visiting /addons?install=observe do not open editor or call /recommend-placement
  const originalFetch = global.fetch;
  const fetchUrls = [];
  global.fetch = async (url) => {
    fetchUrls.push(String(url));
    return new Response(JSON.stringify({ nodes: payload.nodeDetails, recommendedNode: "worker-1" }), { status: 200 });
  };
  try {
    for (const restrictedPrincipal of [VIEWER, DEPLOYER]) {
      routerSearch = "install=observe";
      routerNavCalls = [];
      setEditingCalls = [];
      capturedEffects = [];
      fetchUrls.length = 0;
      addonsState = {
        data: payload,
        loading: false,
        error: "",
        notice: "",
        builderStatus: null,
        editing: null,
        preset: "",
        formConfig: {},
        bundleUpdates: {},
        placementNodeDetails: null,
        registerOpen: false,
      };
      captureEffects = true;
      renderAddons(restrictedPrincipal, "en");
      captureEffects = false;
      // The ?install= effect is the last registered useEffect in AddonsPage
      const installEffect = capturedEffects.at(-1);
      assert.ok(installEffect, "expected ?install= effect to be registered");
      installEffect.fn();
      assert.equal(setEditingCalls.length, 0, `${restrictedPrincipal.role} must not auto-open install modal`);
      assert.equal(
        fetchUrls.filter((u) => u.includes("recommend-placement")).length,
        0,
        `${restrictedPrincipal.role} must not call /recommend-placement`,
      );
      assert.deepEqual(routerNavCalls, [{ to: "/addons", opts: { replace: true } }]);
    }

    // Admin with cluster:addons:write DOES auto-open install modal and trigger /recommend-placement
    routerSearch = "install=observe";
    routerNavCalls = [];
    setEditingCalls = [];
    capturedEffects = [];
    fetchUrls.length = 0;
    captureEffects = true;
    renderAddons(ADMIN, "en");
    captureEffects = false;
    capturedEffects.at(-1).fn();
    assert.equal(setEditingCalls.length, 1);
    assert.equal(setEditingCalls[0].id, "observe");
    assert.ok(fetchUrls.some((u) => u.includes("/v1/addons/observe/recommend-placement")));
    assert.deepEqual(routerNavCalls, [{ to: "/addons", opts: { replace: true } }]);

    // Even if editing state were forced, viewer cannot render the configuration dialog
    addonsState = { ...addonsState, editing: observeWithNode };
    const viewerForcedDialog = renderAddons(VIEWER, "en");
    assert.ok(!viewerForcedDialog.includes("Save &amp; install"));
    assert.ok(!viewerForcedDialog.includes("Install Luma Observe"));
  } finally {
    captureEffects = false;
    routerSearch = "";
    global.fetch = originalFetch;
  }
});

test("AddonsPage.tsx contains zero hardcoded addon.id checks for eye, builder, or observe", () => {
  const source = fs.readFileSync(path.resolve(__dirname, "../src/pages/AddonsPage.tsx"), "utf8");
  const forbidden = /\b(?:addon|editing|item|opts|justDeployedAddonId)(?:\.id|\.addonId)?\s*===?\s*["'](?:eye|builder|observe)["']/;
  assert.equal(forbidden.test(source), false, "Found hardcoded addon ID branch in AddonsPage.tsx");
});
