import { hasAddonCapability, hasAnyAddonCapability } from "./addonCapabilities.ts";
import type { DashboardViewModel, NavPage } from "./dashboardViewModel";
import { hasAnyPermission, hasPermission, type Principal } from "./lib/rbac.ts";
import type { Lang } from "./types";

/** Icon names resolve to components in the sidebar; nav data stays plain so Node tests can import it. */
export type NavIconName = "overview" | "applications" | "deployments" | "observability" | "infrastructure" | "addons" | "settings" | "setup";

export type NavItem = {
  id: NavPage;
  icon: NavIconName;
  label: string;
  value?: number | null;
  detail: string;
  children?: NavChild[];
};
/**
 * A secondary destination. `exact` stops the href from claiming nested paths;
 * `also` lists extra path prefixes (task pages, object details) that belong to it.
 */
export type NavChild = { href: string; label: string; detail: string; exact?: boolean; also?: string[] };
export type NavGroup = { key: string; label: string | null; items: NavItem[] };

// Pages without their own sidebar entry highlight the workspace that owns them.
const WORKSPACE_BY_PAGE: Partial<Record<NavPage, NavPage>> = {
  deploy: "applications",
  builder: "applications",
  storage: "nodes",
  maintenance: "credentials",
  security: "credentials",
};

export function navWorkspace(page: NavPage): NavPage {
  return WORKSPACE_BY_PAGE[page] || page;
}

function matchLength(prefix: string, path: string): number {
  return path === prefix || path.startsWith(`${prefix}/`) ? prefix.length : -1;
}

/** The single secondary page that owns `path`; the most specific match wins. */
export function activeNavChild(item: NavItem | undefined, path: string): NavChild | undefined {
  let best: NavChild | undefined;
  let bestLength = -1;
  for (const child of item?.children || []) {
    const own = child.exact ? (path === child.href ? child.href.length : -1) : matchLength(child.href, path);
    const length = Math.max(own, ...(child.also || []).map((prefix) => matchLength(prefix, path)));
    if (length > bestLength) {
      best = child;
      bestLength = length;
    }
  }
  return best;
}

/** Object workspaces own their secondary pages; badges are reserved for actionable issues. */
export function buildNavGroups(lang: Lang, vm: DashboardViewModel, principal?: Principal | null): NavGroup[] {
  const zh = lang === "zh";
  const issues = vm.issueCounts.critical + vm.issueCounts.warning;
  const addons = vm.addons;
  const hasObserveStatus = hasAddonCapability(addons, "observe.status");
  const hasObserveApps = hasAddonCapability(addons, "observe.apps");
  const hasObserveSettings = hasAddonCapability(addons, "observe.settings");
  const hasEyeRum = hasAddonCapability(addons, "eye.rum");
  const hasBuilderRuns = hasAddonCapability(addons, "builder.runs");
  const hasRichObserve = hasAnyAddonCapability(addons, ["observe.status", "observe.apps", "eye.rum"]);

  const canClusterRead = hasPermission(principal, "cluster:read");
  const canAppRead = hasPermission(principal, "app:read");
  const canAppDeploy = hasPermission(principal, "app:deploy");
  const canObserveRead = hasPermission(principal, "observe:read");
  const canObserveWrite = hasPermission(principal, "observe:write");
  const canSettingsWrite = hasPermission(principal, "cluster:settings:write");
  const canMaintenanceWrite = hasPermission(principal, "cluster:maintenance:write");
  const canAddonsWrite = hasPermission(principal, "cluster:addons:write");
  const canSecretsAccess = hasAnyPermission(principal, ["app:secrets:read", "app:secrets:write", "cluster:settings:write"]);

  const observeChildren: NavChild[] = [
    { href: "/observe", label: zh ? "告警事件" : "Incidents", detail: zh ? "当前触发与历史告警" : "Active and historical incidents" },
    ...(hasObserveStatus ? [{ href: "/observe/status", label: zh ? "采集状态" : "Platform health", detail: zh ? "指标、日志与链路采集健康" : "Collection, query and storage health" }] : []),
    ...(hasObserveApps ? [{ href: "/observe/apps", label: zh ? "应用监控" : "App monitoring", detail: zh ? "按应用查看请求、日志与链路" : "Requests, logs and traces by app", also: ["/observe/logs"] }] : []),
    ...(hasEyeRum ? [{ href: "/observe/eye", label: zh ? "前端监控" : "Frontend RUM", detail: zh ? "Luma Eye 访客、崩溃与会话回放" : "Luma Eye analytics, crashes and session replay" }] : []),
    { href: "/observe/metrics", label: zh ? "资源指标" : "Metrics", detail: zh ? "节点与服务资源曲线" : "Node and service metrics" },
    { href: "/observe/rules", label: zh ? "告警规则" : "Rules", detail: zh ? "配置触发条件" : "Configure alert conditions" },
    { href: "/observe/channels", label: zh ? "通知渠道" : "Channels", detail: zh ? "管理通知出口" : "Manage notification destinations" },
    ...(hasObserveSettings && canObserveWrite ? [{ href: "/observe/settings", label: zh ? "看板分享" : "Dashboard sharing", detail: zh ? "Grafana 看板对外分享" : "External Grafana dashboard sharing" }] : []),
  ];

  const workspaceItems: NavItem[] = [
    { id: "overview", icon: "overview", label: zh ? "总览" : "Overview", value: issues || null, detail: zh ? "运行概况与待处理事项" : "Operations and attention queue" },
    ...(canAppRead ? [{ id: "applications" as const, icon: "applications" as const, label: zh ? "应用" : "Applications", detail: zh ? "服务、实例、终端与生命周期" : "Services, instances, terminal and lifecycle" }] : []),
    ...(canAppRead || canAppDeploy ? [{ id: "deployments" as const, icon: "deployments" as const, label: zh ? "部署记录" : "Deployments", detail: hasBuilderRuns ? (zh ? "构建、部署与任务记录" : "Builds, deployments and tasks") : (zh ? "部署历史与发布记录" : "Deployment history and releases") }] : []),
    ...(canObserveRead ? [{ id: "observability" as const, icon: "observability" as const, label: hasRichObserve ? (zh ? "可观测" : "Observability") : (zh ? "监控与告警" : "Monitoring"), detail: hasRichObserve ? (zh ? "指标、日志、前端与告警" : "Metrics, logs, RUM and alerts") : (zh ? "资源指标与告警" : "Resource metrics and alerts"), children: observeChildren }] : []),
    ...(canClusterRead ? [{ id: "nodes" as const, icon: "infrastructure" as const, label: zh ? "基础设施" : "Infrastructure", detail: zh ? "节点、区域、网络与存储" : "Nodes, regions, networking and storage", children: [
      { href: "/fleet", label: zh ? "节点" : "Nodes", detail: zh ? "节点资源、调度状态与加入新节点" : "Node resources, scheduling and joining", exact: true, also: ["/fleet/join", "/fleet/nodes", "/terminal/node"] },
      { href: "/fleet/regions", label: zh ? "区域" : "Regions", detail: zh ? "调度区域与出口策略" : "Scheduling regions and egress" },
      { href: "/fleet/network", label: zh ? "网络" : "Network", detail: zh ? "入口路径与节点拓扑" : "Ingress paths and topology" },
      { href: "/fleet/domains", label: zh ? "域名" : "Domains", detail: zh ? "DNS 域名与服务商凭据" : "DNS zones and provider keys" },
      { href: "/storage", label: zh ? "存储" : "Storage", detail: zh ? "存储卷、容量与回收" : "Volumes, capacity and cleanup" },
    ] }] : []),
  ];

  const settingsChildren: NavChild[] = [
    ...(canSecretsAccess ? [{ href: "/settings/secrets", label: zh ? "密钥" : "Secrets", detail: zh ? "管理控制面密钥" : "Manage control-plane secrets" }] : []),
    ...(canSettingsWrite ? [
      { href: "/settings/registries", label: zh ? "镜像仓库凭据" : "Registry credentials", detail: zh ? "私有镜像拉取凭据" : "Private image pull credentials" },
      { href: "/settings/git", label: zh ? "Git 凭据" : "Git credentials", detail: zh ? "代码仓库访问凭据" : "Source control credentials" },
    ] : []),
    { href: "/settings/security", label: zh ? "安全与访问" : "Security & access", detail: zh ? "Passkey、成员角色与 API Token" : "Passkeys, members, roles and API tokens" },
    ...(canMaintenanceWrite ? [{ href: "/settings/maintenance", label: zh ? "系统维护" : "Maintenance", detail: zh ? "升级控制面与节点、检查路由" : "Upgrades and route checks" }] : []),
  ];

  const platformItems: NavItem[] = [
    ...(canClusterRead || canAddonsWrite ? [{ id: "addons" as const, icon: "addons" as const, label: zh ? "插件中心" : "Addons", detail: zh ? "安装、配置与统一单点登录扩展插件" : "Install, configure and sign in to extensions" }] : []),
    ...(settingsChildren.length ? [{ id: "credentials" as const, icon: "settings" as const, label: zh ? "设置" : "Settings", detail: zh ? "凭据、访问控制与控制面维护" : "Credentials, access control and maintenance", children: settingsChildren }] : []),
    ...(canSettingsWrite ? [{ id: "setup" as const, icon: "setup" as const, label: zh ? "首次安装" : "First install", detail: zh ? "配置依赖并验证集群" : "Configure dependencies and verify the cluster" }] : []),
  ];

  return [
    { key: "workspace", label: zh ? "工作空间" : "Workspace", items: workspaceItems },
    { key: "platform", label: zh ? "平台管理" : "Platform", items: platformItems },
  ].filter((group) => group.items.length > 0);
}
