const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const Module = require("node:module");
const test = require("node:test");
const ts = require("typescript");
const projectRequire = Module.createRequire(path.resolve(__dirname, "../../package.json"));
const React = projectRequire("react");
const { renderToStaticMarkup } = projectRequire("react-dom/server");
let route = "/settings/secrets";
const longName = "very-long-resource-".repeat(12);
const cache = new Map();
function load(filename) {
  filename = path.resolve(__dirname, "../src", filename);
  if (cache.has(filename)) return cache.get(filename);
  const mod = new Module(filename, module);
  mod.filename = filename;
  mod.paths = module.paths;
  mod.require = (name) => {
    if (name === "react") return { ...React, useState(initial) {
      if (initial && typeof initial === "object" && "secrets" in initial) return [{ ...initial, secrets: [longName], loading: false, gitProviders: [{ id: longName, account: longName, configured: true }] }, () => {}];
      if (initial instanceof Set) return [new Set(["global:other"]), () => {}];
      return [initial, () => {}];
    } };
    if (name.endsWith("/router")) return { useRouter: () => ({ path: route, search: "", navigate() {} }), useSearchParams: () => new URLSearchParams(""), toHref: (value) => `/dashboard${value}`, isPlainLeftClick: () => true, spaLink: (to) => ({ href: `/dashboard${to}`, onClick() {} }) };
    if (name.endsWith("/ConfirmDialog")) return { useConfirm: () => ({ confirm() {}, element: null }) };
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
  mod._compile(ts.transpileModule(fs.readFileSync(filename, "utf8"), { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX } }).outputText, filename);
  cache.set(filename, mod.exports);
  return mod.exports;
}
const { CredentialsPage } = load("pages/CredentialsPage.tsx");
const { ResourceDetailPage } = load("pages/ResourceDetailPage.tsx");
test("credentials retain full long names, scope and rotation actions inside their scroll region", () => {
  route = "/settings/secrets";
  const html = renderToStaticMarkup(React.createElement(CredentialsPage, { lang: "en", token: "test" }));
  assert.ok(html.includes(longName));
  assert.match(html, /tabindex="0" role="region" aria-label="Secrets, horizontally scrollable"/);
  assert.match(html, /Rotate/);
  assert.match(html, /write-only/i);
  assert.match(html, /settings-workspace/);
});

test("node detail workloads link to full application pages and fall back for standalone services", () => {
  route = "/fleet/gcp";
  const html = renderToStaticMarkup(React.createElement(ResourceDetailPage, {
    lang: "zh",
    token: "test",
    node: { name: "gcp", region: "global", state: "ready", agentStatus: "ready", agentOs: "linux" },
    services: [
      {
        name: "coshot-colab-controller",
        fullName: "coshot-colab-controller",
        stack: "coshot-colab-controller",
        node: "gcp",
        status: "running",
        running: 1,
        desired: 1,
      },
      {
        name: "worker",
        fullName: "vibecheck_worker",
        stack: "vibecheck",
        node: "gcp",
        status: "running",
        running: 1,
        desired: 1,
      },
      {
        name: "traefik-node-gcp",
        fullName: "traefik-node-gcp",
        stack: "traefik-node-gcp",
        node: "gcp",
        status: "running",
        running: 1,
        desired: 1,
      },
    ],
    applicationNames: ["coshot-colab-controller", "vibecheck"],
    onTerminal() {},
  }));
  assert.ok(html.includes('href="/dashboard/apps/coshot-colab-controller/overview"'));
  assert.ok(html.includes('href="/dashboard/apps/vibecheck/services/vibecheck_worker"'));
  assert.ok(html.includes('href="/dashboard/services/traefik-node-gcp"'));
});

test("service detail falls back to task image when top-level service image is empty", () => {
  route = "/services/coshot-colab-controller";
  const imageRef = "100.66.177.70:5000/liutianjie/placetoworld-controller@sha256:2603bb24";
  const html = renderToStaticMarkup(React.createElement(ResourceDetailPage, {
    lang: "zh",
    token: "test",
    service: {
      name: "coshot-colab-controller",
      fullName: "coshot-colab-controller",
      stack: "coshot-colab-controller",
      region: "global",
      exposure: "none",
      node: "gcp",
      status: "running",
      running: 1,
      desired: 1,
      image: "",
      tasks: [{ id: "task-1", image: imageRef, node: "gcp", state: "running" }],
    },
    services: [],
    applicationNames: ["coshot-colab-controller"],
    onTerminal() {},
  }));
  assert.ok(html.includes(imageRef));
});
