const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const Module = require("node:module");
const test = require("node:test");
const ts = require("typescript");
const cache = new Map();
function load(relative) {
  const filename = path.resolve(__dirname, "../src", relative);
  if (cache.has(filename)) return cache.get(filename).exports;
  const mod = new Module(filename, module);
  cache.set(filename, mod);
  mod.filename = filename;
  mod.paths = module.paths;
  mod.require = (name) => name.startsWith(".") ? load(path.relative(path.resolve(__dirname, "../src"), path.resolve(path.dirname(filename), name + ".ts"))) : require(name);
  mod._compile(ts.transpileModule(fs.readFileSync(filename, "utf8"), { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 }, fileName: filename }).outputText, filename);
  return mod.exports;
}
const { channelRequest, webhookChannelRequest, alertChannelTypeLabel, ruleRequest, newAlertRule, mergeAlertPages, alertStatusLabel, localizeAlertPreset, getAlerting, postAlerting } = load("alertingApi.ts");

test("app bot channel edits preserve the write-only App Secret and require three connection fields for creation", () => {
  assert.deepEqual(channelRequest("channel-1", " Ops ", true, "cli_app", "", "oc_chat"), { id: "channel-1", name: "Ops", type: "feishu", enabled: true, appId: "cli_app", chatId: "oc_chat" });
  assert.deepEqual(channelRequest("channel-1", "Ops", true, " cli_app ", " new-secret ", " oc_chat "), { id: "channel-1", name: "Ops", type: "feishu", enabled: true, appId: "cli_app", appSecret: "new-secret", chatId: "oc_chat" });
  assert.equal(channelRequest("", "", true, "cli_app", "new-secret", "oc_chat").name, "飞书告警");
  assert.throws(() => channelRequest("", "Ops", true, "cli_app", "", "oc_chat"), /App Secret/);
  assert.throws(() => channelRequest("", "Ops", true, "", "secret", "oc_chat"), /App ID/);
  assert.throws(() => channelRequest("channel-1", "Ops", true, "cli_app", "", ""), /chat ID/);
});

test("zero-duration build-failure preset survives rule form serialization", () => {
  const preset = { metric: "build.failed", name: "Build failed", threshold: 0, forSeconds: 0, unit: "count", description: "" };
  const rule = newAlertRule(preset);
  assert.equal(rule.threshold, 0);
  assert.equal(rule.forSeconds, 0);
  rule.channelIds = ["ops", "ops", "team"];
  const saved = ruleRequest(rule);
  assert.equal(saved.id, undefined);
  assert.deepEqual(saved.channelIds, ["ops", "team"]);
  assert.equal(saved.noData, "keep");
  for (const [field, value] of [["threshold", NaN], ["forSeconds", -1], ["repeatSeconds", Infinity]]) assert.throws(() => ruleRequest({ ...rule, [field]: value }));
});

test("pagination merges boundary duplicates without losing updated incidents", () => {
  assert.deepEqual(mergeAlertPages([{ id: 9, status: "firing" }, { id: 8, status: "pending" }], [{ id: 8, status: "resolved" }, { id: 7, status: "resolved" }]), [{ id: 9, status: "firing" }, { id: 8, status: "resolved" }, { id: 7, status: "resolved" }]);
});

test("queued and retry states never present delivery as sent", () => {
  assert.equal(alertStatusLabel("pending", false), "Pending");
  assert.equal(alertStatusLabel("retry", false), "Retrying");
  assert.equal(alertStatusLabel("sending", true), "发送中");
  assert.equal(alertStatusLabel("sent", true), "已发送");
  assert.equal(alertStatusLabel("closed", true), "已关闭");
  assert.notEqual(alertStatusLabel("closed", true), alertStatusLabel("resolved", true));
});

test("English preset text preserves metric identity and threshold values", () => {
  const preset = { metric: "node.disk", name: "磁盘空间紧张", description: "文件系统", threshold: 90, forSeconds: 300, unit: "percent" };
  const translated = localizeAlertPreset(preset, false);
  assert.equal(translated.name, "Disk space pressure");
  assert.equal(translated.metric, preset.metric);
  assert.equal(translated.threshold, 90);
  assert.equal(translated.unit, "%");
  assert.equal(preset.name, "磁盘空间紧张");
});

test("alert requests retain auth, cancellation, and server error details", async () => {
  const original = global.fetch;
  const calls = [];
  const signal = new AbortController().signal;
  global.fetch = async (url, options) => {
    calls.push({ url, options });
    if (options.method === "POST") return new Response(JSON.stringify({ error: "wait 30 seconds between channel tests" }), { status: 400 });
    return new Response(JSON.stringify({ items: [] }));
  };
  try {
    assert.deepEqual(await getAlerting("incidents?status=firing", "management-token", signal), { items: [] });
    assert.equal(calls[0].url, "/v1/alerting/incidents?status=firing");
    assert.equal(calls[0].options.headers.Authorization, "Bearer management-token");
    assert.equal(calls[0].options.signal, signal);
    await assert.rejects(postAlerting("channels/ops/test", "management-token", {}, signal), /wait 30 seconds/);
  } finally { global.fetch = original; }
});


test("observed values use metric units, bounded precision and explicit missing-data states", () => {
  // Compile the actual pure formatter from the component, without mounting React.
  const filename = path.resolve(__dirname, "../src/components/AlertingPanel.tsx");
  const source = ts.createSourceFile(filename, fs.readFileSync(filename, "utf8"), ts.ScriptTarget.Latest, true, ts.ScriptKind.TSX);
  const formatter = source.statements.find((node) => ts.isFunctionDeclaration(node) && node.name?.text === "formatAlertObservedValue");
  assert.ok(formatter, "formatter is exported by the rendered component");
  const mod = new Module(filename, module);
  mod._compile(ts.transpileModule(formatter.getText(source), { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 } }).outputText, filename);
  const format = mod.exports.formatAlertObservedValue;
  assert.equal(format("node.offline", 14.673213958740234, false, true), "14.7 秒");
  assert.equal(format("task.queue_age", 601.234567, false, false), "601.2 s");
  for (const metric of ["node.cpu", "node.memory", "node.disk", "node.inode", "app.memory"]) assert.equal(format(metric, 91.234567, false, true), "91.2%");
  assert.equal(format("node.cpu", 0, false, false), "0%");
  assert.equal(format("build.failed", 1, false, true), "失败");
  assert.equal(format("build.failed", 0, false, false), "Not failed");
  for (const value of [null, undefined, NaN, Infinity]) assert.equal(format("node.disk", value, false, true), "缺少采样");
  assert.equal(format("node.disk", 90, true, false), "No data");
});

test("log rules preserve conditions across form serialization and reject unscoped scans", () => {
  const initial = newAlertRule({ metric: "app.log_matches", name: "Failures", threshold: 4, forSeconds: 0, unit: "count" });
  assert.equal(initial.target, "");
  assert.throws(() => ruleRequest(initial));
  const rule = { ...initial, target: "ledger", logQuery: { ...initial.logQuery, task: "worker", contains: "failed", exclude: "expected" } };
  assert.deepEqual(ruleRequest(rule).logQuery, rule.logQuery);
  assert.throws(() => ruleRequest({ ...rule, target: "*" }));
  assert.throws(() => ruleRequest({ ...rule, logQuery: { windowSeconds: 300, field: "level" } }));
});


test("application filters reach the server and log links retain the evidence window", async () => {
  const { fetchAlertTab, alertLogExploreUrl } = load("alertingApi.ts");
  const original = global.fetch;
  const urls = [];
  global.fetch = async url => { urls.push(url); return new Response(JSON.stringify({ items: [] })); };
  try {
    await fetchAlertTab("alerts", "token", "resolved", undefined, "app & staging");
    for (const url of urls) assert.equal(new URL(url, "https://luma.test").searchParams.get("app"), "app & staging");
    assert.ok(urls.some(url => url.includes("status=resolved")));
    const url = new URL(alertLogExploreUrl({ app: "ledger", task: 'worker"}', windowStart: 1000, windowEnd: 1300 }), "https://luma.test");
    const pane = JSON.parse(url.searchParams.get("panes")).logs;
    assert.deepEqual(pane.range, { from: new Date(1000000).toISOString(), to: new Date(1300000).toISOString() });
    assert.equal(pane.queries[0].expr, '{app="ledger",task="worker\\\"}"}');
    assert.equal(pane.queries[0].maxLines, 100);
  } finally { global.fetch = original; }
});


test("task heartbeat editing requires an explicit application and expected service", () => {
  const rule = newAlertRule({metric: "app.task_heartbeat_age", name: "Heartbeat", threshold: 120, forSeconds: 180});
  assert.equal(rule.noData, "alert");
  assert.throws(() => ruleRequest({...rule, target: "tasks"}), /OTel/);
  assert.throws(() => ruleRequest({...rule, target: "*", taskQuery: {service: "worker"}}), /one application/);
  const saved = ruleRequest({...rule, target: "tasks", taskQuery: {service: "worker"}});
  assert.deepEqual(saved.taskQuery, {service: "worker"});
});

test("expected signal rules retain explicit scope and enable missing-data alerts", () => {
  const pipeline = newAlertRule({ metric: "observe.metrics_age", name: "Pipeline" });
  assert.equal(ruleRequest(pipeline).target, "metrics");
  assert.equal(pipeline.noData, "alert");
  assert.throws(() => ruleRequest({ ...pipeline, target: "*" }));
  const completion = { ...newAlertRule({ metric: "app.task_completion_missing", name: "Periodic task" }), target: "tasks",
    taskQuery: { service: "worker", framework: "celery", taskName: "periodic.flush", windowSeconds: 120 } };
  assert.deepEqual(ruleRequest(completion).taskQuery, completion.taskQuery);
  assert.equal(completion.noData, "alert");
  for (const change of [{ service: "" }, { taskName: "" }, { taskName: "bad\nname" }, { framework: "invalid" }, { windowSeconds: 59 }, { windowSeconds: 3601 }, { windowSeconds: 120.5 }]) {
    assert.throws(() => ruleRequest({ ...completion, taskQuery: { ...completion.taskQuery, ...change } }));
  }
});

test("webhook channel request enforces https:// URL, rejects http://, allows optional signing secret, and preserves secret on edit", () => {
  assert.deepEqual(
    webhookChannelRequest("", " PagerDuty ", true, " https://hooks.example.com/alerts ", ""),
    { id: undefined, name: "PagerDuty", type: "webhook", enabled: true, webhookUrl: "https://hooks.example.com/alerts" },
  );
  assert.deepEqual(
    webhookChannelRequest("", "", true, "https://hooks.example.com/alerts", " top-secret "),
    { id: undefined, name: "Webhook 告警", type: "webhook", enabled: true, webhookUrl: "https://hooks.example.com/alerts", webhookSecret: "top-secret" },
  );
  // Leaving secret blank on edit omits webhookSecret so Control keeps the saved secret
  assert.deepEqual(
    webhookChannelRequest("wh-1", "Ops Webhook", false, "https://hooks.example.com/hook", "   "),
    { id: "wh-1", name: "Ops Webhook", type: "webhook", enabled: false, webhookUrl: "https://hooks.example.com/hook" },
  );
  assert.deepEqual(
    webhookChannelRequest("wh-1", "Ops Webhook", true, "https://hooks.example.com/v2", "rotated-secret"),
    { id: "wh-1", name: "Ops Webhook", type: "webhook", enabled: true, webhookUrl: "https://hooks.example.com/v2", webhookSecret: "rotated-secret" },
  );
  assert.throws(() => webhookChannelRequest("", "Ops", true, "", ""), /Webhook URL/);
  assert.throws(() => webhookChannelRequest("", "Ops", true, "not-a-url", ""), /valid https:\/\//);
  assert.throws(() => webhookChannelRequest("", "Ops", true, "http://hooks.example.com/alerts", ""), /Webhook URL must use https:\/\//);
  assert.throws(() => webhookChannelRequest("wh-1", "Ops", false, "http://10.0.0.5:8080/hook", ""), /Webhook URL must use https:\/\//);
  assert.throws(() => webhookChannelRequest("", "Ops", true, "ftp://hooks.example.com/a", ""), /Webhook URL must use https:\/\//);

  assert.equal(alertChannelTypeLabel("feishu", false), "Feishu Bot");
  assert.equal(alertChannelTypeLabel("feishu", true), "飞书应用机器人");
  assert.equal(alertChannelTypeLabel("webhook", false), "Webhook");
  assert.equal(alertChannelTypeLabel("webhook", true), "通用 Webhook");
});

test("AlertingPanel renders webhook and Feishu channels, type selector, and webhook editor form", () => {
  const projectRequire = Module.createRequire(path.resolve(__dirname, "../../package.json"));
  const React = projectRequire("react");
  const { renderToStaticMarkup } = projectRequire("react-dom/server");

  let routerPath = "/observe/channels";
  let tabQueryData = null;
  let injectedChannel = null;
  let panelStateSlot = 0;

  const uiCache = new Map();
  function loadUi(filename) {
    filename = path.resolve(__dirname, "../src", filename);
    if (uiCache.has(filename)) return uiCache.get(filename);
    const mod = new Module(filename, module);
    mod.filename = filename;
    mod.paths = module.paths;
    mod.require = (name) => {
      if (name === "react") {
        return {
          ...React,
          useState(initial) {
            const slot = panelStateSlot++;
            if (slot === 8 && injectedChannel !== undefined) return [injectedChannel, () => {}];
            return [typeof initial === "function" ? initial() : initial, () => {}];
          },
        };
      }
      if (name === "@tanstack/react-query") {
        return {
          keepPreviousData: undefined,
          useQuery: ({ queryKey }) => {
            if (queryKey[1] === "tab") {
              return { data: tabQueryData, dataUpdatedAt: 1, isError: false, isPlaceholderData: false, error: null };
            }
            return { data: undefined, dataUpdatedAt: 0, isError: false, isPlaceholderData: false, error: null };
          },
        };
      }
      if (name === "../queryClient") {
        return {
          useDashboardQueryClient: () => ({ invalidateQueries: async () => {} }),
          withTimeoutSignal: () => ({ signal: new AbortController().signal, cleanup() {} }),
        };
      }
      if (name === "../router") {
        return {
          useRouter: () => ({ path: routerPath, search: "", navigate() {} }),
          useSearchParams: () => new URLSearchParams(""),
          spaLink: (to) => ({ href: `/dashboard${to}`, onClick() {} }),
        };
      }
      if (name === "./observeRefresh") {
        return {
          formatClock: () => "12:00",
          useObserveRefresh: () => ({ markUpdated() {}, setRefreshing() {} }),
        };
      }
      if (name === "./ConfirmDialog") {
        return { useConfirm: () => ({ confirm: async () => true, element: null }) };
      }
      if (name === "./ExternalAlerts") {
        return { ExternalAlerts: () => null, evidenceSummary: (s) => s };
      }
      if (name.endsWith(".css")) return {};
      if (name.startsWith("@/")) {
        const base = path.resolve(__dirname, "../src", name.slice(2));
        const resolved = [base, `${base}.ts`, `${base}.tsx`].find((file) => fs.existsSync(file) && fs.statSync(file).isFile());
        if (resolved) return loadUi(resolved);
      }
      if (name.startsWith(".")) {
        const base = path.resolve(path.dirname(filename), name);
        const resolved = [base, `${base}.ts`, `${base}.tsx`].find((file) => fs.existsSync(file) && fs.statSync(file).isFile());
        if (resolved) return loadUi(resolved);
      }
      return projectRequire(name);
    };
    mod._compile(
      ts.transpileModule(fs.readFileSync(filename, "utf8"), {
        compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020, jsx: ts.JsxEmit.ReactJSX },
        fileName: filename,
      }).outputText,
      filename,
    );
    uiCache.set(filename, mod.exports);
    return mod.exports;
  }

  const { PrincipalProvider } = loadUi("lib/rbacContext.tsx");
  const { AlertingPanel } = loadUi("components/AlertingPanel.tsx");
  const OWNER = { id: "u1", username: "owner", displayName: "Owner", role: "owner", appScopes: ["*"], permissions: ["*"] };

  const channels = [
    {
      id: "fs-1",
      name: "Ops Feishu",
      type: "feishu",
      enabled: true,
      appId: "cli_ops_1",
      chatId: "oc_chat_1",
      appSecretConfigured: true,
    },
    {
      id: "wh-signed",
      name: "Signed Webhook",
      type: "webhook",
      enabled: true,
      webhookUrl: "https://hooks.example.com/signed",
      webhookSecretConfigured: true,
    },
    {
      id: "wh-unsigned",
      name: "Unsigned Webhook",
      type: "webhook",
      enabled: true,
      webhookUrl: "https://hooks.example.com/unsigned",
      webhookSecretConfigured: false,
    },
  ];

  tabQueryData = {
    overview: { counts: { pending: 0, firing: 0, resolved: 0 }, lastEvaluatedAt: Math.floor(Date.now() / 1000), silencedUntil: 0, enabledRules: 1, channels: 3 },
    channels: { items: channels },
    deliveries: {
      items: [
        { id: 101, channelId: "wh-signed", kind: "test", status: "sent", attempts: 1, createdAt: 1700000000, sentAt: 1700000001 },
        { id: 102, channelId: "fs-1", kind: "test", status: "sent", attempts: 1, createdAt: 1700000000, sentAt: 1700000001 },
      ],
    },
  };

  function renderPanel(lang) {
    panelStateSlot = 0;
    return renderToStaticMarkup(
      React.createElement(
        PrincipalProvider,
        { principal: OWNER },
        React.createElement(AlertingPanel, { lang, token: "test", tab: "notifications" }),
      ),
    );
  }

  // 1. Channel list view renders Feishu & Webhook badges, URLs, signing status, and delivery labels
  routerPath = "/observe/channels";
  injectedChannel = null;
  const listEn = renderPanel("en");
  assert.match(listEn, /Feishu Bot/);
  assert.match(listEn, /Webhook/);
  assert.match(listEn, /generic HTTPS webhooks/);
  assert.match(listEn, /https:\/\/hooks\.example\.com\/signed/);
  assert.match(listEn, /https:\/\/hooks\.example\.com\/unsigned/);
  assert.match(listEn, /Configured \(HMAC-SHA256\)/);
  assert.match(listEn, /Not set \(optional\)/);
  assert.match(listEn, /Accepted by webhook/);
  assert.match(listEn, /Accepted by Feishu/);
  // Unsigned enabled webhook channel must still allow Test Send (not disabled)
  assert.equal((listEn.match(/disabled=""[^>]*>Send test message/g) || []).length, 0);

  const listZh = renderPanel("zh");
  assert.match(listZh, /飞书应用机器人/);
  assert.match(listZh, /通用 Webhook/);
  assert.match(listZh, /通用 HTTPS Webhook/);
  assert.match(listZh, /已配置 \(HMAC-SHA256\)/);
  assert.match(listZh, /未配置（可选）/);
  assert.match(listZh, /Webhook 已接收/);

  // 2. Create webhook channel form shows type selector, Webhook URL, Signing Secret, X-Luma-Signature-256, and omits Feishu fields
  routerPath = "/observe/channels/new";
  injectedChannel = {
    id: "",
    name: "Webhook alerts",
    type: "webhook",
    enabled: true,
    webhookUrl: "",
    webhookSecretConfigured: false,
  };
  const createWebhookEn = renderPanel("en");
  assert.match(createWebhookEn, /Channel type/);
  assert.match(createWebhookEn, /Feishu Bot/);
  assert.match(createWebhookEn, /Webhook/);
  assert.match(createWebhookEn, /any HTTPS endpoint/);
  assert.match(createWebhookEn, /HTTPS endpoint receiving POST JSON alert payloads/);
  assert.ok(!createWebhookEn.includes("HTTP(S)"));
  assert.match(createWebhookEn, /alert-channel-webhook-url/);
  assert.match(createWebhookEn, /alert-channel-webhook-secret/);
  assert.match(createWebhookEn, /Signing Secret \(optional\)/);
  assert.match(createWebhookEn, /X-Luma-Signature-256/);
  assert.ok(!createWebhookEn.includes("alert-channel-app-id"));
  assert.ok(!createWebhookEn.includes("Feishu card actions"));

  const createWebhookZh = renderPanel("zh");
  assert.match(createWebhookZh, /渠道类型/);
  assert.match(createWebhookZh, /飞书应用机器人/);
  assert.match(createWebhookZh, /通用 Webhook/);
  assert.match(createWebhookZh, /向任意 HTTPS 接口推送/);
  assert.match(createWebhookZh, /HTTPS 接口地址/);
  assert.ok(!createWebhookZh.includes("HTTP(S)"));
  assert.match(createWebhookZh, /签名密钥（可选）/);
  assert.match(createWebhookZh, /X-Luma-Signature-256/);

  // 3. Create Feishu channel form preserves existing App ID / Secret / Chat ID and card actions
  injectedChannel = {
    id: "",
    name: "Feishu alerts",
    type: "feishu",
    enabled: true,
    appId: "",
    chatId: "",
    appSecretConfigured: false,
  };
  const createFeishuEn = renderPanel("en");
  assert.match(createFeishuEn, /Channel type/);
  assert.match(createFeishuEn, /alert-channel-app-id/);
  assert.match(createFeishuEn, /alert-channel-secret/);
  assert.match(createFeishuEn, /alert-channel-chat/);
  assert.match(createFeishuEn, /Feishu card actions/);
  assert.ok(!createFeishuEn.includes("alert-channel-webhook-url"));

  // 4. Edit existing webhook channel hides type switcher, preserves existing secret hint, and shows Delete channel
  routerPath = "/observe/channels/wh-signed";
  injectedChannel = channels[1];
  const editWebhookEn = renderPanel("en");
  assert.ok(!editWebhookEn.includes("alert-channel-type"));
  assert.match(editWebhookEn, /https:\/\/hooks\.example\.com\/signed/);
  assert.match(editWebhookEn, /Configured; leave blank to keep existing secret/);
  assert.match(editWebhookEn, /Delete channel/);
});
