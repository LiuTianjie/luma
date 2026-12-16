import type { Lang } from "../types";

export type Role = "owner" | "admin" | "deployer" | "viewer";

export const ROLES: readonly Role[] = ["owner", "admin", "deployer", "viewer"] as const;

export type AtomicPermission =
  | "cluster:read"
  | "cluster:nodes:write"
  | "cluster:settings:write"
  | "cluster:security:write"
  | "cluster:maintenance:write"
  | "cluster:addons:write"
  | "app:read"
  | "app:deploy"
  | "app:operate"
  | "app:secrets:read"
  | "app:secrets:write"
  | "app:logs:read"
  | "app:shell"
  | "node:shell"
  | "observe:read"
  | "observe:write"
  | "rbac:read"
  | "rbac:write"
  | "tokens:self";

export type Permission = "*" | AtomicPermission;

export type AuthKind = "session" | "root-token" | "api-token";

export type Principal = {
  id: string;
  username: string;
  displayName: string;
  role: Role;
  appScopes: string[];
  permissions: string[];
  authKind?: AuthKind;
  tokenId?: string;
};

// Older Control builds omit `principal` from /v1/auth/session during rolling
// upgrades. Treat a signed-in session without a principal as full owner so
// existing dashboards continue working seamlessly.
export const LEGACY_OWNER_PRINCIPAL: Principal = {
  id: "usr_owner",
  username: "owner",
  displayName: "Owner",
  role: "owner",
  appScopes: ["*"],
  permissions: ["*"],
  authKind: "session",
};

const ROLE_RANK: Record<Role, number> = {
  owner: 4,
  admin: 3,
  deployer: 2,
  viewer: 1,
};

export function resolvePrincipal(principal?: Principal | null): Principal {
  if (!principal) return LEGACY_OWNER_PRINCIPAL;
  return {
    ...principal,
    appScopes: Array.isArray(principal.appScopes) ? principal.appScopes : [],
    permissions: Array.isArray(principal.permissions) ? principal.permissions : [],
  };
}

export function hasPermission(principal: Principal | null | undefined, perm: Permission | string): boolean {
  if (!perm) return false;
  const resolved = resolvePrincipal(principal);
  return resolved.permissions.includes("*") || resolved.permissions.includes(perm);
}

export function hasAnyPermission(
  principal: Principal | null | undefined,
  perms: readonly (Permission | string)[],
): boolean {
  return perms.some((perm) => hasPermission(principal, perm));
}

function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
}

export function matchAppScope(pattern: string, appName: string): boolean {
  const trimmed = pattern.trim();
  if (!trimmed) return false;
  if (trimmed === "*") return true;
  const target = appName.trim();
  if (!target) return false;
  let regexSource = "^";
  for (const ch of trimmed) {
    if (ch === "*") regexSource += ".*";
    else if (ch === "?") regexSource += ".";
    else regexSource += escapeRegExp(ch);
  }
  regexSource += "$";
  return new RegExp(regexSource).test(target);
}

export function canAccessApp(principal: Principal | null | undefined, appName: string): boolean {
  const resolved = resolvePrincipal(principal);
  if (!resolved.appScopes.length) return false;
  return resolved.appScopes.some((scope) => matchAppScope(scope, appName));
}

export function roleRank(role: string | undefined): number {
  if (!role) return 0;
  return ROLE_RANK[role as Role] ?? 0;
}

export function assignableRoles(principal: Principal | null | undefined): Role[] {
  const resolved = resolvePrincipal(principal);
  const ceiling = roleRank(resolved.role);
  return ROLES.filter((role) => roleRank(role) <= ceiling);
}

export function roleLabel(role: string | undefined, lang: Lang): string {
  const zh = lang === "zh";
  switch (role) {
    case "owner":
      return zh ? "所有者" : "Owner";
    case "admin":
      return zh ? "管理员" : "Admin";
    case "deployer":
      return zh ? "部署者" : "Deployer";
    case "viewer":
      return zh ? "只读成员" : "Viewer";
    default:
      return role || "-";
  }
}

export function roleDescription(role: string | undefined, lang: Lang): string {
  const zh = lang === "zh";
  switch (role) {
    case "owner":
      return zh ? "完全控制权限，包括成员、角色、安全策略与系统维护。" : "Full control including members, roles, sign-in policy, and maintenance.";
    case "admin":
      return zh ? "管理节点、插件、设置、可观测与全部应用（不含 RBAC 写操作）。" : "Manage nodes, addons, settings, observability, and apps (no RBAC writes).";
    case "deployer":
      return zh ? "在授权应用范围内发布、重启、回滚、读写密钥及进入容器终端。" : "Deploy, operate, edit secrets, and open app shells within allowed app scopes.";
    case "viewer":
      return zh ? "只读查看集群、可观测数据与授权范围内的应用状态和日志。" : "Read-only access to cluster status, observability, and allowed apps.";
    default:
      return "";
  }
}

export function roleBadgeVariant(role: string | undefined): "default" | "info" | "secondary" | "outline" {
  switch (role) {
    case "owner":
      return "default";
    case "admin":
      return "info";
    case "deployer":
      return "secondary";
    default:
      return "outline";
  }
}

export function parseAppScopes(raw: string): string[] {
  const scopes = raw
    .split(/[\s,]+/)
    .map((item) => item.trim())
    .filter(Boolean);
  if (!scopes.length) return ["*"];
  return [...new Set(scopes)];
}

export function formatAppScopes(scopes: readonly string[] | undefined, lang: Lang): string {
  const zh = lang === "zh";
  if (!scopes || !scopes.length) return zh ? "无应用范围" : "No apps";
  if (scopes.includes("*")) return zh ? "全部应用 (*)" : "All apps (*)";
  return scopes.join(", ");
}

export function principalLabel(principal: Principal | null | undefined, lang: Lang): string {
  const resolved = resolvePrincipal(principal);
  if (resolved.displayName && resolved.displayName.trim()) {
    if (resolved.id === "usr_owner" && resolved.displayName === "Owner" && lang === "zh") {
      return "所有者";
    }
    return resolved.displayName;
  }
  return resolved.username || (lang === "zh" ? "管理员" : "Administrator");
}
