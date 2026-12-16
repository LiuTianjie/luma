import { lazy, Suspense, useCallback, useContext, useEffect, useMemo, useRef, useState } from "react";
import { QueryClientContext, QueryClientProvider } from "@tanstack/react-query";
import { ErrorBanner } from "./components/ErrorBanner";
import type { ApplicationUpdateRequest } from "./components/ApplicationManagementPanel";
import { appToComposeDraft, serviceToDraft } from "./components/applicationModel";
import { EnrollPanel } from "./components/EnrollPanel";
import { AuthLayout } from "./components/AuthLayout";
import { LoginPanel } from "./components/LoginPanel";
import { AddonSignIn } from "./components/AddonSignIn";
import { Topbar } from "./components/Topbar";
import { AppRoutes, preloadPage } from "./AppRoutes";
import { AppSidebar } from "./Sidebar";
import { buildPaletteEntries, CommandPalette } from "./components/CommandPalette";
import { buildNavGroups } from "./navItems";
import { ArrowLeft, Info, SearchX, TriangleAlert } from "@/components/icons";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Card, CardContent } from "@/components/ui/card";
import { Empty, EmptyHeader, EmptyMedia, EmptyTitle } from "@/components/ui/empty";
import { PageHeader } from "./pages/PageHeader";
import { Button } from "@/components/ui/button";
import { SidebarInset, SidebarProvider, SidebarTrigger } from "@/components/ui/sidebar";
import { Spinner } from "@/components/ui/spinner";
import { Toaster } from "@/components/ui/toast";
import { TooltipProvider } from "@/components/ui/tooltip";
import { nodePath, servicePath, terminalPath, updatePath, parseObjectRoute } from "./objectRoutes";
import { ResourceDetailPage, serviceDetailPath } from "./pages/ResourceDetailPage";
import { fetchDeploymentConfig } from "./deploymentConfigApi";
import { useRouter } from "./router";
import { pageForPath, ROUTE_BY_PAGE } from "./routes";
import type { DeployUpdateContext } from "./pages/DeployPage";
import { PageLoading } from "./pages/PageLoading";
import { apiGet } from "./apiClient";
import type { DashboardAddonsSummary } from "./addonCapabilities";
import { createDashboardViewModel, type NavPage } from "./dashboardViewModel";
import type { TerminalSessionTarget } from "./components/TerminalDrawer";
import type { DashboardNode, DashboardService, Lang, SyncStatus } from "./types";
import { dashboardScopeForPage, dashboardQueryForRoute } from "./dashboardScope";
import { invalidateDashboardQueries, queryClient, useDashboardQueryClient } from "./queryClient";
import { useDashboardAuth } from "./useDashboardAuth";
import { useDashboardData } from "./useDashboardData";
import { useTheme } from "./useTheme";
import { canAccessApp, hasPermission } from "./lib/rbac";
import { PrincipalProvider } from "./lib/rbacContext";

const TerminalDrawer = lazy(() => import("./components/TerminalDrawer").then((module) => ({ default: module.TerminalDrawer })));

const LANG_KEY = "luma.dashboard.lang";
const SIDEBAR_KEY = "luma.dashboard.sidebar";
const EMPTY_DASHBOARD_PAYLOAD = {};

export function App() {
  const existingClient = useContext(QueryClientContext);
  if (!existingClient) {
    return (
      <QueryClientProvider client={queryClient}>
        <AppShell />
      </QueryClientProvider>
    );
  }
  return <AppShell />;
}

function AppShell() {
  const activeQueryClient = useDashboardQueryClient();
  const router = useRouter();
  const contentRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    contentRef.current?.scrollTo({ top: 0, left: 0 });
  }, [router.path]);
  const [lang, setLangState] = useState<Lang>(() => (localStorage.getItem(LANG_KEY) === "en" ? "en" : "zh"));
  const [sidebarCollapsed, setSidebarCollapsed] = useState(() => localStorage.getItem(SIDEBAR_KEY) === "collapsed");
  const [deployTemplateLanding, setDeployTemplateLanding] = useState(true);
  const [paletteOpen, setPaletteOpen] = useState(false);
  const [updateRequest, setUpdateRequest] = useState<ApplicationUpdateRequest | null>(null);
  const [updateError, setUpdateError] = useState("");
  const [updateAttempt, setUpdateAttempt] = useState(0);
  const resolvedPage = pageForPath(router.path);
  const dashboardScope = dashboardScopeForPage(resolvedPage, router.path);
  const dashboardQuery = dashboardQueryForRoute(dashboardScope, router.path, router.search);
  const auth = useDashboardAuth();
  // A one-time enrollment link renders before (and instead of) sign-in.
  const enrolling = router.path === "/enroll";
  const addonLogin = router.path === "/addon-login" || router.path === "/builder-login";
  const addonThemeParam = addonLogin ? new URLSearchParams(router.search).get("theme") : null;
  const addonThemeOverride = addonThemeParam === "light" || addonThemeParam === "dark" ? addonThemeParam : null;
  const token = enrolling ? "" : auth.token;
  const { payload, cluster, errors, syncStatus, lastUpdated, loadDashboard } = useDashboardData(dashboardScope, dashboardQuery, addonLogin ? "" : token, auth.expire);
  const { mode: themeMode, theme, setMode: setThemeMode } = useTheme(addonThemeOverride);
  const [addonsSummary, setAddonsSummary] = useState<DashboardAddonsSummary | undefined>(undefined);
  useEffect(() => {
    if (payload?.addons) setAddonsSummary(payload.addons);
  }, [payload?.addons]);
  const refreshAddonsSummary = useCallback(async () => {
    if (!token || addonLogin) return;
    try {
      const next = await apiGet<DashboardAddonsSummary>("/v1/addons/summary", token);
      if (next && typeof next === "object") setAddonsSummary(next);
    } catch {
      // Older Control servers without /v1/addons/summary keep legacy fallback behavior.
    }
  }, [token, addonLogin]);
  useEffect(() => {
    if (!token || addonLogin) {
      setAddonsSummary(undefined);
      return;
    }
    if (!addonsSummary && dashboardScope === "none") {
      void refreshAddonsSummary();
    }
  }, [token, addonLogin, addonsSummary, dashboardScope, refreshAddonsSummary]);
  const vm = useMemo(() => createDashboardViewModel(payload, addonsSummary), [payload, addonsSummary]);
  // Pages that fetch their own data return no cluster identity; keep the last one seen.
  const [clusterId, setClusterId] = useState("");
  const liveClusterId = cluster?.id || payload?.cluster?.id || "";
  useEffect(() => {
    if (liveClusterId) setClusterId(liveClusterId);
  }, [liveClusterId]);

  const objectRoute = parseObjectRoute(router.path);
  const editName = objectRoute?.kind === "update" ? objectRoute.name : "";
  const currentUpdateRequest = editName && updateRequest?.app.stack === editName ? updateRequest : null;
  const routeNode = objectRoute?.kind === "node" || objectRoute?.kind === "node-terminal" ? vm.nodes.find(node => node.name === objectRoute.name) : undefined;
  const routeService = objectRoute?.kind === "service" || objectRoute?.kind === "service-terminal" ? vm.services.find(service => (service.fullName || service.name) === objectRoute.name) : undefined;
  const terminalTarget: TerminalSessionTarget | null = objectRoute?.kind === "node-terminal" && routeNode ? { kind: "node", node: routeNode }
    : objectRoute?.kind === "service-terminal" && routeService ? { kind: "container", service: routeService, stack: new URLSearchParams(router.search).get("stack") || routeService.stack } : null;
  const refreshPage = useCallback(async () => {
    await invalidateDashboardQueries(undefined, activeQueryClient);
  }, [activeQueryClient]);
  useEffect(() => {
    if (!editName || !token || currentUpdateRequest || !payload) return;
    const app = vm.applications.find(item => item.stack === editName);
    if (!app) return;
    let active = true;
    setUpdateError("");
    void fetchDeploymentConfig({ token, name: editName }).then(deploymentConfig => {
      if (active) setUpdateRequest({ app, deploymentConfig });
    }).catch(error => { if (active) setUpdateError(error instanceof Error ? error.message : String(error)); });
    return () => { active = false; };
  }, [editName, token, currentUpdateRequest, payload, vm.applications, updateAttempt]);

  // A missing page belongs to no workspace, so nothing in the sidebar claims it.
  const activeNavPage: NavPage | null = resolvedPage === "notfound" ? null : resolvedPage;
  // These pages fetch their own data and can render while the overview payload
  // is still in flight. Keeping this gate narrow avoids making their first paint
  // wait on nodes, services, metrics, and issue history.
  const pageCanRenderWithoutDashboard = dashboardScope === "none"
    || resolvedPage === "notfound"
    || resolvedPage === "deployments"
    || resolvedPage === "credentials"
    || resolvedPage === "setup"
    // Observability has its own alerting/metrics requests. Do not make its
    // first paint wait for the large fleet snapshot; the snapshot only fills
    // optional node/app filters after it arrives.
    || resolvedPage === "observability";

  useEffect(() => {
    if (!token || resolvedPage === "notfound" || (objectRoute && objectRoute.kind !== "update")) return;
    // Start lazy code and data together, including direct links and keyboard
    // navigation. Waiting for payload before mounting AppRoutes adds a second
    // network wait to every cold page that needs a Dashboard snapshot.
    preloadPage(editName ? "deploy" : resolvedPage);
  }, [token, resolvedPage, objectRoute?.kind, editName]);

  useEffect(() => {
    document.documentElement.lang = lang === "zh" ? "zh-CN" : "en";
  }, [lang]);

  // ⌘K / Ctrl+K opens the command palette from anywhere in the console.
  useEffect(() => {
    if (!token) return;
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key.toLowerCase() === "k" && (event.metaKey || event.ctrlKey) && !event.altKey && !event.shiftKey) {
        event.preventDefault();
        setPaletteOpen((open) => !open);
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [token]);
  const paletteEntries = useMemo(
    () => paletteOpen ? buildPaletteEntries(lang, buildNavGroups(lang, vm, auth.principal), vm.applications.map(app => app.stack), vm.nodes.map(node => node.name || "").filter(Boolean), vm.addons, auth.principal) : [],
    [paletteOpen, lang, vm, auth.principal],
  );

  const setLang = (nextLang: Lang) => {
    setLangState(nextLang);
    localStorage.setItem(LANG_KEY, nextLang);
  };

  const navigate = useCallback(
    (page: NavPage, opts?: { selectApp?: string }) => {
      setUpdateRequest(null);
      if (page === "deploy") setDeployTemplateLanding(true);
      let route = ROUTE_BY_PAGE[page];
      if (opts?.selectApp) {
        route = `/apps/${encodeURIComponent(opts.selectApp)}/overview`;
      }
      router.navigate(route);
    },
    [router],
  );

  const openUpdatePage = (request: ApplicationUpdateRequest) => {
    setUpdateRequest(request);
    setDeployTemplateLanding(false);
    router.navigate(updatePath(request.app.stack));
  };

  const closeUpdatePage = () => {
    setUpdateRequest(null);
    router.navigate(editName ? `/apps/${encodeURIComponent(editName)}/config` : ROUTE_BY_PAGE.applications);
  };

  const updateContext = useMemo<DeployUpdateContext | null>(() => {
    if (!currentUpdateRequest) return null;
    const updateRequest = currentUpdateRequest;
    const { app, deploymentConfig } = updateRequest;
    if (deploymentConfig?.manifest || deploymentConfig?.composeContent) {
      const isCompose = deploymentConfig.kind === "compose" || Boolean(deploymentConfig.composeContent);
      return {
        ...updateRequest,
        deployMode: isCompose ? "compose" : "service",
        serviceDraft: isCompose ? undefined : serviceToDraft(app),
        composeDraft: isCompose ? appToComposeDraft(app) : undefined,
      };
    }
    if (app.services.length <= 1) {
      return { ...updateRequest, deployMode: "service", serviceDraft: serviceToDraft(app), composeDraft: undefined };
    }
    return { ...updateRequest, deployMode: "compose", serviceDraft: undefined, composeDraft: appToComposeDraft(app) };
  }, [currentUpdateRequest]);

  const updateContextNode = updateContext ? <Alert>
    <Info aria-hidden="true" />
    <AlertTitle>{lang === "zh" ? "正在更新应用：" : "Updating application: "}{editName}</AlertTitle>
    {currentUpdateRequest?.configWarning ? <AlertDescription>{currentUpdateRequest.configWarning}</AlertDescription> : null}
  </Alert> : null;
  const openNodeDetail = (node: DashboardNode) => router.navigate(nodePath(node.name || ""));
  const openServiceDetail = (service: DashboardService) =>
    router.navigate(serviceDetailPath(service, vm.applications.map((app) => app.stack)));
  const openNodeTerminal = (node: DashboardNode) => router.navigate(terminalPath("node", node.name || ""));
  const openServiceTerminal = (service: DashboardService, stack: string) => router.navigate(terminalPath("service", service.fullName || service.name || "", stack));
  const closeTerminal = () => router.navigate(routeNode ? nodePath(routeNode.name || "") : routeService?.stack && vm.applications.some(app => app.stack === routeService.stack) ? `/apps/${encodeURIComponent(routeService.stack)}/services` : routeService ? servicePath(routeService.fullName || routeService.name || "") : "/fleet");

  const visibleStatus: SyncStatus = token ? syncStatus : "notConnected";

  if (enrolling || !token) {
    return (
      <AuthLayout lang={lang} onLangChange={setLang}>
        {enrolling ? (
          <EnrollPanel lang={lang} onEnrolled={(enrolledPrincipal) => { auth.adoptSession(enrolledPrincipal); router.navigate("/settings/security", { replace: true }); }} />
        ) : auth.status === "checking" ? (
          <div className="flex justify-center py-10 text-muted-foreground" role="status" aria-label={lang === "zh" ? "正在检查登录状态" : "Checking sign-in"}><Spinner /></div>
        ) : (
          <LoginPanel lang={lang} config={auth.config} expired={auth.expired} onToken={auth.signInWithToken} onPasskey={auth.signInPasskey} />
        )}
      </AuthLayout>
    );
  }

  if (addonLogin) {
    const params = new URLSearchParams(router.search);
    const challenge = params.get("challenge") || "";
    const addonId = router.path === "/builder-login" ? "builder" : (params.get("addon") || "builder");
    return (
      <AuthLayout lang={lang} onLangChange={setLang}>
        <AddonSignIn key={`${addonId}:${challenge}`} addonId={addonId} token={token} challenge={challenge} lang={lang} />
      </AuthLayout>
    );
  }

  const canOpenTerminalTarget = terminalTarget
    ? terminalTarget.kind === "node"
      ? hasPermission(auth.principal, "node:shell")
      : hasPermission(auth.principal, "app:shell") && canAccessApp(auth.principal, terminalTarget.stack || terminalTarget.service?.stack || "")
    : false;

  return (
    <PrincipalProvider principal={auth.principal}>
      <TooltipProvider>
        <SidebarProvider
          className="h-dvh min-h-0 overflow-hidden"
          open={!sidebarCollapsed}
          onOpenChange={(open) => {
            setSidebarCollapsed(!open);
            if (!open) localStorage.setItem(SIDEBAR_KEY, "collapsed");
            else localStorage.removeItem(SIDEBAR_KEY);
          }}
        >
          <Button nativeButton={false} role="link" render={<a href="#main" />} className="sr-only absolute! min-h-0! min-w-0! focus:not-sr-only focus:fixed! focus:top-2 focus:left-2 focus:z-50">
            {lang === "zh" ? "跳到主内容" : "Skip to main content"}
          </Button>
          <AppSidebar
            lang={lang}
            clusterId={clusterId}
            vm={vm}
            principal={auth.principal}
            showFleetSummary={["full", "overview", "fleet", "network", "metrics"].includes(payload?.scope || "")}
            activeNavPage={activeNavPage}
            onNavigate={navigate}
            onPrefetch={preloadPage}
            onOpenPalette={() => setPaletteOpen(true)}
          />
          <SidebarInset id="main" tabIndex={-1} className="h-full min-h-0 min-w-0 overflow-hidden bg-canvas outline-none">
            {token && !terminalTarget ? (
              <Topbar
                vm={vm}
                clusterId={clusterId}
                principal={auth.principal}
                activeNavPage={activeNavPage}
                lang={lang}
                lastUpdated={lastUpdated}
                syncStatus={visibleStatus}
                themeMode={themeMode}
                onThemeModeChange={setThemeMode}
                onLangChange={setLang}
                onSignOut={() => void auth.signOut()}
              />
            ) : (
              <div className="flex h-10 shrink-0 items-center border-b border-border bg-background px-2 lg:hidden">
                <SidebarTrigger aria-label={lang === "zh" ? "打开导航" : "Open navigation"} />
              </div>
            )}
            <div ref={contentRef} className={terminalTarget && canOpenTerminalTarget ? "flex min-h-0 flex-1 flex-col overflow-hidden" : "console-content"}>
              <div className={terminalTarget && canOpenTerminalTarget ? "flex h-full min-h-0 flex-col" : "console-page"}>
                <ErrorBanner lang={lang} errors={errors} />
                {payload || pageCanRenderWithoutDashboard ? (
                  terminalTarget ? (
                    canOpenTerminalTarget ? (
                      <Suspense fallback={<PageLoading lang={lang} />}><TerminalDrawer key={router.path} lang={lang} target={terminalTarget} token={token} onClose={closeTerminal} inline /></Suspense>
                    ) : (
                      <Card><CardContent><Empty><EmptyHeader><EmptyMedia variant="icon"><TriangleAlert /></EmptyMedia><EmptyTitle role="heading" aria-level={1}>{lang === "zh" ? "没有终端访问权限" : "Terminal access restricted"}</EmptyTitle></EmptyHeader><Button variant="outline" onClick={closeTerminal}>{lang === "zh" ? "返回" : "Back"}</Button></Empty></CardContent></Card>
                    )
                  )
                : objectRoute && objectRoute.kind !== "update" ? (routeNode || routeService ? <ResourceDetailPage lang={lang} token={token} node={routeNode} service={routeService} services={vm.services} applicationNames={vm.applications.map(app => app.stack)} onRefresh={refreshPage} onTerminal={() => { if (routeNode) openNodeTerminal(routeNode); else if (routeService) openServiceTerminal(routeService, routeService.stack || ""); }} />
                  : <Card><CardContent><Empty><EmptyHeader><EmptyMedia variant="icon"><SearchX /></EmptyMedia><EmptyTitle role="heading" aria-level={1}>{lang === "zh" ? "对象不存在或已移除" : "Object not found or removed"}</EmptyTitle></EmptyHeader><Button variant="outline" onClick={() => navigate("overview")}>{lang === "zh" ? "返回总览" : "Back to overview"}</Button></Empty></CardContent></Card>)
                : editName && !updateContext ? <>
                  <PageHeader meta={{ eyebrow: "", title: `${lang === "zh" ? "更新应用" : "Update application"} · ${editName}`, description: "", metrics: [], action: <Button variant="outline" onClick={closeUpdatePage}><ArrowLeft data-icon="inline-start" />{lang === "zh" ? "返回应用" : "Back to application"}</Button> }} />
                  {updateError ? <Alert variant="destructive"><TriangleAlert aria-hidden="true" /><AlertTitle>{lang === "zh" ? "无法读取配置" : "Could not load configuration"}</AlertTitle><AlertDescription><p>{updateError}</p><Button variant="outline" onClick={() => setUpdateAttempt(value => value + 1)}>{lang === "zh" ? "重试读取配置" : "Retry loading config"}</Button></AlertDescription></Alert>
                    : !vm.applications.some(app => app.stack === editName) ? <Card><CardContent><Empty><EmptyHeader><EmptyTitle>{lang === "zh" ? "应用不存在或已移除" : "Application not found or removed"}</EmptyTitle></EmptyHeader></Empty></CardContent></Card> : <PageLoading lang={lang} />}
                </>
                : <AppRoutes
                  page={resolvedPage}
                  lang={lang}
                  token={token}
                  theme={theme}
                  payload={payload || EMPTY_DASHBOARD_PAYLOAD}
                  vm={vm}
                  updateContext={updateContext}
                  updateContextNode={updateContextNode}
                  deployTemplateLanding={deployTemplateLanding}
                  onNavigate={navigate}
                  onNavigateToDeployments={() => navigate("deployments")}
                  onSelectNode={openNodeDetail}
                  onSelectService={openServiceDetail}
                  onTerminal={openNodeTerminal}
                  onServiceTerminal={openServiceTerminal}
                  onRefresh={refreshPage}
                  onCreateApplication={() => navigate("deploy")}
                  onUpdateApplication={openUpdatePage}
                  onCloseUpdate={closeUpdatePage}
                  onTemplateLandingChange={setDeployTemplateLanding}
                  onAddonsChange={() => { void refreshAddonsSummary(); void loadDashboard(); }}
                  onUnauthorized={auth.expire}
                />
              ) : (
                <PageLoading lang={lang} />
              )}
            </div>
          </div>
        </SidebarInset>
          <CommandPalette lang={lang} open={paletteOpen} onOpenChange={setPaletteOpen} entries={paletteEntries} onSelect={(href) => router.navigate(href)} />
          <Toaster />
        </SidebarProvider>
      </TooltipProvider>
    </PrincipalProvider>
  );
}
