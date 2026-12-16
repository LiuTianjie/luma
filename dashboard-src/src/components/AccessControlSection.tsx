import { useCallback, useEffect, useMemo, useState, type FormEvent } from "react";
import {
  AlertCircle,
  Check,
  Copy,
  KeyRound,
  Link2,
  Pencil,
  Plus,
  RefreshCw,
  ShieldCheck,
  UserCircle,
} from "@/components/icons";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardAction, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Empty, EmptyContent, EmptyDescription, EmptyHeader, EmptyMedia, EmptyTitle } from "@/components/ui/empty";
import { Field, FieldDescription, FieldGroup, FieldLabel } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import { Select, SelectContent, SelectGroup, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import { Spinner } from "@/components/ui/spinner";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { ApiError } from "../apiClient";
import { useConfirm } from "./ConfirmDialog";
import { CodeCell, PrimaryCell } from "./primitives";
import { formatDateTime } from "../format";
import {
  assignableRoles,
  formatAppScopes,
  hasAnyPermission,
  hasPermission,
  parseAppScopes,
  roleBadgeVariant,
  roleDescription,
  roleLabel,
  type Role,
} from "../lib/rbac";
import { usePrincipal } from "../lib/rbacContext";
import {
  createRbacToken,
  createRbacUser,
  disableRbacUser,
  enableRbacUser,
  inviteRbacUser,
  listRbacTokens,
  listRbacUsers,
  revokeRbacToken,
  updateRbacUser,
  type RbacApiToken,
  type RbacInviteEnrollment,
  type RbacTokenKind,
  type RbacUser,
} from "../rbacApi";
import type { Lang } from "../types";

export type AccessControlView = "all" | "members" | "tokens";

type AccessState = {
  users: RbacUser[];
  tokens: RbacApiToken[];
  loading: boolean;
  unsupported: boolean;
  error: string;
};

type MemberFormState = {
  mode: "create" | "edit";
  id?: string;
  builtin?: boolean;
  username: string;
  displayName: string;
  email: string;
  role: Role;
  appScopes: string;
};

type TokenFormState = {
  name: string;
  userId: string;
  kind: RbacTokenKind;
  role: Role;
  appScopes: string;
  expiresInDays: string;
};

const EXPIRY_OPTIONS = [
  { value: "7", zh: "7 天", en: "7 days" },
  { value: "30", zh: "30 天", en: "30 days" },
  { value: "90", zh: "90 天", en: "90 days" },
  { value: "365", zh: "365 天", en: "365 days" },
  { value: "never", zh: "永不过期", en: "Never expires" },
] as const;

const isUnauthorizedError = (error: unknown) =>
  (error instanceof ApiError && error.status === 401)
  || /unauthorized|bearer token/i.test(error instanceof Error ? error.message : String(error));

const isNotFoundError = (error: unknown) =>
  (error instanceof ApiError && error.status === 404)
  || /HTTP 404|not found/i.test(error instanceof Error ? error.message : String(error));

function tokenStatusBadge(status: RbacApiToken["status"], zh: boolean) {
  if (status === "active") return <Badge appearance="dot" variant="success">{zh ? "有效" : "Active"}</Badge>;
  if (status === "expired") return <Badge appearance="dot" variant="warning">{zh ? "已过期" : "Expired"}</Badge>;
  return <Badge appearance="dot" variant="destructive">{zh ? "已吊销" : "Revoked"}</Badge>;
}

export function AccessControlSection({
  lang,
  token,
  view = "all",
  onUnauthorized,
}: {
  lang: Lang;
  token: string;
  view?: AccessControlView;
  onUnauthorized?: () => void;
}) {
  const zh = lang === "zh";
  const principal = usePrincipal();
  const { confirm, element: confirmElement } = useConfirm(lang);

  const canReadRbac = hasAnyPermission(principal, ["rbac:read", "rbac:write"]);
  const canWriteRbac = hasPermission(principal, "rbac:write");
  const canManageTokens = hasAnyPermission(principal, ["rbac:read", "rbac:write", "tokens:self"]);
  const canCreateTokens = hasAnyPermission(principal, ["rbac:write", "tokens:self"]);

  const showMembers = (view === "all" || view === "members") && canReadRbac;
  const showTokens = (view === "all" || view === "tokens") && canManageTokens;

  const allowedRoles = useMemo(() => assignableRoles(principal), [principal]);
  const defaultNewRole: Role = allowedRoles.includes("deployer")
    ? "deployer"
    : (allowedRoles[0] || "viewer");

  const [state, setState] = useState<AccessState>({
    users: [],
    tokens: [],
    loading: true,
    unsupported: false,
    error: "",
  });
  const [busy, setBusy] = useState("");
  const [notice, setNotice] = useState("");
  const [actionError, setActionError] = useState("");

  // Dialog states
  const [memberForm, setMemberForm] = useState<MemberFormState | null>(null);
  const [memberSubmitError, setMemberSubmitError] = useState("");
  const [inviteResult, setInviteResult] = useState<RbacInviteEnrollment | null>(null);
  const [inviteCopied, setInviteCopied] = useState(false);

  const [tokenForm, setTokenForm] = useState<TokenFormState | null>(null);
  const [tokenSubmitError, setTokenSubmitError] = useState("");
  const [createdToken, setCreatedToken] = useState<{ token: string; record: RbacApiToken } | null>(null);
  const [tokenCopied, setTokenCopied] = useState(false);

  const refresh = useCallback(async (signal?: AbortSignal) => {
    if (!showMembers && !showTokens) {
      setState({ users: [], tokens: [], loading: false, unsupported: false, error: "" });
      return;
    }
    setState((current) => ({ ...current, loading: true, error: "" }));
    try {
      const [usersResult, tokensResult] = await Promise.all([
        canReadRbac ? listRbacUsers(token, signal) : Promise.resolve({ users: [] as RbacUser[] }),
        showTokens ? listRbacTokens(token, signal) : Promise.resolve({ tokens: [] as RbacApiToken[] }),
      ]);
      if (signal?.aborted) return;
      setState({
        users: usersResult.users || [],
        tokens: tokensResult.tokens || [],
        loading: false,
        unsupported: false,
        error: "",
      });
    } catch (error) {
      if (signal?.aborted) return;
      if (isUnauthorizedError(error)) {
        onUnauthorized?.();
        return;
      }
      if (isNotFoundError(error)) {
        setState({ users: [], tokens: [], loading: false, unsupported: true, error: "" });
        return;
      }
      setState((current) => ({
        ...current,
        loading: false,
        unsupported: false,
        error: error instanceof Error ? error.message : String(error),
      }));
    }
  }, [token, showMembers, showTokens, canReadRbac, onUnauthorized]);

  useEffect(() => {
    const controller = new AbortController();
    void refresh(controller.signal);
    return () => controller.abort();
  }, [refresh]);

  useEffect(() => {
    const onRefresh = () => void refresh();
    window.addEventListener("luma:refresh", onRefresh);
    return () => window.removeEventListener("luma:refresh", onRefresh);
  }, [refresh]);

  const copyText = async (value: string, onSuccess: () => void) => {
    try {
      await navigator.clipboard.writeText(value);
      onSuccess();
    } catch {
      setActionError(zh ? "无法访问剪贴板，请手动复制。" : "Clipboard unavailable; copy the value manually.");
    }
  };

  const openCreateMember = () => {
    setMemberSubmitError("");
    setMemberForm({
      mode: "create",
      username: "",
      displayName: "",
      email: "",
      role: defaultNewRole,
      appScopes: "*",
    });
  };

  const openEditMember = (user: RbacUser) => {
    setMemberSubmitError("");
    setMemberForm({
      mode: "edit",
      id: user.id,
      builtin: user.builtin,
      username: user.username,
      displayName: user.displayName || "",
      email: user.email || "",
      role: user.role,
      appScopes: (user.appScopes || ["*"]).join(", "),
    });
  };

  const submitMember = async (event: FormEvent) => {
    event.preventDefault();
    if (!memberForm || busy) return;
    const scopes = parseAppScopes(memberForm.appScopes);
    setBusy("member-submit");
    setMemberSubmitError("");
    setNotice("");
    setActionError("");
    try {
      if (memberForm.mode === "create") {
        const username = memberForm.username.trim();
        if (!username) {
          setMemberSubmitError(zh ? "请输入用户名。" : "Enter a username.");
          return;
        }
        const created = await createRbacUser(token, {
          username,
          displayName: memberForm.displayName.trim() || undefined,
          email: memberForm.email.trim() || undefined,
          role: memberForm.role,
          appScopes: scopes,
        });
        setMemberForm(null);
        setNotice(
          zh
            ? `已创建成员 @${created.user.username}（${roleLabel(created.user.role, lang)}）。现在可以为他生成 Passkey 邀请链接。`
            : `Created member @${created.user.username} (${roleLabel(created.user.role, lang)}). You can now generate a passkey invite link.`,
        );
      } else if (memberForm.id) {
        const updated = await updateRbacUser(token, memberForm.id, {
          displayName: memberForm.displayName.trim(),
          email: memberForm.email.trim(),
          ...(memberForm.builtin ? {} : { role: memberForm.role, appScopes: scopes }),
        });
        setMemberForm(null);
        setNotice(
          zh
            ? `已更新成员 @${updated.user.username} 的角色与范围。`
            : `Updated role and scopes for @${updated.user.username}.`,
        );
      }
      await refresh();
    } catch (error) {
      if (isUnauthorizedError(error)) onUnauthorized?.();
      else setMemberSubmitError(error instanceof Error ? error.message : String(error));
    } finally {
      setBusy("");
    }
  };

  const generateInvite = async (user: RbacUser) => {
    setBusy(`invite-${user.id}`);
    setNotice("");
    setActionError("");
    setInviteCopied(false);
    try {
      const result = await inviteRbacUser(token, user.id, {});
      setInviteResult(result.enrollment);
    } catch (error) {
      if (isUnauthorizedError(error)) onUnauthorized?.();
      else setActionError(error instanceof Error ? error.message : String(error));
    } finally {
      setBusy("");
    }
  };

  const toggleUserStatus = async (user: RbacUser) => {
    if (user.status === "active") {
      const ok = await confirm({
        title: zh ? `停用成员 @${user.username}？` : `Disable member @${user.username}?`,
        body: (
          <p>
            {zh
              ? "停用后将立即吊销该成员的全部浏览器会话与插件单点登录会话，其 API Token 也将无法继续访问。"
              : "Disabling immediately ends all browser and addon SSO sessions for this member and blocks their API tokens."}
          </p>
        ),
        confirmLabel: zh ? "停用" : "Disable",
        tone: "danger",
      });
      if (!ok) return;
    }
    setBusy(`status-${user.id}`);
    setNotice("");
    setActionError("");
    try {
      if (user.status === "active") {
        await disableRbacUser(token, user.id);
        setNotice(zh ? `已停用成员 @${user.username}。` : `Disabled @${user.username}.`);
      } else {
        await enableRbacUser(token, user.id);
        setNotice(zh ? `已重新启用成员 @${user.username}。` : `Re-enabled @${user.username}.`);
      }
      await refresh();
    } catch (error) {
      if (isUnauthorizedError(error)) onUnauthorized?.();
      else setActionError(error instanceof Error ? error.message : String(error));
    } finally {
      setBusy("");
    }
  };

  const openCreateToken = () => {
    setTokenSubmitError("");
    setTokenCopied(false);
    setTokenForm({
      name: "",
      userId: principal.id,
      kind: "user",
      role: canWriteRbac ? defaultNewRole : principal.role,
      appScopes: (principal.appScopes?.length ? principal.appScopes : ["*"]).join(", "),
      expiresInDays: "90",
    });
  };

  const submitToken = async (event: FormEvent) => {
    event.preventDefault();
    if (!tokenForm || busy) return;
    const name = tokenForm.name.trim();
    if (!name) {
      setTokenSubmitError(zh ? "请输入 Token 名称。" : "Enter a token name.");
      return;
    }
    const scopes = tokenForm.appScopes.trim()
      ? parseAppScopes(tokenForm.appScopes)
      : (canWriteRbac ? ["*"] : (principal.appScopes.length ? principal.appScopes : ["*"]));
    const expiresInDays = tokenForm.expiresInDays === "never" ? null : Number(tokenForm.expiresInDays);
    setBusy("token-submit");
    setTokenSubmitError("");
    setNotice("");
    setActionError("");
    try {
      const created = await createRbacToken(token, {
        name,
        ...(canWriteRbac && tokenForm.userId ? { userId: tokenForm.userId } : {}),
        ...(canWriteRbac ? { kind: tokenForm.kind } : { kind: "user" }),
        role: tokenForm.role,
        appScopes: scopes,
        ...(expiresInDays !== null && Number.isFinite(expiresInDays) ? { expiresInDays } : {}),
      });
      setTokenForm(null);
      setCreatedToken(created);
      setTokenCopied(false);
      await refresh();
    } catch (error) {
      if (isUnauthorizedError(error)) onUnauthorized?.();
      else setTokenSubmitError(error instanceof Error ? error.message : String(error));
    } finally {
      setBusy("");
    }
  };

  const handleRevokeToken = async (item: RbacApiToken) => {
    const ok = await confirm({
      title: zh ? `吊销 API Token「${item.name}」？` : `Revoke API token “${item.name}”?`,
      body: (
        <p>
          {zh
            ? `前缀 ${item.tokenPrefix} 将立即失效，使用该 Token 的 CLI、CI 或插件将收到 401 错误。此操作不可撤销。`
            : `Prefix ${item.tokenPrefix} will stop working immediately. Any CLI, CI job, or addon using it will receive HTTP 401. This cannot be undone.`}
        </p>
      ),
      confirmLabel: zh ? "吊销" : "Revoke",
      tone: "danger",
    });
    if (!ok) return;
    setBusy(`revoke-${item.id}`);
    setNotice("");
    setActionError("");
    try {
      await revokeRbacToken(token, item.id);
      setNotice(zh ? `已吊销 Token：${item.name}` : `Revoked token: ${item.name}`);
      await refresh();
    } catch (error) {
      if (isUnauthorizedError(error)) onUnauthorized?.();
      else setActionError(error instanceof Error ? error.message : String(error));
    } finally {
      setBusy("");
    }
  };

  if (!showMembers && !showTokens) return null;

  if (state.unsupported) {
    return (
      <Alert>
        <ShieldCheck />
        <AlertTitle>{zh ? "访问控制（RBAC）尚未启用" : "Access control (RBAC) unavailable"}</AlertTitle>
        <AlertDescription>
          {zh
            ? "当前 Control 服务端尚未提供 /v1/rbac 接口。升级 Luma Control 后即可在此管理成员、角色、Passkey 邀请与最小权限 API Token。"
            : "This Control server does not expose /v1/rbac endpoints yet. Upgrade Luma Control to manage members, roles, passkey invites, and scoped API tokens."}
        </AlertDescription>
      </Alert>
    );
  }

  const roleItems = allowedRoles.map((role) => ({
    value: role,
    label: roleLabel(role, lang),
  }));

  const tokenOwnerItems = state.users.length
    ? state.users
      .filter((u) => u.status === "active")
      .map((u) => ({ value: u.id, label: `${u.displayName || u.username} (@${u.username})` }))
    : [{ value: principal.id, label: `${principal.displayName || principal.username} (@${principal.username})` }];

  const expiryItems = EXPIRY_OPTIONS.map((opt) => ({
    value: opt.value,
    label: zh ? opt.zh : opt.en,
  }));

  const kindItems = [
    { value: "user", label: zh ? "个人 Token（CLI / 开发者）" : "Personal token (CLI / developer)" },
    { value: "service", label: zh ? "服务 Token（CI / 自动化 / 插件）" : "Service token (CI / automation / addon)" },
  ];

  const initialLoading = state.loading && !state.users.length && !state.tokens.length;

  return (
    <div className="access-control-workspace flex min-w-0 flex-col gap-6">
      {confirmElement}

      {notice ? (
        <Alert role="status">
          <ShieldCheck />
          <AlertTitle>{zh ? "操作完成" : "Completed"}</AlertTitle>
          <AlertDescription>{notice}</AlertDescription>
        </Alert>
      ) : null}
      {actionError ? (
        <Alert variant="destructive">
          <AlertCircle />
          <AlertTitle>{zh ? "操作失败" : "Operation failed"}</AlertTitle>
          <AlertDescription className="wrap-anywhere">{actionError}</AlertDescription>
        </Alert>
      ) : null}
      {state.error ? (
        <Alert variant="destructive">
          <AlertCircle />
          <AlertTitle>{zh ? "读取失败" : "Load failed"}</AlertTitle>
          <AlertDescription className="wrap-anywhere">{state.error}</AlertDescription>
        </Alert>
      ) : null}

      {showMembers ? (
        <Card>
          <CardHeader>
            <CardTitle role="heading" aria-level={2}>{zh ? "成员与角色" : "Members & roles"}</CardTitle>
            <CardDescription>
              {zh
                ? "按角色和应用范围（* 或前缀通配如 bidai-*）分配权限。成员通过一次性 Passkey 邀请链接完成设备绑定。"
                : "Assign built-in roles and app scopes (* or globs like bidai-*). Members onboard with a one-time passkey invite link."}
            </CardDescription>
            <CardAction className="flex flex-wrap items-center gap-2">
              <Button variant="outline" size="sm" disabled={state.loading} onClick={() => void refresh()}>
                <RefreshCw data-icon="inline-start" />
                {zh ? "刷新" : "Refresh"}
              </Button>
              {canWriteRbac ? (
                <Button size="sm" disabled={Boolean(busy)} onClick={openCreateMember}>
                  <Plus data-icon="inline-start" />
                  {zh ? "添加成员" : "Add member"}
                </Button>
              ) : null}
            </CardAction>
          </CardHeader>
          <CardContent>
            {initialLoading ? (
              <div className="flex flex-col gap-3" role="status" aria-label={zh ? "加载成员中…" : "Loading members…"}>
                <Skeleton className="h-10 w-full" />
                <Skeleton className="h-10 w-3/4" />
              </div>
            ) : !state.users.length ? (
              <Empty>
                <EmptyHeader>
                  <EmptyMedia variant="icon"><UserCircle /></EmptyMedia>
                  <EmptyTitle>{zh ? "暂无成员" : "No members yet"}</EmptyTitle>
                  <EmptyDescription>{zh ? "添加团队成员并为其分配角色与可访问的应用范围。" : "Add team members and assign their role and allowed application scopes."}</EmptyDescription>
                </EmptyHeader>
                {canWriteRbac ? (
                  <EmptyContent>
                    <Button size="sm" onClick={openCreateMember}>
                      <Plus data-icon="inline-start" />
                      {zh ? "添加成员" : "Add member"}
                    </Button>
                  </EmptyContent>
                ) : null}
              </Empty>
            ) : (
              <Table
                aria-label={zh ? "成员与角色" : "Members and roles"}
                containerProps={{ tabIndex: 0, role: "region", "aria-label": zh ? "成员列表，可横向滚动" : "Members, horizontally scrollable" }}
              >
                <TableHeader>
                  <TableRow>
                    <TableHead>{zh ? "成员" : "Member"}</TableHead>
                    <TableHead>{zh ? "角色" : "Role"}</TableHead>
                    <TableHead>{zh ? "应用范围" : "App scopes"}</TableHead>
                    <TableHead>{zh ? "凭据与会话" : "Credentials"}</TableHead>
                    <TableHead>{zh ? "状态" : "Status"}</TableHead>
                    {canWriteRbac ? <TableHead className="text-right">{zh ? "操作" : "Actions"}</TableHead> : null}
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {state.users.map((user) => {
                    const isSelf = user.id === principal.id;
                    const metaParts = [`@${user.username}`, user.email].filter(Boolean).join(" · ");
                    return (
                      <TableRow key={user.id}>
                        <TableCell>
                          <div className="flex items-center gap-2">
                            <PrimaryCell title={user.displayName || user.username} meta={metaParts} />
                            {user.builtin ? <Badge variant="outline" className="text-[0.6875rem]">{zh ? "内置" : "Built-in"}</Badge> : null}
                            {isSelf ? <Badge variant="secondary" className="text-[0.6875rem]">{zh ? "当前" : "You"}</Badge> : null}
                          </div>
                        </TableCell>
                        <TableCell>
                          <Badge variant={roleBadgeVariant(user.role)}>{roleLabel(user.role, lang)}</Badge>
                        </TableCell>
                        <TableCell className="max-w-56 whitespace-normal">
                          <span className="font-mono text-xs text-foreground">{formatAppScopes(user.appScopes, lang)}</span>
                        </TableCell>
                        <TableCell className="text-xs text-muted-foreground tabular-nums">
                          {zh
                            ? `${user.passkeyCount} Passkey · ${user.sessionCount} 会话 · ${user.tokenCount} Token`
                            : `${user.passkeyCount} passkey · ${user.sessionCount} sess · ${user.tokenCount} token`}
                        </TableCell>
                        <TableCell>
                          <Badge appearance="dot" variant={user.status === "active" ? "success" : "destructive"}>
                            {user.status === "active" ? (zh ? "正常" : "Active") : (zh ? "已停用" : "Disabled")}
                          </Badge>
                        </TableCell>
                        {canWriteRbac ? (
                          <TableCell>
                            <div className="flex justify-end gap-1.5 whitespace-nowrap">
                              <Button
                                variant="outline"
                                size="sm"
                                disabled={Boolean(busy)}
                                aria-label={zh ? `编辑 ${user.username}` : `Edit ${user.username}`}
                                onClick={() => openEditMember(user)}
                              >
                                <Pencil data-icon="inline-start" />
                                {zh ? "编辑" : "Edit"}
                              </Button>
                              {user.status === "active" ? (
                                <Button
                                  variant="outline"
                                  size="sm"
                                  disabled={Boolean(busy)}
                                  aria-label={zh ? `邀请 ${user.username} 绑定 Passkey` : `Invite ${user.username} passkey`}
                                  onClick={() => void generateInvite(user)}
                                >
                                  {busy === `invite-${user.id}` ? <Spinner aria-hidden="true" data-icon="inline-start" /> : <Link2 data-icon="inline-start" />}
                                  {zh ? "Passkey 邀请" : "Passkey invite"}
                                </Button>
                              ) : null}
                              {!user.builtin && !isSelf ? (
                                <Button
                                  variant={user.status === "active" ? "destructive" : "outline"}
                                  size="sm"
                                  disabled={Boolean(busy)}
                                  aria-label={user.status === "active" ? (zh ? `停用 ${user.username}` : `Disable ${user.username}`) : (zh ? `启用 ${user.username}` : `Enable ${user.username}`)}
                                  onClick={() => void toggleUserStatus(user)}
                                >
                                  {busy === `status-${user.id}` ? <Spinner aria-hidden="true" data-icon="inline-start" /> : null}
                                  {user.status === "active" ? (zh ? "停用" : "Disable") : (zh ? "启用" : "Enable")}
                                </Button>
                              ) : null}
                            </div>
                          </TableCell>
                        ) : null}
                      </TableRow>
                    );
                  })}
                </TableBody>
              </Table>
            )}
          </CardContent>
        </Card>
      ) : null}

      {showTokens ? (
        <Card>
          <CardHeader>
            <CardTitle role="heading" aria-level={2}>
              {canReadRbac ? (zh ? "作用域 API Token" : "Scoped API tokens") : (zh ? "我的 API Token" : "My API tokens")}
            </CardTitle>
            <CardDescription>
              {canWriteRbac
                ? (zh
                  ? "签发按角色、应用范围和有效期收敛的 ltk_ 令牌，供个人 CLI、CI/CD 流水线或插件调用，替代根管理 Token。"
                  : "Issue ltk_ tokens scoped by role, app globs, and expiration for personal CLIs, CI pipelines, or addons instead of sharing the root token.")
                : (zh
                  ? "创建属于你的个人 API Token（权限不超过你当前的角色与应用范围），用于本地 CLI 或自动化脚本。"
                  : "Create personal API tokens bounded by your current role and app scopes for local CLI or automation.")}
            </CardDescription>
            <CardAction className="flex flex-wrap items-center gap-2">
              <Button variant="outline" size="sm" disabled={state.loading} onClick={() => void refresh()}>
                <RefreshCw data-icon="inline-start" />
                {zh ? "刷新" : "Refresh"}
              </Button>
              {canCreateTokens ? (
                <Button size="sm" disabled={Boolean(busy)} onClick={openCreateToken}>
                  <Plus data-icon="inline-start" />
                  {zh ? "创建 Token" : "Create token"}
                </Button>
              ) : null}
            </CardAction>
          </CardHeader>
          <CardContent>
            {initialLoading ? (
              <div className="flex flex-col gap-3" role="status" aria-label={zh ? "加载 Token 中…" : "Loading tokens…"}>
                <Skeleton className="h-10 w-full" />
                <Skeleton className="h-10 w-3/4" />
              </div>
            ) : !state.tokens.length ? (
              <Empty>
                <EmptyHeader>
                  <EmptyMedia variant="icon"><KeyRound /></EmptyMedia>
                  <EmptyTitle>{zh ? "暂无作用域 API Token" : "No scoped API tokens yet"}</EmptyTitle>
                  <EmptyDescription>
                    {zh
                      ? "创建一个最小权限 API Token，用于 CLI 登录或 CI 自动部署。"
                      : "Create a least-privilege API token for CLI sign-in or CI deployments."}
                  </EmptyDescription>
                </EmptyHeader>
                {canCreateTokens ? (
                  <EmptyContent>
                    <Button size="sm" onClick={openCreateToken}>
                      <Plus data-icon="inline-start" />
                      {zh ? "创建 Token" : "Create token"}
                    </Button>
                  </EmptyContent>
                ) : null}
              </Empty>
            ) : (
              <Table
                aria-label={zh ? "API Token 列表" : "API tokens"}
                containerProps={{ tabIndex: 0, role: "region", "aria-label": zh ? "API Token 列表，可横向滚动" : "API tokens, horizontally scrollable" }}
              >
                <TableHeader>
                  <TableRow>
                    <TableHead>{zh ? "名称 / 前缀" : "Name / prefix"}</TableHead>
                    <TableHead>{zh ? "归属" : "Owner"}</TableHead>
                    <TableHead>{zh ? "角色" : "Role"}</TableHead>
                    <TableHead>{zh ? "应用范围" : "App scopes"}</TableHead>
                    <TableHead>{zh ? "过期时间" : "Expires"}</TableHead>
                    <TableHead>{zh ? "最近使用" : "Last used"}</TableHead>
                    <TableHead>{zh ? "状态" : "Status"}</TableHead>
                    <TableHead className="text-right">{zh ? "操作" : "Actions"}</TableHead>
                  </TableRow>
                </TableHeader>
                <TableBody>
                  {state.tokens.map((item) => {
                    const canRevoke = item.status === "active" && (canWriteRbac || item.userId === principal.id);
                    return (
                      <TableRow key={item.id}>
                        <TableCell>
                          <div className="flex flex-col gap-1">
                            <div className="flex items-center gap-1.5">
                              <span className="font-medium text-foreground">{item.name}</span>
                              <Badge variant="outline" className="text-[0.6875rem]">
                                {item.kind === "service" ? (zh ? "服务" : "Service") : (zh ? "个人" : "Personal")}
                              </Badge>
                            </div>
                            <CodeCell value={item.tokenPrefix} />
                          </div>
                        </TableCell>
                        <TableCell className="font-mono text-xs text-muted-foreground">
                          @{item.username || item.userId}
                        </TableCell>
                        <TableCell>
                          <Badge variant={roleBadgeVariant(item.role)}>{roleLabel(item.role, lang)}</Badge>
                        </TableCell>
                        <TableCell className="max-w-48 whitespace-normal font-mono text-xs">
                          {formatAppScopes(item.appScopes, lang)}
                        </TableCell>
                        <TableCell className="text-xs tabular-nums">
                          {item.expiresAt ? formatDateTime(item.expiresAt, lang) : (zh ? "永不过期" : "Never")}
                        </TableCell>
                        <TableCell className="text-xs tabular-nums">
                          {item.lastUsedAt ? formatDateTime(item.lastUsedAt, lang) : (zh ? "从未" : "Never")}
                        </TableCell>
                        <TableCell>{tokenStatusBadge(item.status, zh)}</TableCell>
                        <TableCell>
                          <div className="flex justify-end">
                            {canRevoke ? (
                              <Button
                                variant="destructive"
                                size="sm"
                                disabled={Boolean(busy)}
                                aria-label={zh ? `吊销 ${item.name}` : `Revoke ${item.name}`}
                                onClick={() => void handleRevokeToken(item)}
                              >
                                {busy === `revoke-${item.id}` ? <Spinner aria-hidden="true" data-icon="inline-start" /> : null}
                                {zh ? "吊销" : "Revoke"}
                              </Button>
                            ) : null}
                          </div>
                        </TableCell>
                      </TableRow>
                    );
                  })}
                </TableBody>
              </Table>
            )}
          </CardContent>
        </Card>
      ) : null}

      {/* Create / Edit Member Dialog */}
      <Dialog open={Boolean(memberForm)} onOpenChange={(open) => { if (!open && !busy) setMemberForm(null); }}>
        <DialogContent className="sm:max-w-lg">
          {memberForm ? (
            <form onSubmit={(event) => void submitMember(event)} className="flex flex-col gap-4">
              <DialogHeader>
                <DialogTitle>
                  {memberForm.mode === "create"
                    ? (zh ? "添加成员" : "Add member")
                    : (zh ? `编辑成员 @${memberForm.username}` : `Edit member @${memberForm.username}`)}
                </DialogTitle>
                <DialogDescription>
                  {memberForm.mode === "create"
                    ? (zh ? "成员创建后可通过 Passkey 邀请链接登录控制台，或由管理员为其签发 API Token。" : "Once created, the member can sign in via a passkey invite link or use scoped API tokens.")
                    : (zh ? "更新角色或应用范围后，下次请求立即按新权限生效。" : "Role and scope changes take effect immediately on subsequent requests.")}
                </DialogDescription>
              </DialogHeader>
              {memberSubmitError ? (
                <Alert variant="destructive">
                  <AlertCircle />
                  <AlertDescription className="wrap-anywhere">{memberSubmitError}</AlertDescription>
                </Alert>
              ) : null}
              <FieldGroup className="gap-3.5">
                {memberForm.mode === "create" ? (
                  <Field data-disabled={Boolean(busy)}>
                    <FieldLabel htmlFor="rbac-member-username">{zh ? "用户名" : "Username"}</FieldLabel>
                    <Input
                      id="rbac-member-username"
                      required
                      disabled={Boolean(busy)}
                      autoComplete="off"
                      spellCheck={false}
                      placeholder="alice"
                      value={memberForm.username}
                      onChange={(event) => setMemberForm((prev) => prev ? { ...prev, username: event.target.value } : null)}
                    />
                    <FieldDescription>{zh ? "唯一登录标识，建议使用小写字母、数字、点或连字符。" : "Unique identifier using lowercase letters, digits, dots, or hyphens."}</FieldDescription>
                  </Field>
                ) : null}
                <Field data-disabled={Boolean(busy)}>
                  <FieldLabel htmlFor="rbac-member-display-name">{zh ? "显示名称" : "Display name"}</FieldLabel>
                  <Input
                    id="rbac-member-display-name"
                    disabled={Boolean(busy)}
                    placeholder={zh ? "例如 Alice Chen" : "e.g. Alice Chen"}
                    value={memberForm.displayName}
                    onChange={(event) => setMemberForm((prev) => prev ? { ...prev, displayName: event.target.value } : null)}
                  />
                </Field>
                <Field data-disabled={Boolean(busy)}>
                  <FieldLabel htmlFor="rbac-member-email">{zh ? "邮箱（可选）" : "Email (optional)"}</FieldLabel>
                  <Input
                    id="rbac-member-email"
                    type="email"
                    disabled={Boolean(busy)}
                    placeholder="alice@example.com"
                    value={memberForm.email}
                    onChange={(event) => setMemberForm((prev) => prev ? { ...prev, email: event.target.value } : null)}
                  />
                </Field>
                <Field data-disabled={Boolean(busy) || Boolean(memberForm.builtin)}>
                  <FieldLabel htmlFor="rbac-member-role">{zh ? "角色" : "Role"}</FieldLabel>
                  <Select
                    items={roleItems}
                    value={memberForm.role}
                    disabled={Boolean(busy) || Boolean(memberForm.builtin)}
                    onValueChange={(value) => {
                      if (value) setMemberForm((prev) => prev ? { ...prev, role: value as Role } : null);
                    }}
                  >
                    <SelectTrigger id="rbac-member-role" className="w-full">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent alignItemWithTrigger={false}>
                      <SelectGroup>
                        {roleItems.map((item) => (
                          <SelectItem key={item.value} value={item.value}>{item.label}</SelectItem>
                        ))}
                      </SelectGroup>
                    </SelectContent>
                  </Select>
                  <FieldDescription>{roleDescription(memberForm.role, lang)}</FieldDescription>
                </Field>
                <Field data-disabled={Boolean(busy) || Boolean(memberForm.builtin)}>
                  <FieldLabel htmlFor="rbac-member-scopes">{zh ? "应用范围（App Scopes）" : "App scopes"}</FieldLabel>
                  <Input
                    id="rbac-member-scopes"
                    disabled={Boolean(busy) || Boolean(memberForm.builtin)}
                    spellCheck={false}
                    placeholder="*, bidai-*, demo-app"
                    value={memberForm.appScopes}
                    onChange={(event) => setMemberForm((prev) => prev ? { ...prev, appScopes: event.target.value } : null)}
                  />
                  <FieldDescription>
                    {zh
                      ? "填 * 表示全部应用，或使用逗号分隔精确名称与通配符（例如 bidai-*, tifenxia-*）。"
                      : "Use * for all apps, or comma-separated names and globs (e.g. bidai-*, tifenxia-*)."}
                  </FieldDescription>
                </Field>
              </FieldGroup>
              <DialogFooter>
                <Button type="button" variant="outline" disabled={Boolean(busy)} onClick={() => setMemberForm(null)}>
                  {zh ? "取消" : "Cancel"}
                </Button>
                <Button type="submit" disabled={Boolean(busy)}>
                  {busy === "member-submit" ? <Spinner aria-hidden="true" data-icon="inline-start" /> : null}
                  {memberForm.mode === "create" ? (zh ? "创建成员" : "Create member") : (zh ? "保存更改" : "Save changes")}
                </Button>
              </DialogFooter>
            </form>
          ) : null}
        </DialogContent>
      </Dialog>

      {/* Passkey Invite Link Dialog */}
      <Dialog open={Boolean(inviteResult)} onOpenChange={(open) => { if (!open) setInviteResult(null); }}>
        <DialogContent className="sm:max-w-lg">
          {inviteResult ? (
            <>
              <DialogHeader>
                <DialogTitle>{zh ? `Passkey 邀请链接 · @${inviteResult.username}` : `Passkey invite · @${inviteResult.username}`}</DialogTitle>
                <DialogDescription>
                  {zh
                    ? `一次性有效，截止 ${formatDateTime(inviteResult.expiresAt, lang)}。请通过安全渠道发送给该成员。`
                    : `Valid once until ${formatDateTime(inviteResult.expiresAt, lang)}. Share this link securely with the member.`}
                </DialogDescription>
              </DialogHeader>
              <div className="flex flex-col gap-3">
                <div className="rounded-lg border border-border bg-muted/50 p-3">
                  <code className="block font-mono text-xs break-all select-all">{inviteResult.url}</code>
                </div>
                <Alert>
                  <Link2 />
                  <AlertDescription>
                    {zh
                      ? "成员打开此链接后可直接绑定本机 Passkey 并登录控制台，无需共享根管理 Token。"
                      : "Opening this link lets the member register a passkey and sign in directly without sharing the root token."}
                  </AlertDescription>
                </Alert>
              </div>
              <DialogFooter>
                <Button type="button" variant="outline" onClick={() => setInviteResult(null)}>
                  {zh ? "关闭" : "Close"}
                </Button>
                <Button
                  type="button"
                  onClick={() => void copyText(inviteResult.url, () => setInviteCopied(true))}
                >
                  {inviteCopied ? <Check data-icon="inline-start" /> : <Copy data-icon="inline-start" />}
                  {inviteCopied ? (zh ? "已复制链接" : "Link copied") : (zh ? "复制邀请链接" : "Copy invite link")}
                </Button>
              </DialogFooter>
            </>
          ) : null}
        </DialogContent>
      </Dialog>

      {/* Create Scoped API Token Dialog */}
      <Dialog open={Boolean(tokenForm)} onOpenChange={(open) => { if (!open && !busy) setTokenForm(null); }}>
        <DialogContent className="sm:max-w-lg">
          {tokenForm ? (
            <form onSubmit={(event) => void submitToken(event)} className="flex flex-col gap-4">
              <DialogHeader>
                <DialogTitle>{zh ? "创建作用域 API Token" : "Create scoped API token"}</DialogTitle>
                <DialogDescription>
                  {zh
                    ? "完整明文 Token 只会在创建成功后显示一次，请及时保存到 CI Secret 或本地凭证中。"
                    : "The plaintext token is revealed only once after creation. Save it in your CI secret store or local CLI config."}
                </DialogDescription>
              </DialogHeader>
              {tokenSubmitError ? (
                <Alert variant="destructive">
                  <AlertCircle />
                  <AlertDescription className="wrap-anywhere">{tokenSubmitError}</AlertDescription>
                </Alert>
              ) : null}
              <FieldGroup className="gap-3.5">
                <Field data-disabled={Boolean(busy)}>
                  <FieldLabel htmlFor="rbac-token-name">{zh ? "Token 名称" : "Token name"}</FieldLabel>
                  <Input
                    id="rbac-token-name"
                    required
                    disabled={Boolean(busy)}
                    autoComplete="off"
                    placeholder={zh ? "例如 ci-bidai-deploy" : "e.g. ci-bidai-deploy"}
                    value={tokenForm.name}
                    onChange={(event) => setTokenForm((prev) => prev ? { ...prev, name: event.target.value } : null)}
                  />
                </Field>
                {canWriteRbac ? (
                  <>
                    <Field data-disabled={Boolean(busy)}>
                      <FieldLabel htmlFor="rbac-token-kind">{zh ? "Token 类型" : "Token kind"}</FieldLabel>
                      <Select
                        items={kindItems}
                        value={tokenForm.kind}
                        disabled={Boolean(busy)}
                        onValueChange={(value) => {
                          if (value) setTokenForm((prev) => prev ? { ...prev, kind: value as RbacTokenKind } : null);
                        }}
                      >
                        <SelectTrigger id="rbac-token-kind" className="w-full"><SelectValue /></SelectTrigger>
                        <SelectContent alignItemWithTrigger={false}>
                          <SelectGroup>
                            {kindItems.map((item) => (
                              <SelectItem key={item.value} value={item.value}>{item.label}</SelectItem>
                            ))}
                          </SelectGroup>
                        </SelectContent>
                      </Select>
                    </Field>
                    <Field data-disabled={Boolean(busy)}>
                      <FieldLabel htmlFor="rbac-token-owner">{zh ? "归属成员" : "Owner"}</FieldLabel>
                      <Select
                        items={tokenOwnerItems}
                        value={tokenForm.userId}
                        disabled={Boolean(busy)}
                        onValueChange={(value) => {
                          if (value) setTokenForm((prev) => prev ? { ...prev, userId: value } : null);
                        }}
                      >
                        <SelectTrigger id="rbac-token-owner" className="w-full"><SelectValue /></SelectTrigger>
                        <SelectContent alignItemWithTrigger={false}>
                          <SelectGroup>
                            {tokenOwnerItems.map((item) => (
                              <SelectItem key={item.value} value={item.value}>{item.label}</SelectItem>
                            ))}
                          </SelectGroup>
                        </SelectContent>
                      </Select>
                    </Field>
                  </>
                ) : null}
                <Field data-disabled={Boolean(busy)}>
                  <FieldLabel htmlFor="rbac-token-role">{zh ? "角色" : "Role"}</FieldLabel>
                  <Select
                    items={roleItems}
                    value={tokenForm.role}
                    disabled={Boolean(busy)}
                    onValueChange={(value) => {
                      if (value) setTokenForm((prev) => prev ? { ...prev, role: value as Role } : null);
                    }}
                  >
                    <SelectTrigger id="rbac-token-role" className="w-full"><SelectValue /></SelectTrigger>
                    <SelectContent alignItemWithTrigger={false}>
                      <SelectGroup>
                        {roleItems.map((item) => (
                          <SelectItem key={item.value} value={item.value}>{item.label}</SelectItem>
                        ))}
                      </SelectGroup>
                    </SelectContent>
                  </Select>
                  <FieldDescription>{roleDescription(tokenForm.role, lang)}</FieldDescription>
                </Field>
                <Field data-disabled={Boolean(busy)}>
                  <FieldLabel htmlFor="rbac-token-scopes">{zh ? "应用范围（App Scopes）" : "App scopes"}</FieldLabel>
                  <Input
                    id="rbac-token-scopes"
                    disabled={Boolean(busy)}
                    spellCheck={false}
                    placeholder="*, bidai-*"
                    value={tokenForm.appScopes}
                    onChange={(event) => setTokenForm((prev) => prev ? { ...prev, appScopes: event.target.value } : null)}
                  />
                  <FieldDescription>
                    {canWriteRbac
                      ? (zh ? "填 * 表示全部应用，或使用逗号分隔通配符（如 bidai-*）。" : "Use * for all apps or comma-separated globs (e.g. bidai-*).")
                      : (zh ? "范围必须位于你当前账号被授权的应用范围内。" : "Scopes must remain within your account's authorized app scopes.")}
                  </FieldDescription>
                </Field>
                <Field data-disabled={Boolean(busy)}>
                  <FieldLabel htmlFor="rbac-token-expiry">{zh ? "有效期" : "Expiration"}</FieldLabel>
                  <Select
                    items={expiryItems}
                    value={tokenForm.expiresInDays}
                    disabled={Boolean(busy)}
                    onValueChange={(value) => {
                      if (value) setTokenForm((prev) => prev ? { ...prev, expiresInDays: value } : null);
                    }}
                  >
                    <SelectTrigger id="rbac-token-expiry" className="w-full"><SelectValue /></SelectTrigger>
                    <SelectContent alignItemWithTrigger={false}>
                      <SelectGroup>
                        {expiryItems.map((item) => (
                          <SelectItem key={item.value} value={item.value}>{item.label}</SelectItem>
                        ))}
                      </SelectGroup>
                    </SelectContent>
                  </Select>
                </Field>
              </FieldGroup>
              <DialogFooter>
                <Button type="button" variant="outline" disabled={Boolean(busy)} onClick={() => setTokenForm(null)}>
                  {zh ? "取消" : "Cancel"}
                </Button>
                <Button type="submit" disabled={Boolean(busy) || !tokenForm.name.trim()}>
                  {busy === "token-submit" ? <Spinner aria-hidden="true" data-icon="inline-start" /> : <KeyRound data-icon="inline-start" />}
                  {zh ? "生成 Token" : "Generate token"}
                </Button>
              </DialogFooter>
            </form>
          ) : null}
        </DialogContent>
      </Dialog>

      {/* Copy-Once Token Reveal Dialog */}
      <Dialog open={Boolean(createdToken)} onOpenChange={(open) => { if (!open) setCreatedToken(null); }}>
        <DialogContent className="sm:max-w-lg">
          {createdToken ? (
            <>
              <DialogHeader>
                <DialogTitle>{zh ? `已创建 Token · ${createdToken.record.name}` : `Token created · ${createdToken.record.name}`}</DialogTitle>
                <DialogDescription>
                  {zh
                    ? "请立即复制并妥善保存。此明文 Token 仅展示这一次，关闭弹窗后无法再次查看。"
                    : "Copy and store this token now. It is shown only once and cannot be retrieved after closing."}
                </DialogDescription>
              </DialogHeader>
              <div className="flex flex-col gap-3">
                <div className="rounded-lg border border-border bg-muted/50 p-3">
                  <code className="block font-mono text-xs break-all select-all">{createdToken.token}</code>
                </div>
                <Alert variant="warning">
                  <KeyRound />
                  <AlertTitle>{zh ? "仅展示一次" : "Shown once only"}</AlertTitle>
                  <AlertDescription>
                    {zh
                      ? `角色：${roleLabel(createdToken.record.role, lang)} · 应用范围：${formatAppScopes(createdToken.record.appScopes, lang)}。如果遗失请直接吊销并重新生成。`
                      : `Role: ${roleLabel(createdToken.record.role, lang)} · Scopes: ${formatAppScopes(createdToken.record.appScopes, lang)}. If lost, revoke it and create a new one.`}
                  </AlertDescription>
                </Alert>
              </div>
              <DialogFooter>
                <Button type="button" variant="outline" onClick={() => setCreatedToken(null)}>
                  {zh ? "我已保存，关闭" : "I've saved it, close"}
                </Button>
                <Button
                  type="button"
                  onClick={() => void copyText(createdToken.token, () => setTokenCopied(true))}
                >
                  {tokenCopied ? <Check data-icon="inline-start" /> : <Copy data-icon="inline-start" />}
                  {tokenCopied ? (zh ? "已复制 Token" : "Token copied") : (zh ? "复制 Token" : "Copy token")}
                </Button>
              </DialogFooter>
            </>
          ) : null}
        </DialogContent>
      </Dialog>
    </div>
  );
}
