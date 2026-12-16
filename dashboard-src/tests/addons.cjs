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
  bundleUpdates: {},
};
let addonsStateSlot = 0;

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
          if (slot === 23) return [addonsState.bundleUpdates, () => {}];
          return [typeof initial === "function" ? initial() : initial, () => {}];
        },
      };
    }
    if (name.endsWith("/router") || name === "../router") {
      return {
        useRouter: () => ({ path: "/addons", search: "", navigate() {} }),
        useSearchParams: () => new URLSearchParams(""),
        toHref: (value) => `/dashboard${value}`,
        isPlainLeftClick: () => true,
        spaLink: (to) => ({ href: `/dashboard${to}`, onClick() {} }),
      };
    }
    if (name.endsWith(".css")) return {};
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
  fieldTier,
  fmtMemory,
  loc,
  pickBestNode,
  resolveEffectiveRequirements,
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
});

test("sortNodesForAddon and pickBestNode prioritize readiness, public ingress for eye, manager for builder, and free RAM", () => {
  const nodes = [
    { name: "offline-big", displayName: "offline-big", region: "cn", isManager: false, agentStatus: "offline", ready: false, memoryTotalMb: 32768, memoryAvailableMb: 30000, cpuCount: 8, publicIngressReady: true },
    { name: "worker-small", displayName: "worker-small", region: "cn", isManager: false, agentStatus: "ready", ready: true, memoryTotalMb: 4096, memoryAvailableMb: 2048, cpuCount: 2, publicIngressReady: true },
    { name: "mgr-1", displayName: "mgr-1", region: "cn", isManager: true, agentStatus: "ready", ready: true, memoryTotalMb: 8192, memoryAvailableMb: 4096, cpuCount: 4, publicIngressReady: false },
    { name: "worker-big", displayName: "worker-big", region: "cn", isManager: false, agentStatus: "ready", ready: true, memoryTotalMb: 16384, memoryAvailableMb: 12000, cpuCount: 4, publicIngressReady: false },
    { name: "global-only", displayName: "global-only", region: "global", isManager: false, agentStatus: "ready", ready: true, memoryTotalMb: 16384, memoryAvailableMb: 14000, cpuCount: 4, publicIngressReady: true },
  ];

  // Builder prefers manager node over larger worker
  const forBuilder = sortNodesForAddon(nodes.filter((n) => n.region === "cn"), {
    addonId: "builder",
    presetId: "default",
    exposure: "cn-edge",
    managerNode: "mgr-1",
  });
  assert.equal(forBuilder[0].name, "mgr-1");
  assert.equal(forBuilder.at(-1).name, "offline-big");

  // Eye with node-edge prefers publicIngressReady node
  const forEye = sortNodesForAddon(nodes.filter((n) => n.region === "cn"), {
    addonId: "eye",
    presetId: "node-edge",
    exposure: "node-edge",
    managerNode: "mgr-1",
  });
  assert.equal(forEye[0].name, "worker-small");

  // Generic stateful addon picks highest free memory ready node in target region
  assert.equal(pickBestNode(nodes, { region: "cn", addonId: "observe", presetId: "single-node", exposure: "cn-edge", managerNode: "mgr-1" }), "worker-big");
  assert.equal(pickBestNode(nodes, { region: "global", addonId: "observe", presetId: "single-node", exposure: "external-edge", managerNode: "mgr-1" }), "global-only");
  assert.equal(pickBestNode(nodes, { region: "home", addonId: "observe", presetId: "single-node", exposure: "none", managerNode: "mgr-1" }), "");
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
});
