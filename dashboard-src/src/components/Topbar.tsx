import { useMemo } from "react";
import { nodePath, parseObjectRoute } from "../objectRoutes";
import { parseApplicationPath, applicationPath } from "./applicationRoutes";
import { ArrowLeft, ArrowRight, Bell, BookOpen, Check, CheckCircle2, CircleAlert, Contrast, Info, Languages, LogOut, Monitor, Moon, Sun, TriangleAlert, UserCircle, X } from "@/components/icons";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Breadcrumb, BreadcrumbList, BreadcrumbItem, BreadcrumbLink, BreadcrumbPage, BreadcrumbSeparator } from "@/components/ui/breadcrumb";
import { DropdownMenu, DropdownMenuContent, DropdownMenuGroup, DropdownMenuItem, DropdownMenuLabel, DropdownMenuSeparator, DropdownMenuTrigger } from "@/components/ui/dropdown-menu";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { cn } from "@/lib/utils";
import { activeNavChild, buildNavGroups, navWorkspace } from "../navItems";
import { principalLabel, resolvePrincipal, roleBadgeVariant, roleLabel, type Principal } from "../lib/rbac";
import { ROUTE_BY_PAGE } from "../routes";
import { useRouter, spaLink } from "../router";
import type { DashboardViewModel, NavPage } from "../dashboardViewModel";
import { SidebarTrigger } from "@/components/ui/sidebar";
import { issueKey, useDismissedIssues } from "../useDismissedIssues";
import { groupOverviewIssues } from "../pages/overviewModel";
import type { ThemeMode } from "../useTheme";
import { t } from "../i18n";
import type { Lang, SyncStatus } from "../types";

const DOCS_BASE = "https://liutianjie.github.io/luma/docs/";

type Props = {
  vm: DashboardViewModel;
  clusterId: string;
  principal?: Principal | null;
  activeNavPage: NavPage | null;
  lang: Lang;
  lastUpdated: Date | null;
  syncStatus: SyncStatus;
  themeMode: ThemeMode;
  onThemeModeChange: (mode: ThemeMode) => void;
  onLangChange: (lang: Lang) => void;
  onSignOut: () => void;
};

export function Topbar({
  vm,
  clusterId,
  principal,
  activeNavPage,
  lang,
  lastUpdated,
  syncStatus,
  themeMode,
  onThemeModeChange,
  onLangChange,
  onSignOut,
}: Props) {
  const zh = lang === "zh";
  const resolvedPrincipal = resolvePrincipal(principal);
  const { path, navigate } = useRouter();
  const applicationRoute = parseApplicationPath(path);
  // Node and service detail pages name the object as the last crumb.
  const objectRoute = parseObjectRoute(path);
  const objectName = objectRoute?.kind === "node" || objectRoute?.kind === "service" ? objectRoute.name : "";
  const item = activeNavPage ? buildNavGroups(lang, vm, resolvedPrincipal).flatMap(group => group.items).find(entry => entry.id === navWorkspace(activeNavPage)) : undefined;
  const child = activeNavChild(item, path);
  // Task pages without a sidebar entry still name themselves under their owning workspace.
  const pageTitle = activeNavPage === "deploy" ? (zh ? "创建应用" : "Create application")
    : activeNavPage === "builder" ? (zh ? "从 Git 构建" : "Build from Git") : "";
  const leaf = child?.label || pageTitle;
  const title = leaf || item?.label || (activeNavPage ? (zh ? "控制台" : "Console") : (zh ? "页面不存在" : "Page not found"));
  const timeFormatter = new Intl.DateTimeFormat(zh ? "zh-CN" : "en-US", { hour: "2-digit", minute: "2-digit", second: "2-digit" });
  // Pages that load their own data have no snapshot time; say nothing rather than a bare "Updated".
  const statusText = syncStatus === "updated"
    ? lastUpdated ? `${t(lang, "updated")} ${timeFormatter.format(lastUpdated)}` : ""
    : t(lang, syncStatus);
  const statusTone = syncStatus === "updated" ? "bg-success" : syncStatus === "refreshing" ? "bg-info animate-pulse" : syncStatus === "notConnected" ? "bg-subtle-foreground" : "bg-destructive";
  const themeOptions = [
    { mode: "system" as const, icon: Monitor, label: zh ? "跟随系统" : "System" },
    { mode: "light" as const, icon: Sun, label: zh ? "浅色" : "Light" },
    { mode: "dark" as const, icon: Moon, label: zh ? "深色" : "Dark" },
  ];
  const { dismiss, clear, isDismissed } = useDismissedIssues(clusterId || "", vm.issues);
  const visibleIssues = useMemo(
    () => vm.issues.filter((entry) => !isDismissed(issueKey(entry))),
    [vm.issues, isDismissed],
  );
  const hiddenCount = vm.issues.length - visibleIssues.length;
  const issueGroups = useMemo(
    () => groupOverviewIssues(visibleIssues, vm.applications, vm.nodes, vm.services),
    [visibleIssues, vm.applications, vm.nodes, vm.services],
  );
  const hasCritical = visibleIssues.some((entry) => entry.severity === "critical");

  return (
    <header className="flex h-(--console-header-height) shrink-0 items-center gap-3 border-b border-border bg-background/90 px-4 backdrop-blur-sm md:px-6">
      <SidebarTrigger className="-ml-1 lg:hidden" aria-label={zh ? "打开导航" : "Open navigation"} />
      {path.startsWith("/create/") && <Button variant="ghost" size="sm" onClick={() => navigate("/create")} aria-label={zh ? "返回创建" : "Back to create"}><ArrowLeft data-icon="inline-start" />{zh ? "返回" : "Back"}</Button>}
      <Breadcrumb className="min-w-0" aria-label={zh ? "当前位置" : "Current location"}>
        <BreadcrumbList className="flex-nowrap text-[0.8125rem]">
          {applicationRoute.stack ? <>
            <BreadcrumbItem><BreadcrumbLink {...spaLink("/apps", navigate)}>{zh ? "应用" : "Applications"}</BreadcrumbLink></BreadcrumbItem>
            <BreadcrumbSeparator />
            <BreadcrumbItem className="min-w-0">{applicationRoute.service ? <BreadcrumbLink {...spaLink(applicationPath(applicationRoute.stack), navigate)} className="truncate" title={applicationRoute.stack}>{applicationRoute.stack}</BreadcrumbLink> : <BreadcrumbPage className="truncate font-medium" title={applicationRoute.stack}>{applicationRoute.stack}</BreadcrumbPage>}</BreadcrumbItem>
            {applicationRoute.service && <><BreadcrumbSeparator /><BreadcrumbItem className="min-w-0"><BreadcrumbPage className="truncate font-medium" title={applicationRoute.service}>{applicationRoute.service}</BreadcrumbPage></BreadcrumbItem></>}
          </> : <>
            {(leaf || objectName) && item ? <><BreadcrumbItem className="hidden sm:inline-flex"><BreadcrumbLink {...spaLink(ROUTE_BY_PAGE[item.id], navigate)}>{item.label}</BreadcrumbLink></BreadcrumbItem><BreadcrumbSeparator className="hidden sm:block" /></> : null}
            {objectName ? <>
              {child ? <><BreadcrumbItem><BreadcrumbLink {...spaLink(child.href, navigate)}>{child.label}</BreadcrumbLink></BreadcrumbItem><BreadcrumbSeparator /></> : null}
              <BreadcrumbItem className="min-w-0"><BreadcrumbPage className="truncate font-medium" title={objectName}>{objectName}</BreadcrumbPage></BreadcrumbItem>
            </> : <BreadcrumbItem><BreadcrumbPage className="font-medium">{title}</BreadcrumbPage></BreadcrumbItem>}
          </>}
        </BreadcrumbList>
      </Breadcrumb>

      <div className="ml-auto flex items-center gap-1">
        {statusText ? (
          <span className="mr-2 hidden items-center gap-1.5 text-xs text-muted-foreground tabular-nums sm:inline-flex" role="status" title={statusText}>
            <span className={cn("size-1.5 rounded-full", statusTone)} aria-hidden="true" />
            {statusText}
          </span>
        ) : null}
        <Popover>
          <PopoverTrigger
            render={
              <Button
                variant="ghost"
                size="icon-sm"
                className="relative"
                aria-label={zh ? "通知与诊断中心" : "Notifications and diagnostics"}
              />
            }
          >
            <Bell className="size-4" />
            {visibleIssues.length > 0 ? (
              <span
                className={cn(
                  "absolute top-1 right-1 flex size-2 rounded-full ring-2 ring-background",
                  hasCritical ? "bg-destructive" : "bg-warning",
                )}
                aria-hidden="true"
              />
            ) : null}
          </PopoverTrigger>
          <PopoverContent align="end" sideOffset={6} className="w-80 p-0 sm:w-96">
            <div className="flex items-center justify-between gap-2 border-b border-border px-3.5 py-2.5">
              <div className="flex items-center gap-2">
                <span className="text-xs font-semibold text-foreground">{zh ? "通知中心" : "Notifications"}</span>
                {visibleIssues.length > 0 ? (
                  <Badge variant={hasCritical ? "destructive" : "warning"} className="h-4.5 px-1.5 text-[0.6875rem] tabular-nums">
                    {visibleIssues.length}
                  </Badge>
                ) : null}
              </div>
              {hiddenCount > 0 ? (
                <Button variant="ghost" size="xs" onClick={clear}>
                  {zh ? `恢复隐藏 (${hiddenCount})` : `Restore (${hiddenCount})`}
                </Button>
              ) : null}
            </div>
            {issueGroups.length > 0 ? (
              <ul className="max-h-80 divide-y divide-border overflow-y-auto">
                {issueGroups.map((group) => (
                  <li key={group.key} className="flex flex-col gap-1.5 px-3.5 py-2.5">
                    <div className="flex items-center justify-between gap-2">
                      <span className="truncate font-mono text-xs font-medium text-foreground">{group.target}</span>
                      {group.node || group.app ? (
                        <Button
                          variant="ghost"
                          size="xs"
                          onClick={() =>
                            navigate(
                              group.node
                                ? nodePath(group.node.name || "")
                                : applicationPath(group.app!.stack),
                            )
                          }
                        >
                          {zh ? "查看" : "Open"}
                          <ArrowRight className="ml-0.5 size-3" aria-hidden="true" />
                        </Button>
                      ) : null}
                    </div>
                    {group.issues.map((issue, idx) => (
                      <div key={`${issueKey(issue)}:${idx}`} className="flex items-start gap-2 text-xs">
                        {issue.severity === "critical" ? (
                          <CircleAlert className="mt-0.5 size-3.5 shrink-0 text-destructive" aria-hidden="true" />
                        ) : issue.severity === "warning" ? (
                          <TriangleAlert className="mt-0.5 size-3.5 shrink-0 text-warning" aria-hidden="true" />
                        ) : (
                          <Info className="mt-0.5 size-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
                        )}
                        <span className="min-w-0 flex-1 wrap-anywhere text-muted-foreground">
                          {issue.message || (zh ? "未提供诊断信息" : "No diagnostic message")}
                        </span>
                        <Button
                          variant="ghost"
                          size="icon-xs"
                          className="shrink-0 text-muted-foreground"
                          aria-label={zh ? "隐藏 1 小时" : "Dismiss for 1 hour"}
                          onClick={() => dismiss(issueKey(issue))}
                        >
                          <X className="size-3" />
                        </Button>
                      </div>
                    ))}
                  </li>
                ))}
              </ul>
            ) : (
              <div className="flex flex-col items-center justify-center gap-1.5 px-4 py-8 text-center">
                <CheckCircle2 className="size-5 text-emerald-600 dark:text-emerald-400" aria-hidden="true" />
                <p className="text-xs font-medium text-foreground">{zh ? "当前无待处理诊断" : "All clear"}</p>
                <p className="text-[0.75rem] text-muted-foreground">
                  {zh ? "集群运行正常，发现异常时会在此处与总览顶部通知。" : "No active cluster diagnostics right now."}
                </p>
              </div>
            )}
          </PopoverContent>
        </Popover>
        <Tooltip>
          <TooltipTrigger render={<Button variant="ghost" size="icon-sm" nativeButton={false} render={<a href={`${DOCS_BASE}${zh ? "dashboard-guide.zh-CN.html" : "dashboard-guide.html"}`} target="_blank" rel="noreferrer" />} aria-label={zh ? "控制台文档（新窗口）" : "Console docs (new window)"} />}>
            <BookOpen />
          </TooltipTrigger>
          <TooltipContent>{zh ? "文档" : "Docs"}</TooltipContent>
        </Tooltip>
        <DropdownMenu>
          <DropdownMenuTrigger render={<Button variant="ghost" size="icon-sm" aria-label={zh ? "账户与偏好" : "Account and preferences"} />}>
            <UserCircle className="size-[18px]" />
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end" sideOffset={6} className="w-60">
            <DropdownMenuGroup>
              <DropdownMenuLabel className="flex flex-col gap-1 py-2">
                <div className="flex items-center justify-between gap-2">
                  <span className="truncate text-[0.8125rem] font-medium text-foreground">{principalLabel(resolvedPrincipal, lang)}</span>
                  <Badge variant={roleBadgeVariant(resolvedPrincipal.role)} className="h-4.5 px-1.5 text-[0.625rem]">
                    {roleLabel(resolvedPrincipal.role, lang)}
                  </Badge>
                </div>
                <span className="truncate font-mono text-[0.6875rem] font-normal text-muted-foreground" translate="no">
                  @{resolvedPrincipal.username}{clusterId ? ` · ${clusterId}` : ""}
                </span>
              </DropdownMenuLabel>
            </DropdownMenuGroup>
            <DropdownMenuSeparator />
            <DropdownMenuGroup>
              <DropdownMenuLabel className="flex items-center gap-2"><Contrast className="size-3.5" />{zh ? "外观" : "Appearance"}</DropdownMenuLabel>
              <div className="grid grid-cols-3 gap-1 px-1.5 pb-1.5" role="radiogroup" aria-label={zh ? "外观" : "Appearance"}>
                {themeOptions.map(({ mode, icon: Icon, label }) => (
                  <button
                    key={mode}
                    type="button"
                    role="radio"
                    aria-checked={themeMode === mode}
                    onClick={() => onThemeModeChange(mode)}
                    className={cn("flex h-14 flex-col items-center justify-center gap-1 rounded-md text-[0.6875rem] text-muted-foreground ring-1 ring-border outline-none transition-colors hover:bg-accent hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring", themeMode === mode && "bg-accent text-foreground ring-foreground/30")}
                  >
                    <Icon className="size-4" />
                    {label}
                  </button>
                ))}
              </div>
            </DropdownMenuGroup>
            <DropdownMenuSeparator />
            <DropdownMenuGroup>
              <DropdownMenuLabel className="flex items-center gap-2"><Languages className="size-3.5" />{zh ? "语言" : "Language"}</DropdownMenuLabel>
              {([["zh", "简体中文"], ["en", "English"]] as const).map(([value, label]) => (
                <DropdownMenuItem key={value} onClick={() => onLangChange(value)} aria-checked={lang === value} role="menuitemradio">
                  {label}
                  {lang === value ? <Check className="ml-auto size-3.5" /> : null}
                </DropdownMenuItem>
              ))}
            </DropdownMenuGroup>
            <DropdownMenuSeparator />
            <DropdownMenuItem onClick={onSignOut}>
              <LogOut />
              {t(lang, "signOut")}
            </DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenu>
      </div>
    </header>
  );
}
