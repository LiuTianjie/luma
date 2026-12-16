import { InvestigationBar } from "./InvestigationBar";
import { ObservationStatus } from "./ObservationStatus";
import { investigationPath } from "../observeContext";
import { AlertingPanel } from "./AlertingPanel";
import { ApplicationSecrets } from "./ApplicationSecrets";
import {
  Card,
  CardHeader,
  CardTitle,
  CardDescription,
  CardContent,
  CardAction,
  CardFooter,
} from "@/components/ui/card";
import {
  ApplicationProperties,
  ApplicationVersionEntry,
} from "./ApplicationProperties";
import {
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type MouseEvent,
} from "react";
import {
  Box,
  Copy,
  ExternalLink,
  FileText,
  History,
  MoreHorizontal,
  Pencil,
  RotateCw,
  Search,
  Settings2,
  SquareTerminal,
} from "@/components/icons";
import {
  fetchDeploymentConfig,
  type DeploymentConfig,
} from "../deploymentConfigApi";
import { apiGet } from "../apiClient";
import { cn } from "@/lib/utils";
import { localizeState, t } from "../i18n";
import {
  fetchServiceHistory,
  restartApplication,
  rollbackService,
  updateApplicationStream,
} from "../lifecycleApi";
import { formatDateTime } from "../format";
import type { DeployStep } from "../deploy/types";
import type {
  DashboardPayload,
  DashboardService,
  Lang,
  ServiceVersion,
} from "../types";
import {
  groupApplications,
  serviceRuntimeStatus,
  type Application,
} from "./applicationModel";
import { applicationEndpoints } from "./applicationEndpoints";
import { ApplicationLogs } from "./ApplicationLogs";
import { ApplicationDashboards } from "./ApplicationDashboards";
import { AddonRequiredCard } from "./AddonRequiredCard";
import { EyeObservabilityPanel } from "./EyeObservabilityPanel";
import { hasAddonCapability, type DashboardAddonsSummary } from "../addonCapabilities";
import { canAccessApp, hasAnyPermission, hasPermission } from "../lib/rbac";
import { usePrincipal } from "../lib/rbacContext";
import { useRouter, toHref } from "../router";
import { StepLog } from "../deploy/StepLog";
import { ObservabilityPanel } from "./ObservabilityPanel";
import {
  applicationPath,
  parseApplicationPath,
  APPLICATION_TABS,
  visibleApplicationTabs,
} from "./applicationRoutes";
import { useConfirm } from "./ConfirmDialog";
import { Badge, CodeCell, StatePill } from "./primitives";
import { Button } from "@/components/ui/button";
import {
  InputGroup,
  InputGroupAddon,
  InputGroupInput,
} from "@/components/ui/input-group";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { AlertCircle } from "@/components/icons";

import { Tabs, TabsList, TabsTrigger, TabsContent } from "@/components/ui/tabs";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuGroup,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import {
  Empty,
  EmptyContent,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from "@/components/ui/empty";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Skeleton } from "@/components/ui/skeleton";
import { Spinner } from "@/components/ui/spinner";
import {
  Pagination,
  PaginationContent,
  PaginationItem,
} from "@/components/ui/pagination";

export type ApplicationUpdateRequest = {
  app: Application;
  deploymentConfig?: DeploymentConfig;
  configWarning?: string;
};

type ConfigTab = "manifest" | "compose";

export type ApplicationFilterState = {
  query: string;
  status: string;
  region: string;
};

type RollbackState = {
  app: string;
  versions: ServiceVersion[];
  loading: boolean;
  error: string;
  message: string;
  busyVersion: number | null;
  errorKind?: "load" | "rollback";
};

function versionNumber(version: ServiceVersion["version"]) {
  const value = Number(version);
  return Number.isInteger(value) ? value : null;
}

function versionSubmittedLabel(value: ServiceVersion["submitTime"], lang: Lang) {
  const timestamp = Number(value);
  if (!Number.isFinite(timestamp) || timestamp <= 0) return "-";
  let milliseconds = timestamp;
  if (timestamp > 1_000_000_000_000_000_000) {
    milliseconds = timestamp / 1_000_000;
  } else if (timestamp > 1_000_000_000_000_000) {
    milliseconds = timestamp / 1_000;
  } else if (timestamp < 10_000_000_000) {
    milliseconds = timestamp * 1000;
  }
  return formatDateTime(new Date(milliseconds), lang);
}

const PINNED_APPS_KEY = "luma.apps.pinned";

function readPinnedApps(): string[] {
  try {
    const raw = localStorage.getItem(PINNED_APPS_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed)
      ? parsed.filter((item): item is string => typeof item === "string" && item.length > 0)
      : [];
  } catch {
    return [];
  }
}

function PinStarIcon({ filled }: { filled: boolean }) {
  return (
    <svg
      viewBox="0 0 24 24"
      className="size-3.5"
      fill={filled ? "currentColor" : "none"}
      stroke="currentColor"
      strokeWidth={1.8}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path d="M12 3.5l2.65 5.37 5.93.86-4.29 4.18 1.01 5.9L12 17.02l-5.3 2.79 1.01-5.9-4.29-4.18 5.93-.86L12 3.5z" />
    </svg>
  );
}

export function ApplicationManagementPanel({
  lang,
  token,
  payload,
  addons,
  applications,
  onRefresh,
  onUpdateApplication,
  onNavigateToDeployments,
  onServiceTerminal,
  selectedStack,
  onSelectApplication,
}: {
  lang: Lang;
  token: string;
  payload: DashboardPayload | null;
  addons?: DashboardAddonsSummary;
  applications: Application[];
  onRefresh: () => Promise<void> | void;
  onUpdateApplication?: (request: ApplicationUpdateRequest) => void;
  onNavigateToDeployments?: () => void;
  onServiceTerminal?: (service: DashboardService, stack: string) => void;
  selectedStack?: string | null;
  onSelectApplication: (stack: string | null) => void;
}) {
  const principal = usePrincipal();
  const effectiveAddons = addons || payload?.addons;
  const hasObserveStatus = hasAddonCapability(effectiveAddons, "observe.status");
  const hasObserveLogs = hasAddonCapability(effectiveAddons, "observe.logs");
  const hasObserveTraces = hasAddonCapability(effectiveAddons, "observe.traces");
  const hasObserveDashboards = hasAddonCapability(effectiveAddons, "observe.dashboards");
  const hasEyeRum = hasAddonCapability(effectiveAddons, "eye.rum");
  const canAppDeploy = (stack: string) => hasPermission(principal, "app:deploy") && canAccessApp(principal, stack);
  const canAppOperate = (stack: string) => hasPermission(principal, "app:operate") && canAccessApp(principal, stack);
  const canAppLogs = (stack: string) => hasPermission(principal, "app:logs:read") && canAccessApp(principal, stack);
  const canAppShell = (stack: string) => hasPermission(principal, "app:shell") && canAccessApp(principal, stack);
  const canAppSecrets = (stack: string) => hasAnyPermission(principal, ["app:secrets:read", "app:secrets:write"]) && canAccessApp(principal, stack);
  const { path, search, navigate } = useRouter();
  const route = parseApplicationPath(path);
  const tab = route.tab;
  const { confirm, element: confirmDialog } = useConfirm(lang);
  const applicationPage = !selectedStack ? payload?.applicationPage : undefined;
  // Resolve against each fresh snapshot; URL state drives selection and browser back.
  const selected =
    applications.find((app) => app.stack === selectedStack) || null;
  const [eyeMatch, setEyeMatch] = useState<{ stack: string; matched: boolean } | null>(null);
  useEffect(() => {
    const stack = selected?.stack;
    if (!hasEyeRum || !stack) {
      setEyeMatch(null);
      return;
    }
    const controller = new AbortController();
    let active = true;
    apiGet<{ available?: boolean; matched?: boolean }>(
      `/v1/dashboard/addons/eye/app?${new URLSearchParams({ app: stack, since: "24h" }).toString()}`,
      token,
      controller.signal,
    )
      .then((res) => {
        if (active) setEyeMatch({ stack, matched: Boolean(res?.available && res?.matched) });
      })
      .catch(() => {
        if (active) setEyeMatch({ stack, matched: false });
      });
    return () => {
      active = false;
      controller.abort();
    };
  }, [hasEyeRum, selected?.stack, token]);
  const eyeMatched = Boolean(selected && eyeMatch?.stack === selected.stack && eyeMatch.matched);
  const visibleTabs = useMemo(
    () => visibleApplicationTabs(effectiveAddons, { eyeMatched, activeTab: tab }).filter((item) => {
      if (!selected) return true;
      if (item.id === "secrets") return canAppSecrets(selected.stack) || tab === "secrets";
      if (item.id === "logs") return canAppLogs(selected.stack) || tab === "logs";
      return true;
    }),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [effectiveAddons, eyeMatched, tab, selected?.stack, principal],
  );
  const setSelected = (app: Application | null) =>
    onSelectApplication(app?.stack || null);
  const configRequest = useRef(0);
  const versionsRequest = useRef(0);
  const [detailRefresh, setDetailRefresh] = useState(0);
  useEffect(() => {
    const refresh = () => setDetailRefresh((current) => current + 1);
    window.addEventListener("luma:refresh", refresh);
    return () => window.removeEventListener("luma:refresh", refresh);
  }, []);
  const [pinnedApps, setPinnedApps] = useState<string[]>(readPinnedApps);
  const pinnedSet = useMemo(() => new Set(pinnedApps), [pinnedApps]);
  const togglePin = useCallback((stack: string) => {
    setPinnedApps((prev) => {
      const next = prev.includes(stack) ? prev.filter((item) => item !== stack) : [stack, ...prev];
      try {
        localStorage.setItem(PINNED_APPS_KEY, JSON.stringify(next));
      } catch {
        // ignore storage failures
      }
      return next;
    });
  }, []);
  const [deploymentConfig, setDeploymentConfig] =
    useState<DeploymentConfig | null>(null);
  const [deploymentConfigFor, setDeploymentConfigFor] = useState("");
  const [configCopyNotice, setConfigCopyNotice] = useState("");
  const [configTab, setConfigTab] = useState<ConfigTab>("manifest");
  const [actionError, setActionError] = useState("");
  const [actionNotice, setActionNotice] = useState("");
  const [actionBusy, setActionBusy] = useState("");
  const [updatingApp, setUpdatingApp] = useState("");
  const [actionSteps, setActionSteps] = useState<DeployStep[]>([]);
  const [configBusy, setConfigBusy] = useState("");
  const [rollbackState, setRollbackState] = useState<RollbackState | null>(
    null,
  );
  const filters = useMemo<ApplicationFilterState>(() => {
    const params = new URLSearchParams(search);
    return {
      query: params.get("q") || "",
      status: params.get("status") || "all",
      region: params.get("region") || "all",
    };
  }, [search]);
  const setFilters = useCallback(
    (update: (current: ApplicationFilterState) => ApplicationFilterState) => {
      const next = update(filters);
      const params = new URLSearchParams(search);
      for (const [key, value] of [
        ["q", next.query],
        ["status", next.status],
        ["region", next.region],
      ]) {
        if (value && value !== "all") params.set(key, value);
        else params.delete(key);
      }
      params.delete("offset");
      navigate(`${path}${params.size ? `?${params}` : ""}`, { replace: true });
    },
    [filters, search, path, navigate],
  );
  const [searchQuery, setSearchQuery] = useState(filters.query);
  useEffect(() => {
    setSearchQuery(filters.query);
  }, [filters.query]);
  useEffect(() => {
    if (searchQuery === filters.query) return;
    const timer = window.setTimeout(
      () => setFilters((current) => ({ ...current, query: searchQuery })),
      250,
    );
    return () => window.clearTimeout(timer);
  }, [searchQuery, filters.query, setFilters]);
  const changePage = (offset: number) => {
    if (!applicationPage) return;
    const params = new URLSearchParams(search);
    if (offset > 0) params.set("offset", String(offset));
    else params.delete("offset");
    params.set("limit", String(applicationPage.limit));
    navigate(`${path}?${params}`);
  };
  const statusOptions = useMemo(
    () =>
      applicationPage?.statuses ??
      [
        ...new Set(applications.map((app) => app.status).filter(Boolean)),
      ].sort(),
    [applicationPage?.statuses, applications],
  );
  const regionOptions = useMemo(
    () =>
      applicationPage?.regions ??
      [
        ...new Set(applications.flatMap((app) => app.regions).filter(Boolean)),
      ].sort(),
    [applicationPage?.regions, applications],
  );
  const regionCounts = useMemo(() => {
    if (applicationPage) return null;
    const counts = new Map<string, number>();
    for (const app of applications) {
      for (const region of app.regions) {
        if (!region) continue;
        counts.set(region, (counts.get(region) || 0) + 1);
      }
    }
    return counts;
  }, [applications, applicationPage]);
  const filteredApplications = useMemo(() => {
    const base = applicationPage
      ? applications
      : (() => {
          const query = filters.query.trim().toLowerCase();
          return applications.filter((app) => {
            const matchesStatus =
              filters.status === "all" || app.status === filters.status;
            const matchesRegion =
              filters.region === "all" || app.regions.includes(filters.region);
            const haystack = [
              app.stack,
              ...app.domains,
              ...app.nodes,
              ...app.services.map(
                (service) =>
                  `${service.name || ""} ${service.fullName || ""} ${service.image || ""}`,
              ),
            ]
              .join(" ")
              .toLowerCase();
            return (
              matchesStatus &&
              matchesRegion &&
              (!query || haystack.includes(query))
            );
          });
        })();
    if (pinnedSet.size === 0) return base;
    const pinned: Application[] = [];
    const rest: Application[] = [];
    for (const app of base) {
      if (pinnedSet.has(app.stack)) pinned.push(app);
      else rest.push(app);
    }
    return [...pinned, ...rest];
  }, [applications, filters, applicationPage, pinnedSet]);

  const restart = async (app: Application) => {
    setActionError("");
    setActionNotice("");
    const ok = await confirm({
      title: lang === "zh" ? `重启 ${app.stack}？` : `Restart ${app.stack}?`,
      body:
        lang === "zh" ? (
          <p>
            当前运行实例会被销毁并重建，重建期间该应用短暂不可用。配置和数据卷不受影响。
          </p>
        ) : (
          <p>
            The running allocation is destroyed and recreated, so the
            application is briefly unavailable. Configuration and volumes are
            untouched.
          </p>
        ),
      confirmLabel: lang === "zh" ? "重启" : "Restart",
      warning:
        lang === "zh"
          ? `影响 ${app.services.length} 个服务 · ${app.running}/${app.desired} 副本`
          : `Affects ${app.services.length} service(s) · ${app.running}/${app.desired} replicas`,
    });
    if (!ok) return;
    setActionBusy(app.stack);
    try {
      const result = await restartApplication({ token, stack: app.stack });
      const replacements = result.replacementAllocations || [];
      if (result.mode !== "recreate" || replacements.length === 0) {
        throw new Error(
          lang === "zh"
            ? "控制面未返回新的运行实例，重启未完成。"
            : "Control did not return a replacement allocation; restart did not complete.",
        );
      }
      const shortIds = replacements.map((id) => id.slice(0, 8)).join(", ");
      setActionNotice(
        lang === "zh"
          ? `应用已重建，新实例：${shortIds}`
          : `Application recreated. New allocation: ${shortIds}`,
      );
      await onRefresh();
    } catch (error) {
      setActionError(String(error instanceof Error ? error.message : error));
    } finally {
      setActionBusy("");
    }
  };

  const openDetails = (app: Application) => {
    setDeploymentConfig(null);
    setDeploymentConfigFor("");
    setSelected(app);
  };
  const runtimeAppForUpdate = async (
    app: Application,
  ): Promise<Application> => {
    if (!applicationPage) return app;
    // Summary pages deliberately omit volumes and other deployment details.
    // Fetch the complete application before inferring an editable manifest.
    const controller = new AbortController();
    const timeout = window.setTimeout(() => controller.abort(), 20000);
    try {
      const detail = await apiGet<DashboardPayload>(
        `/v1/dashboard?scope=application&app=${encodeURIComponent(app.stack)}`,
        token,
        controller.signal,
      );
      const runtimeApp = groupApplications(detail.services || []).find(
        (item) => item.stack === app.stack,
      );
      if (!runtimeApp)
        throw new Error(
          lang === "zh"
            ? `无法读取 ${app.stack} 的完整运行配置，请刷新后重试。`
            : `Could not read the complete runtime configuration for ${app.stack}. Refresh and try again.`,
        );
      return runtimeApp;
    } finally {
      window.clearTimeout(timeout);
    }
  };
  const openUpdate = async (app: Application) => {
    setActionError("");
    setActionSteps([]);
    setConfigBusy(app.stack);
    // Keep this component mounted while configuration, confirmation and the
    // update stream run; list-to-detail navigation changes the data scope.
    let gitUpdateStarted = false;
    let configLoaded = false;
    try {
      const config = await fetchDeploymentConfig({ token, name: app.stack });
      configLoaded = true;
      if (config.gitSource) {
        const source =
          config.gitSource.repository ||
          config.gitSource.repoUrl ||
          config.sourceName ||
          app.stack;
        const ref = config.gitSource.ref;
        const ok = await confirm({
          title:
            lang === "zh"
              ? `从 Git 更新 ${app.stack}？`
              : `Update ${app.stack} from Git?`,
          tone: "neutral",
          body: (
            <>
              <p>
                {lang === "zh"
                  ? "会重新拉取仓库、构建镜像并部署，构建进度在当前应用页面显示，并可在部署记录追溯。"
                  : "Re-clones the repository, builds a new image and deploys it. Progress remains visible on this application page and in delivery history."}
              </p>
              <p>
                <code>
                  {source}
                  {ref ? ` @ ${ref}` : ""}
                </code>
              </p>
            </>
          ),
          confirmLabel: lang === "zh" ? "开始更新" : "Start update",
        });
        if (!ok) return;
        setConfigBusy("");
        gitUpdateStarted = true;
        setUpdatingApp(app.stack);
        let failed = "";
        await updateApplicationStream({ token, name: app.stack }, (step) => {
          setActionSteps((current) => [...current, step]);
          if (step.status === "fail")
            failed = step.message || step.name || "Update failed";
        });
        if (failed) throw new Error(failed);
        setActionNotice(
          lang === "zh"
            ? `${app.stack} 更新流程已完成`
            : `${app.stack} update completed`,
        );
        await onRefresh();
        return;
      }
      if (!onUpdateApplication) {
        setActionError(
          lang === "zh"
            ? "当前页面未配置更新应用入口。"
            : "This page does not have an update-application entry configured.",
        );
        return;
      }
      const updateApp =
        config.manifest || config.composeContent
          ? app
          : await runtimeAppForUpdate(app);
      onUpdateApplication({ app: updateApp, deploymentConfig: config });
    } catch (error) {
      const message = String(error instanceof Error ? error.message : error);
      if (gitUpdateStarted || configLoaded || !onUpdateApplication) {
        setActionError(message);
      } else {
        try {
          const updateApp = await runtimeAppForUpdate(app);
          onUpdateApplication({
            app: updateApp,
            configWarning:
              lang === "zh"
                ? `未读取到已登记部署配置，已从当前运行状态反推；提交前请重点核对 YAML。${message ? ` (${message})` : ""}`
                : `Could not load a registered deployment config, so the form was inferred from current runtime state. Review the YAML carefully before submitting.${message ? ` (${message})` : ""}`,
          });
        } catch (runtimeError) {
          setActionError(
            String(
              runtimeError instanceof Error
                ? runtimeError.message
                : runtimeError,
            ),
          );
        }
      }
    } finally {
      setConfigBusy("");
      setUpdatingApp("");
    }
  };
  const openConfig = async (app: Application) => {
    const request = ++configRequest.current;
    setActionError("");
    setConfigBusy(app.stack);
    try {
      const config = await fetchDeploymentConfig({ token, name: app.stack });
      if (request !== configRequest.current) return;
      setDeploymentConfig(config);
      setDeploymentConfigFor(app.stack);
      setConfigTab(config.manifest ? "manifest" : "compose");
    } catch (error) {
      if (request !== configRequest.current) return;
      setActionError(String(error instanceof Error ? error.message : error));
    } finally {
      if (request === configRequest.current) setConfigBusy("");
    }
  };

  const firstLogService = (app: Application) =>
    app.services.find((service) => service.fullName);

  const openApplicationLogs = (app: Application) => {
    const service = firstLogService(app);
    if (!service?.fullName) {
      setActionError(
        lang === "zh"
          ? `应用 ${app.stack} 暂无可读取日志的服务。`
          : `Application ${app.stack} has no service logs available.`,
      );
      return;
    }
    setActionError("");
    navigate(
      applicationPath(app.stack, "logs") +
        `?service=${encodeURIComponent(service.fullName)}`,
    );
  };

  const openServiceLogs = (
    service: DashboardService,
    appServices: DashboardService[],
  ) => {
    if (!service.fullName) {
      setActionError(
        lang === "zh"
          ? "该服务暂无可读取日志。"
          : "This service has no logs available.",
      );
      return;
    }
    setActionError("");
    const stack = service.stack || appServices[0]?.stack || selectedStack;
    if (stack)
      navigate(
        applicationPath(stack, "logs") +
          `?service=${encodeURIComponent(service.fullName)}`,
      );
  };

  const loadVersions = async (app: Application, message = "") => {
    const request = ++versionsRequest.current;
    setActionError("");
    setRollbackState({
      app: app.stack,
      versions: [],
      loading: true,
      error: "",
      message,
      busyVersion: null,
    });
    try {
      const result = await fetchServiceHistory({ token, name: app.stack });
      if (request !== versionsRequest.current) return;
      setRollbackState({
        app: app.stack,
        versions: result.versions || [],
        loading: false,
        error: "",
        message,
        busyVersion: null,
      });
    } catch (error) {
      if (request !== versionsRequest.current) return;
      setRollbackState({
        app: app.stack,
        versions: [],
        loading: false,
        errorKind: "load",
        error: String(error instanceof Error ? error.message : error),
        message: "",
        busyVersion: null,
      });
    }
  };

  const openVersions = async (app: Application) => {
    setDeploymentConfig(null);
    setDeploymentConfigFor("");
    navigate(applicationPath(app.stack, "versions"));
  };

  const rollbackToVersion = async (app: Application, version: number) => {
    const ok = await confirm({
      title:
        lang === "zh"
          ? `将 ${app.stack} 回滚到 v${version}？`
          : `Roll ${app.stack} back to v${version}?`,
      body:
        lang === "zh" ? (
          <p>
            运行态会切换回 v{version}{" "}
            的镜像并重建实例。这本身也是一次新部署，之后仍可回滚到当前版本。
          </p>
        ) : (
          <p>
            The runtime switches back to the v{version} image and its allocation
            is recreated. This is itself a new deployment, so you can roll
            forward again afterwards.
          </p>
        ),
      confirmLabel:
        lang === "zh" ? `回滚到 v${version}` : `Roll back to v${version}`,
    });
    if (!ok) return;
    setActionError("");
    setRollbackState((current) =>
      current && current.app === app.stack
        ? { ...current, error: "", message: "", busyVersion: version }
        : current,
    );
    try {
      const result = await rollbackService({ token, name: app.stack, version });
      await onRefresh();
      await loadVersions(
        app,
        result.message ||
          (lang === "zh"
            ? `已回滚到 v${version}`
            : `Rolled back to v${version}`),
      );
    } catch (error) {
      setRollbackState((current) =>
        current && current.app === app.stack
          ? {
              ...current,
              loading: false,
              errorKind: "rollback",
              error: String(error instanceof Error ? error.message : error),
              message: "",
              busyVersion: null,
            }
          : current,
      );
    }
  };

  const selectedDiagnostics =
    selected?.services.flatMap((service) => service.diagnostics || []) || [];
  const selectedVolumes =
    selected?.services.flatMap((service) => service.storage || []) || [];
  const selectedConfig =
    selected && deploymentConfigFor === selected.stack
      ? deploymentConfig
      : null;
  const selectedRollback =
    selected && rollbackState?.app === selected.stack ? rollbackState : null;
  const selectedConfigTabs: ConfigTab[] = [
    ...(selectedConfig?.manifest ? ["manifest" as const] : []),
    ...(selectedConfig?.composeContent ? ["compose" as const] : []),
  ];
  const selectedConfigContent =
    configTab === "compose"
      ? selectedConfig?.composeContent
      : selectedConfig?.manifest;
  const serviceCountLabel = (count: number) =>
    lang === "zh"
      ? `${count} 个服务`
      : `${count} service${count === 1 ? "" : "s"}`;
  const replicaLabel = (running: number, desired: number) =>
    lang === "zh"
      ? `${running}/${desired} 副本`
      : `${running}/${desired} replicas`;
  const logLabel = lang === "zh" ? "日志" : "Logs";
  const shellLabel = t(lang, "shell");
  const serviceIsRunning = (service: DashboardService) => {
    const status = serviceRuntimeStatus(service);
    return (
      (service.running || 0) > 0 || ["running", "healthy"].includes(status)
    );
  };
  useEffect(() => {
    setConfigBusy("");
    setConfigCopyNotice("");
    if (!selected) return;
    setActionError("");
    if (tab === "config") void openConfig(selected);
    if (tab === "versions") void loadVersions(selected);
    return () => {
      configRequest.current += 1;
      versionsRequest.current += 1;
    };
    // Route changes and manual refresh, not polling snapshots, trigger requests.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selected?.stack, tab, token, detailRefresh]);
  const activeServices = route.service
    ? selected?.services.filter(
        (service) => (service.fullName || service.name) === route.service,
      ) || []
    : selected?.services || [];
  const followLink = (event: MouseEvent<HTMLElement>, destination: string) => {
    if (
      event.button !== 0 ||
      event.metaKey ||
      event.ctrlKey ||
      event.shiftKey ||
      event.altKey
    )
      return;
    event.preventDefault();
    navigate(destination);
  };
  const moreLabel = lang === "zh" ? "更多操作" : "More actions";
  const renderActions = (app: Application) => {
    const allowLogs = canAppLogs(app.stack);
    const allowDeploy = canAppDeploy(app.stack);
    const allowOperate = canAppOperate(app.stack);
    return (
      <div className="flex flex-wrap items-center justify-end gap-1">
        {allowLogs ? (
          <Button
            variant="ghost"
            size="sm"
            disabled={!firstLogService(app)}
            onClick={() => openApplicationLogs(app)}
          >
            <FileText data-icon="inline-start" />
            {logLabel}
          </Button>
        ) : null}
        {allowDeploy ? (
          <Button
            variant="ghost"
            size="sm"
            disabled={Boolean(configBusy || updatingApp)}
            onClick={() => void openUpdate(app)}
          >
            {updatingApp === app.stack || configBusy === app.stack ? (
              <Spinner aria-hidden="true" data-icon="inline-start" />
            ) : (
              <Pencil data-icon="inline-start" />
            )}
            {updatingApp === app.stack
              ? lang === "zh"
                ? "更新中…"
                : "Updating…"
              : configBusy === app.stack
                ? t(lang, "loadingConfig")
                : t(lang, "updateApp")}
          </Button>
        ) : null}
        <DropdownMenu>
          <DropdownMenuTrigger
            render={
              <Button
                variant="ghost"
                size="icon-sm"
                aria-label={`${app.stack} · ${moreLabel}`}
              />
            }
          >
            <MoreHorizontal data-icon="inline-start" />
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end">
            <DropdownMenuGroup>
              <DropdownMenuItem onClick={() => openDetails(app)}>
                <Settings2 />
                {t(lang, "details")}
              </DropdownMenuItem>
              <DropdownMenuItem
                disabled={
                  rollbackState?.app === app.stack && rollbackState.loading
                }
                onClick={() => void openVersions(app)}
              >
                <History />
                {t(lang, "versions")}
              </DropdownMenuItem>
              {allowOperate ? (
                <DropdownMenuItem
                  disabled={Boolean(actionBusy)}
                  onClick={() => void restart(app)}
                >
                  <RotateCw />
                  {actionBusy === app.stack
                    ? t(lang, "restarting")
                    : t(lang, "restart")}
                </DropdownMenuItem>
              ) : null}
            </DropdownMenuGroup>
          </DropdownMenuContent>
        </DropdownMenu>
      </div>
    );
  };
  const renderServiceActions = (service: DashboardService) => {
    const stackName = selected?.stack || service.stack || "";
    const allowLogs = canAppLogs(stackName);
    const allowShell = canAppShell(stackName);
    return (
      <div className="flex flex-wrap items-center gap-1">
        {allowLogs ? (
          <Button
            variant="ghost"
            size="sm"
            disabled={!service.fullName}
            onClick={() => openServiceLogs(service, selected?.services || [])}
          >
            <FileText data-icon="inline-start" />
            {logLabel}
          </Button>
        ) : null}
        {allowShell ? (
          <Button
            variant="ghost"
            size="sm"
            disabled={
              !service.fullName || !serviceIsRunning(service) || !onServiceTerminal
            }
            title={
              !serviceIsRunning(service)
                ? lang === "zh"
                  ? "服务未运行，无法进入容器"
                  : "Service is not running"
                : shellLabel
            }
            onClick={() => {
              if (selected) onServiceTerminal?.(service, selected.stack);
            }}
          >
            <SquareTerminal data-icon="inline-start" />
            {shellLabel}
          </Button>
        ) : null}
      </div>
    );
  };
  const appLink = (app: Application) => (
    <Button
      variant="link"
      role="link"
      nativeButton={false}
      render={<a href={toHref(applicationPath(app.stack))} />}
      className="h-auto max-w-full justify-start px-0 font-medium whitespace-normal wrap-anywhere"
      onClick={(event) => followLink(event, applicationPath(app.stack))}
    >
      {app.stack}
    </Button>
  );
  const loadingContent = (label: string) => (
    <div className="flex flex-col gap-3" role="status" aria-label={label}>
      <Skeleton className="h-5 w-40" />
      <Skeleton className="h-32 w-full" />
      <span className="sr-only">{label}</span>
    </div>
  );
  const detailPage = selected ? (
    <section
      className="flex min-w-0 flex-col gap-6"
      aria-labelledby="application-detail-title"
    >
      <header className="flex flex-col gap-4 sm:flex-row sm:items-start sm:justify-between">
        <div className="flex min-w-0 flex-col gap-1">
          <h1
            id="application-detail-title"
            className="font-heading text-xl font-semibold tracking-tight wrap-anywhere"
          >
            {selected.stack}
          </h1>
          <p className="text-sm text-muted-foreground">
            {serviceCountLabel(selected.services.length)} ·{" "}
            {replicaLabel(selected.running, selected.desired)}
          </p>
        </div>
        <div className="flex shrink-0 flex-wrap items-center gap-2">
          {canAppOperate(selected.stack) ? (
            <Button
              variant="outline"
              size="sm"
              disabled={Boolean(actionBusy)}
              onClick={() => void restart(selected)}
            >
              {actionBusy === selected.stack ? (
                <Spinner aria-hidden="true" data-icon="inline-start" />
              ) : (
                <RotateCw data-icon="inline-start" />
              )}
              {actionBusy === selected.stack
                ? t(lang, "restarting")
                : t(lang, "restart")}
            </Button>
          ) : null}
          {canAppDeploy(selected.stack) ? (
            <Button
              size="sm"
              disabled={Boolean(configBusy || updatingApp)}
              onClick={() => void openUpdate(selected)}
            >
              {updatingApp === selected.stack || configBusy === selected.stack ? (
                <Spinner aria-hidden="true" data-icon="inline-start" />
              ) : (
                <Pencil data-icon="inline-start" />
              )}
              {updatingApp === selected.stack
                ? lang === "zh"
                  ? "更新中…"
                  : "Updating…"
                : configBusy === selected.stack
                  ? t(lang, "loadingConfig")
                  : t(lang, "updateApp")}
            </Button>
          ) : null}
        </div>
      </header>
      <Tabs
        value={tab}
        className="min-w-0 gap-6"
        onValueChange={(value, details) => {
          const event = details.event;
          if (
            event instanceof window.MouseEvent &&
            (event.button !== 0 ||
              event.metaKey ||
              event.ctrlKey ||
              event.shiftKey ||
              event.altKey)
          ) {
            details.cancel();
            return;
          }
          const next = APPLICATION_TABS.find((item) => item.id === value);
          if (next) navigate(investigationPath(applicationPath(selected.stack, next.id), search));
        }}
      >
        <div className="max-w-full overflow-x-auto">
          <TabsList
            variant="line"
            aria-label={lang === "zh" ? "应用工作区" : "Application workspace"}
          >
            {visibleTabs.map((item) => (
              <TabsTrigger
                key={item.id}
                value={item.id}
                nativeButton={false}
                render={
                  <a
                    href={toHref(investigationPath(applicationPath(selected.stack, item.id), search))}
                    aria-current={tab === item.id ? "page" : undefined}
                  />
                }
                onClick={(event) => {
                  if (
                    event.button === 0 &&
                    !event.metaKey &&
                    !event.ctrlKey &&
                    !event.shiftKey &&
                    !event.altKey
                  )
                    event.preventDefault();
                }}
              >
                {lang === "zh" ? item.zh : item.en}
              </TabsTrigger>
            ))}
          </TabsList>
        </div>
        <TabsContent value={tab} className="flex min-w-0 flex-col gap-6">
          {tab === "overview" && hasObserveStatus && <ObservationStatus app={selected.stack} lang={lang} token={token} />}
          {tab === "alerts" ? <AlertingPanel key={selected.stack} lang={lang} token={token} addons={effectiveAddons} tab="alerts" application={selected.stack} /> : null}
          {tab === "secrets" ? (
            <ApplicationSecrets
              key={selected.stack}
              app={selected.stack}
              token={token}
              lang={lang}
              onUpdate={() => void openUpdate(selected)}
            />
          ) : null}
          {tab === "overview" ? (
            <>
              <Card className="gap-0 py-0">
                <dl className="grid grid-cols-2 divide-hairline md:grid-cols-5 md:divide-x [&>div]:border-hairline max-md:[&>div:nth-child(n+3)]:border-t max-md:[&>div:nth-child(even)]:border-l">
                  {[
                    {
                      label: t(lang, "status"),
                      value: <StatePill value={selected.status} label={localizeState(lang, selected.status)} />,
                    },
                    {
                      label: t(lang, "replicas"),
                      value: <span className="tabular-nums">{selected.running}<span className="text-muted-foreground"> / {selected.desired}</span></span>,
                    },
                    { label: t(lang, "region"), value: selected.regions.join(", ") || "—" },
                    { label: t(lang, "nodes"), value: selected.nodes.join(", ") || "—" },
                    { label: t(lang, "exposure"), value: selected.exposure || "—" },
                  ].map((item) => (
                    <div key={item.label} className="flex min-w-0 flex-col gap-1.5 px-5 py-4">
                      <dt className="text-xs text-muted-foreground">{item.label}</dt>
                      <dd className="min-w-0 text-[0.8125rem] font-medium wrap-anywhere">{item.value}</dd>
                    </div>
                  ))}
                </dl>
              </Card>
              <Card>
                <CardHeader>
                  <CardTitle>{t(lang, "accessAddress")}</CardTitle>
                  <CardDescription>
                    {applicationEndpoints(selected.services).length
                      ? (lang === "zh" ? "入口为这些地址配置了路由；不代表已验证公网可达。" : "Ingress routes are configured for these addresses; reachability is not verified.")
                      : (lang === "zh" ? "当前应用没有对外访问地址，只能在集群内部访问。" : "This application has no public endpoint and is reachable inside the cluster only.")}
                  </CardDescription>
                </CardHeader>
                {applicationEndpoints(selected.services).length ? (
                  <CardContent>
                    <ul className="divide-y divide-hairline border-t border-hairline">
                      {applicationEndpoints(selected.services).map((endpoint) => (
                        <li key={endpoint.address} className="flex min-w-0 items-center gap-3 px-(--card-spacing) py-3">
                          <Badge value={endpoint.href ? "HTTPS" : "TCP"} />
                          {endpoint.href ? (
                            <a href={endpoint.href} target="_blank" rel="noreferrer" className="group/link inline-flex min-w-0 items-center gap-1.5 font-mono text-[0.8125rem] text-link outline-none hover:underline focus-visible:underline">
                              <span className="wrap-anywhere">{endpoint.address}</span>
                              <ExternalLink className="size-3.5 shrink-0 opacity-60 group-hover/link:opacity-100" aria-hidden="true" />
                              <span className="sr-only">{lang === "zh" ? "（新窗口）" : "(new window)"}</span>
                            </a>
                          ) : (
                            <code className="min-w-0 font-mono text-[0.8125rem] wrap-anywhere">{endpoint.address}</code>
                          )}
                        </li>
                      ))}
                    </ul>
                  </CardContent>
                ) : null}
              </Card>
              <Card>
                <CardHeader>
                  <CardTitle>{lang === "zh" ? "存储卷" : "Volumes"}</CardTitle>
                  {!selectedVolumes.length ? (
                    <CardDescription>{lang === "zh" ? "未发现应用卷；容器重建后数据不会保留。" : "No application volumes found; data does not survive container replacement."}</CardDescription>
                  ) : null}
                </CardHeader>
                {selectedVolumes.length ? (
                  <CardContent>
                    <Table
                      containerProps={{
                        tabIndex: 0,
                        role: "region",
                        "aria-label":
                          lang === "zh"
                            ? "应用存储卷，可横向滚动"
                            : "Application volumes, horizontally scrollable",
                      }}
                    >
                      <TableHeader>
                        <TableRow>
                          <TableHead>{lang === "zh" ? "卷 / 路径" : "Volume / path"}</TableHead>
                          <TableHead>{lang === "zh" ? "类型" : "Type"}</TableHead>
                          <TableHead>{lang === "zh" ? "节点" : "Node"}</TableHead>
                        </TableRow>
                      </TableHeader>
                      <TableBody>
                        {selectedVolumes.map((volume, index) => (
                          <TableRow key={`${volume.name}-${volume.node}-${index}`}>
                            <TableCell className="whitespace-normal wrap-anywhere"><code className="font-mono text-xs">{volume.name}</code></TableCell>
                            <TableCell>{volume.kind || "unmanaged"}</TableCell>
                            <TableCell>{volume.node || "—"}</TableCell>
                          </TableRow>
                        ))}
                      </TableBody>
                    </Table>
                  </CardContent>
                ) : null}
              </Card>
              {selectedDiagnostics.length ? (
                <div className="flex flex-col gap-2">
                  {selectedDiagnostics.map((item, index) => (
                    <Alert key={`${item}-${index}`} variant="warning">
                      <AlertCircle />
                      <AlertTitle>{lang === "zh" ? "诊断" : "Diagnostics"}</AlertTitle>
                      <AlertDescription>{item}</AlertDescription>
                    </Alert>
                  ))}
                </div>
              ) : null}
            </>
          ) : null}
          {tab === "versions" ? (
            <Card>
              <CardHeader>
                <CardTitle>
                  {lang === "zh" ? "版本历史" : "Version history"}
                </CardTitle>
                <CardDescription>
                  {lang === "zh"
                    ? "查看已部署版本，或回滚到历史版本。"
                    : "Review deployed versions or roll back to an earlier version."}
                </CardDescription>
                <CardAction>
                  <Button
                    variant="outline"
                    size="sm"
                    disabled={
                      !selectedRollback ||
                      selectedRollback.loading ||
                      selectedRollback.busyVersion !== null
                    }
                    onClick={() => void loadVersions(selected)}
                  >
                    {selectedRollback?.loading ? (
                      <Spinner aria-hidden="true" data-icon="inline-start" />
                    ) : null}
                    {t(lang, "refresh")}
                  </Button>
                </CardAction>
              </CardHeader>
              <CardContent className="flex min-w-0 flex-col gap-4">
                {selectedRollback?.message ? (
                  <Alert>
                    <AlertDescription>
                      {selectedRollback.message}
                    </AlertDescription>
                  </Alert>
                ) : null}
                {selectedRollback?.error ? (
                  <Alert variant="destructive">
                    <AlertCircle />
                    <AlertTitle>
                      {selectedRollback.errorKind === "rollback"
                        ? lang === "zh"
                          ? "回滚失败"
                          : "Rollback failed"
                        : lang === "zh"
                          ? "无法加载版本历史"
                          : "Could not load version history"}
                    </AlertTitle>
                    <AlertDescription>
                      {selectedRollback.error}
                    </AlertDescription>
                  </Alert>
                ) : null}
                {!selectedRollback || selectedRollback.loading ? (
                  loadingContent(t(lang, "loadingHistory"))
                ) : selectedRollback.versions.length ? (
                  <div className="flex flex-col gap-4">
                    {selectedRollback.versions.map((version, index) => {
                      const targetVersion = versionNumber(version.version);
                      const isCurrent = index === 0;
                      const isBusy =
                        targetVersion !== null &&
                        selectedRollback.busyVersion === targetVersion;
                      return (
                        <ApplicationVersionEntry
                          key={`${version.version ?? "unknown"}-${index}`}
                          version={`v${version.version ?? "-"}`}
                          current={isCurrent}
                          image={version.image || "-"}
                          imageLabel={t(lang, "image")}
                          submitted={versionSubmittedLabel(version.submitTime, lang)}
                          submittedLabel={t(lang, "submitted")}
                          stable={
                            version.stable ? (
                              <Badge value={t(lang, "stableVersion")} />
                            ) : undefined
                          }
                          action={
                            isCurrent ? (
                              <Badge value={t(lang, "currentVersion")} />
                            ) : targetVersion === null ? (
                              <Badge value="-" />
                            ) : canAppOperate(selected.stack) ? (
                              <Button
                                variant="outline"
                                size="sm"
                                disabled={selectedRollback.busyVersion !== null}
                                onClick={() =>
                                  void rollbackToVersion(
                                    selected,
                                    targetVersion,
                                  )
                                }
                              >
                                {isBusy ? (
                                  <Spinner aria-hidden="true" data-icon="inline-start" />
                                ) : null}
                                {isBusy
                                  ? t(lang, "rollingBack")
                                  : t(lang, "rollbackToVersion")}
                              </Button>
                            ) : undefined
                          }
                        />
                      );
                    })}
                  </div>
                ) : !selectedRollback.error ? (
                  <Empty>
                    <EmptyHeader>
                      <EmptyMedia variant="icon">
                        <History />
                      </EmptyMedia>
                      <EmptyTitle>{t(lang, "noVersionHistory")}</EmptyTitle>
                    </EmptyHeader>
                  </Empty>
                ) : null}
              </CardContent>
            </Card>
          ) : null}
          {tab === "config" && !selectedConfig ? (
            <Card>
              <CardHeader>
                <CardTitle>{t(lang, "deploymentConfig")}</CardTitle>
              </CardHeader>
              <CardContent>
                {configBusy ? (
                  loadingContent(t(lang, "loadingConfig"))
                ) : (
                  <Empty>
                    <EmptyHeader>
                      <EmptyMedia variant="icon">
                        <FileText />
                      </EmptyMedia>
                      <EmptyTitle>{t(lang, "noDeploymentConfig")}</EmptyTitle>
                    </EmptyHeader>
                    <EmptyContent>
                      <Button
                        variant="outline"
                        onClick={() => void openConfig(selected)}
                      >
                        {t(lang, "refresh")}
                      </Button>
                    </EmptyContent>
                  </Empty>
                )}
              </CardContent>
            </Card>
          ) : null}
          {tab === "config" && selectedConfig ? (
            <Card>
              <CardHeader>
                <CardTitle>{t(lang, "deploymentConfig")}</CardTitle>
                <CardDescription className="flex min-w-0 flex-wrap gap-x-4 gap-y-1 wrap-anywhere">
                  <span>
                    {t(lang, "source")}:{" "}
                    <code>{selectedConfig.sourceName || "-"}</code>
                  </span>
                  <span>
                    {t(lang, "lastUpdated")}:{" "}
                    {formatDateTime(selectedConfig.updatedAt, lang)}
                  </span>
                </CardDescription>
                <CardAction>
                  <Button
                    variant="outline"
                    size="sm"
                    disabled={!selectedConfigContent}
                    onClick={() => {
                      setConfigCopyNotice("");
                      void Promise.resolve()
                        .then(() =>
                          navigator.clipboard.writeText(
                            selectedConfigContent || "",
                          ),
                        )
                        .then(() =>
                          setConfigCopyNotice(
                            lang === "zh"
                              ? "已复制完整配置"
                              : "Full configuration copied",
                          ),
                        )
                        .catch(() =>
                          setConfigCopyNotice(
                            lang === "zh"
                              ? "复制失败，请在配置区域选择并复制"
                              : "Copy failed; select and copy the configuration below",
                          ),
                        );
                    }}
                  >
                    <Copy data-icon="inline-start" />
                    {lang === "zh" ? "复制配置" : "Copy configuration"}
                  </Button>
                </CardAction>
              </CardHeader>
              <CardContent className="flex min-w-0 flex-col gap-4">
                <Tabs
                  value={configTab}
                  className="min-w-0 gap-4"
                  onValueChange={(value) => {
                    setConfigTab(value as ConfigTab);
                    setConfigCopyNotice("");
                  }}
                >
                  {selectedConfigTabs.length > 1 ? (
                    <div className="max-w-full overflow-x-auto">
                      <TabsList
                        aria-label={
                          lang === "zh" ? "配置文件" : "Configuration file"
                        }
                      >
                        {selectedConfigTabs.map((item) => (
                          <TabsTrigger key={item} value={item}>
                            {item === "compose"
                              ? t(lang, "composeFile")
                              : t(lang, "lumaManifest")}
                          </TabsTrigger>
                        ))}
                      </TabsList>
                    </div>
                  ) : null}
                  <TabsContent value={configTab} className="min-w-0">
                    {selectedConfigContent ? (
                      <div className="max-h-[60vh] overflow-auto rounded-md border bg-muted/40">
                        <pre
                          tabIndex={0}
                          aria-label={t(lang, "deploymentConfig")}
                          className="m-0 w-max min-w-full p-4 font-mono text-xs leading-relaxed"
                        >
                          <code>{selectedConfigContent}</code>
                        </pre>
                      </div>
                    ) : (
                      <Empty>
                        <EmptyHeader>
                          <EmptyTitle>
                            {t(lang, "noDeploymentConfig")}
                          </EmptyTitle>
                        </EmptyHeader>
                      </Empty>
                    )}
                  </TabsContent>
                </Tabs>
                {configCopyNotice ? (
                  <Alert role="status">
                    <AlertDescription>{configCopyNotice}</AlertDescription>
                  </Alert>
                ) : null}
              </CardContent>
            </Card>
          ) : null}
          {tab === "services" ? (
            <>
              {route.service && !activeServices.length ? (
                <Empty>
                  <EmptyHeader>
                    <EmptyMedia variant="icon">
                      <Box />
                    </EmptyMedia>
                    <EmptyTitle>
                      {lang === "zh"
                        ? "服务不存在或已移除"
                        : "Service not found or removed"}
                    </EmptyTitle>
                  </EmptyHeader>
                  <EmptyContent>
                    <Button
                      variant="outline"
                      onClick={() =>
                        navigate(applicationPath(selected.stack, "services"))
                      }
                    >
                      {lang === "zh" ? "返回服务列表" : "Back to services"}
                    </Button>
                  </EmptyContent>
                </Empty>
              ) : null}
              {!route.service ? (
                <Card>
                  <CardHeader>
                    <CardTitle>{t(lang, "services")}</CardTitle>
                    <CardDescription>
                      {serviceCountLabel(selected.services.length)}
                    </CardDescription>
                  </CardHeader>
                  <CardContent>
                    <Table
                      className="min-w-2xl"
                      containerProps={{
                        tabIndex: 0,
                        role: "region",
                        "aria-label":
                          lang === "zh"
                            ? "应用服务，可横向滚动"
                            : "Application services, horizontally scrollable",
                      }}
                    >
                      <TableHeader>
                        <TableRow>
                          <TableHead>{t(lang, "services")}</TableHead>
                          <TableHead>{t(lang, "status")}</TableHead>
                          <TableHead className="text-right">{t(lang, "replicas")}</TableHead>
                          <TableHead>{t(lang, "nodes")}</TableHead>
                          <TableHead>{t(lang, "actions")}</TableHead>
                        </TableRow>
                      </TableHeader>
                      <TableBody>
                        {selected.services.map((service) => (
                          <TableRow key={service.fullName || service.name}>
                            <TableCell className="max-w-80 whitespace-normal">
                              <div className="flex min-w-0 flex-col gap-1">
                                <Button
                                  variant="link"
                                  role="link"
                                  nativeButton={false}
                                  className="h-auto justify-start px-0 whitespace-normal wrap-anywhere"
                                  render={
                                    <a
                                      href={toHref(
                                        applicationPath(
                                          selected.stack,
                                          "services",
                                          service.fullName || service.name,
                                        ),
                                      )}
                                    />
                                  }
                                  onClick={(event) =>
                                    followLink(
                                      event,
                                      applicationPath(
                                        selected.stack,
                                        "services",
                                        service.fullName || service.name,
                                      ),
                                    )
                                  }
                                >
                                  {service.name}
                                </Button>
                                <code className="text-xs text-muted-foreground wrap-anywhere">
                                  {service.image}
                                </code>
                              </div>
                            </TableCell>
                            <TableCell>
                              <StatePill
                                label={localizeState(
                                  lang,
                                  serviceRuntimeStatus(service),
                                )}
                                value={serviceRuntimeStatus(service)}
                              />
                            </TableCell>
                            <TableCell>
                              {service.running ?? 0}/{service.desired ?? 0}
                            </TableCell>
                            <TableCell className="whitespace-normal">
                              {(service.nodes || []).join(", ") ||
                                service.node ||
                                "-"}
                            </TableCell>
                            <TableCell>
                              {renderServiceActions(service)}
                            </TableCell>
                          </TableRow>
                        ))}
                        {!selected.services.length ? (
                          <TableRow>
                            <TableCell colSpan={5}>
                              <Empty>
                                <EmptyHeader>
                                  <EmptyTitle>
                                    {lang === "zh" ? "暂无服务" : "No services"}
                                  </EmptyTitle>
                                </EmptyHeader>
                              </Empty>
                            </TableCell>
                          </TableRow>
                        ) : null}
                      </TableBody>
                    </Table>
                  </CardContent>
                </Card>
              ) : (
                activeServices.map((service) => (
                  <Card key={service.fullName || service.name}>
                    <CardHeader>
                      <CardTitle className="wrap-anywhere">
                        {service.name}
                      </CardTitle>
                      <CardDescription>
                        <StatePill
                          label={localizeState(
                            lang,
                            serviceRuntimeStatus(service),
                          )}
                          value={serviceRuntimeStatus(service)}
                        />
                      </CardDescription>
                    </CardHeader>
                    <CardContent>
                      <ApplicationProperties
                        items={[
                          {
                            label: t(lang, "image"),
                            value: (
                              <code className="wrap-anywhere">
                                {service.image || "-"}
                              </code>
                            ),
                          },
                          {
                            label: t(lang, "accessAddress"),
                            value: service.domain || t(lang, "internalOnly"),
                          },
                          {
                            label: t(lang, "replicas"),
                            value: `${service.running ?? 0}/${service.desired ?? 0}`,
                          },
                          {
                            label: t(lang, "nodes"),
                            value:
                              (service.nodes || []).join(", ") ||
                              service.node ||
                              "-",
                          },
                          {
                            label: t(lang, "port"),
                            value: service.targetPort || "-",
                          },
                          {
                            label: t(lang, "network"),
                            value: service.network || "-",
                          },
                        ]}
                      />
                    </CardContent>
                    <CardFooter className="flex-wrap justify-between gap-3">
                      <Button
                        variant="ghost"
                        size="sm"
                        onClick={() =>
                          navigate(applicationPath(selected.stack, "services"))
                        }
                      >
                        {lang === "zh" ? "返回服务列表" : "Back to services"}
                      </Button>
                      {renderServiceActions(service)}
                    </CardFooter>
                  </Card>
                ))
              )}
            </>
          ) : null}
          {tab === "logs" ? (
            <ApplicationLogs
              key={selected.stack}
              app={selected.stack}
              lang={lang}
              token={token}
              services={selected.services}
              hasObserveLogs={hasObserveLogs}
              hasObserveTraces={hasObserveTraces}
              initialServiceName={
                new URLSearchParams(search).get("service") || ""
              }
              onClose={() =>
                navigate(applicationPath(selected.stack, "overview"))
              }
            />
          ) : null}
          {tab === "metrics" ? (
            <>
              <InvestigationBar app={selected.stack} lang={lang} filters="none" />
              <ObservabilityPanel
                key={selected.stack}
                investigation
                lang={lang}
                token={token}
                services={selected.services}
                nodes={[]}
              />
            </>
          ) : null}
          {tab === "dashboards" ? (
            hasObserveDashboards ? (
              <ApplicationDashboards
                key={selected.stack}
                app={selected.stack}
                lang={lang}
                token={token}
              />
            ) : (
              <AddonRequiredCard addonId="observe" lang={lang} featureTitle={lang === "zh" ? "应用看板" : "Application dashboards"} />
            )
          ) : null}
          {tab === "eye" ? (
            hasEyeRum ? (
              <EyeObservabilityPanel
                key={selected.stack}
                app={selected.stack}
                lang={lang}
                token={token}
              />
            ) : (
              <AddonRequiredCard addonId="eye" lang={lang} featureTitle={lang === "zh" ? "前端监控" : "Frontend monitoring"} />
            )
          ) : null}
        </TabsContent>
      </Tabs>
    </section>
  ) : null;
  const statusItems = [
    { value: "all", label: lang === "zh" ? "全部状态" : "All statuses" },
    ...statusOptions.map((status) => ({
      value: status,
      label: localizeState(lang, status),
    })),
  ];
  const regionItems = [
    { value: "all", label: lang === "zh" ? "全部区域" : "All regions" },
    ...regionOptions.map((region) => ({ value: region, label: region })),
  ];

  return (
    <div className="flex min-w-0 flex-col gap-6" id="section-1">
      {selectedStack && !selected ? (
        <Empty>
          <EmptyHeader>
            <EmptyMedia variant="icon">
              <Box />
            </EmptyMedia>
            <EmptyTitle>
              {lang === "zh" ? "未找到应用" : "Application not found"}
            </EmptyTitle>
            <EmptyDescription>
              {lang === "zh"
                ? `未找到应用 ${selectedStack}，可能已删除或当前账号无法访问。`
                : `Application ${selectedStack} was not found. It may have been removed or is unavailable to this account.`}
            </EmptyDescription>
          </EmptyHeader>
          <EmptyContent>
            <Button variant="outline" onClick={() => setSelected(null)}>
              {lang === "zh" ? "返回列表" : "Back to list"}
            </Button>
          </EmptyContent>
        </Empty>
      ) : null}
      {actionError ? (
        <Alert variant="destructive">
          <AlertCircle />
          <AlertTitle>
            {lang === "zh" ? "操作失败" : "Action failed"}
          </AlertTitle>
          <AlertDescription>{actionError}</AlertDescription>
        </Alert>
      ) : null}
      {actionNotice ? (
        <Alert>
          <AlertDescription>{actionNotice}</AlertDescription>
        </Alert>
      ) : null}
      {actionSteps.length || updatingApp ? (
        <Card aria-live="polite">
          <CardHeader>
            <CardTitle>
              {lang === "zh" ? "应用更新进度" : "Application update progress"}
            </CardTitle>
          </CardHeader>
          <CardContent>
            <StepLog
              steps={actionSteps}
              lang={lang}
              waitingLabel={
                updatingApp
                  ? lang === "zh"
                    ? "正在开始更新…"
                    : "Starting update…"
                  : undefined
              }
            />
          </CardContent>
          {onNavigateToDeployments ? (
            <CardFooter>
              <Button variant="outline" onClick={onNavigateToDeployments}>
                {lang === "zh" ? "查看部署记录" : "View deployment history"}
              </Button>
            </CardFooter>
          ) : null}
        </Card>
      ) : null}
      {!selectedStack ? (
        <>
          <div
            role="search"
            className="flex min-w-0 flex-wrap items-center gap-2"
            aria-label={lang === "zh" ? "应用筛选" : "Application filters"}
          >
            <InputGroup className="w-full min-w-0 sm:w-auto sm:flex-1 sm:basis-72 md:max-w-md">
              <InputGroupAddon>
                <Search />
              </InputGroupAddon>
              <InputGroupInput
                id="application-search"
                aria-label={lang === "zh" ? "搜索应用" : "Search applications"}
                value={searchQuery}
                onChange={(event) => setSearchQuery(event.target.value)}
                placeholder={
                  lang === "zh"
                    ? "搜索应用、域名、镜像"
                    : "Search app, domain, image"
                }
              />
            </InputGroup>
            <Select
              items={statusItems}
              value={filters.status}
              onValueChange={(value) => {
                if (value)
                  setFilters((current) => ({ ...current, status: value }));
              }}
            >
              <SelectTrigger id="application-status" aria-label={t(lang, "status")} className="min-w-36">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectGroup>
                  {statusItems.map((item) => (
                    <SelectItem key={item.value} value={item.value}>
                      {item.label}
                    </SelectItem>
                  ))}
                </SelectGroup>
              </SelectContent>
            </Select>
            <Select
              items={regionItems}
              value={filters.region}
              onValueChange={(value) => {
                if (value)
                  setFilters((current) => ({ ...current, region: value }));
              }}
            >
              <SelectTrigger id="application-region" aria-label={t(lang, "region")} className="min-w-36">
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectGroup>
                  {regionItems.map((item) => (
                    <SelectItem key={item.value} value={item.value}>
                      {item.label}
                    </SelectItem>
                  ))}
                </SelectGroup>
              </SelectContent>
            </Select>
            <span className="ml-auto text-xs text-muted-foreground tabular-nums" aria-live="polite">
              {lang === "zh"
                ? `${applicationPage?.total ?? filteredApplications.length} / ${applicationPage?.counts.total ?? applications.length} 个应用`
                : `${applicationPage?.total ?? filteredApplications.length} of ${applicationPage?.counts.total ?? applications.length} apps`}
            </span>
          </div>
          {regionOptions.length > 1 ? (
            <div className="flex flex-wrap items-center gap-1.5" role="group" aria-label={lang === "zh" ? "按区域快速筛选" : "Quick region filter"}>
              <button
                type="button"
                onClick={() => setFilters((current) => ({ ...current, region: "all" }))}
                aria-pressed={filters.region === "all"}
                className={cn(
                  "inline-flex h-7 items-center gap-1.5 rounded-full px-2.5 text-xs transition-colors outline-none focus-visible:ring-2 focus-visible:ring-ring",
                  filters.region === "all"
                    ? "bg-primary/10 font-medium text-primary ring-1 ring-primary/25"
                    : "bg-card text-muted-foreground ring-1 ring-border hover:bg-accent hover:text-foreground",
                )}
              >
                <span>{lang === "zh" ? "全部区域" : "All regions"}</span>
                {!applicationPage ? <span className="tabular-nums opacity-75">{applications.length}</span> : null}
              </button>
              {regionOptions.map((region) => {
                const active = filters.region === region;
                const count = regionCounts?.get(region);
                return (
                  <button
                    key={region}
                    type="button"
                    onClick={() => setFilters((current) => ({ ...current, region: active ? "all" : region }))}
                    aria-pressed={active}
                    className={cn(
                      "inline-flex h-7 items-center gap-1.5 rounded-full px-2.5 text-xs transition-colors outline-none focus-visible:ring-2 focus-visible:ring-ring",
                      active
                        ? "bg-primary/10 font-medium text-primary ring-1 ring-primary/25"
                        : "bg-card text-muted-foreground ring-1 ring-border hover:bg-accent hover:text-foreground",
                    )}
                  >
                    <span>{region}</span>
                    {typeof count === "number" ? <span className="tabular-nums opacity-75">{count}</span> : null}
                  </button>
                );
              })}
            </div>
          ) : null}
          {filteredApplications.length ? (
            <>
              <Card className="hidden min-w-0 gap-0 py-0 md:flex">
                <CardContent>
                  <Table
                    className="min-w-3xl"
                    containerProps={{
                      tabIndex: 0,
                      role: "region",
                      "aria-label":
                        lang === "zh"
                          ? "应用列表，可横向滚动"
                          : "Applications, horizontally scrollable",
                    }}
                  >
                    <TableHeader>
                      <TableRow>
                        <TableHead>{t(lang, "application")}</TableHead>
                        <TableHead>{t(lang, "status")}</TableHead>
                        <TableHead>{t(lang, "accessAddress")}</TableHead>
                        <TableHead>{t(lang, "region")}</TableHead>
                        <TableHead>{t(lang, "nodes")}</TableHead>
                        <TableHead className="text-right">{t(lang, "replicas")}</TableHead>
                        <TableHead className="text-right"><span className="sr-only">{t(lang, "actions")}</span></TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {filteredApplications.map((app) => {
                        const isPinned = pinnedSet.has(app.stack);
                        return (
                        <TableRow key={app.stack} className={cn("group/row", isPinned && "bg-primary/[0.025]")}>
                          <TableCell className="max-w-72 whitespace-normal">
                            <div className="flex min-w-0 items-start gap-1.5">
                              <button
                                type="button"
                                onClick={() => togglePin(app.stack)}
                                aria-label={
                                  isPinned
                                    ? lang === "zh"
                                      ? `取消置顶 ${app.stack}`
                                      : `Unpin ${app.stack}`
                                    : lang === "zh"
                                      ? `置顶 ${app.stack}`
                                      : `Pin ${app.stack}`
                                }
                                aria-pressed={isPinned}
                                title={isPinned ? (lang === "zh" ? "取消置顶" : "Unpin") : (lang === "zh" ? "置顶应用" : "Pin to top")}
                                className={cn(
                                  "mt-0.5 inline-flex size-5 shrink-0 items-center justify-center rounded transition-opacity outline-none focus-visible:opacity-100 focus-visible:ring-2 focus-visible:ring-ring",
                                  isPinned
                                    ? "text-amber-500 opacity-100 hover:text-amber-600"
                                    : "text-muted-foreground opacity-0 group-hover/row:opacity-70 hover:opacity-100 hover:text-foreground",
                                )}
                              >
                                <PinStarIcon filled={isPinned} />
                              </button>
                              <div className="flex min-w-0 flex-col gap-1">
                                {appLink(app)}
                                <span className="text-xs text-muted-foreground">
                                  {serviceCountLabel(app.services.length)}
                                </span>
                              </div>
                            </div>
                          </TableCell>
                          <TableCell>
                            <StatePill
                              label={localizeState(lang, app.status)}
                              value={app.status}
                            />
                          </TableCell>
                          <TableCell className="max-w-64 whitespace-normal">
                            {(() => {
                              const endpoints = applicationEndpoints(app.services);
                              if (!endpoints.length) {
                                return <span className="text-muted-foreground">{t(lang, "internalOnly")}</span>;
                              }
                              return (
                                <div className="flex min-w-0 flex-col gap-1">
                                  {endpoints.map((endpoint) =>
                                    endpoint.href ? (
                                      <a
                                        key={`${endpoint.protocol}:${endpoint.address}`}
                                        href={endpoint.href}
                                        target="_blank"
                                        rel="noreferrer"
                                        onClick={(event) => event.stopPropagation()}
                                        className="group/url inline-flex max-w-full items-center gap-1 font-mono text-xs text-link hover:underline focus-visible:underline"
                                        title={endpoint.href}
                                      >
                                        <span className="truncate">{endpoint.address}</span>
                                        <ExternalLink className="size-3 shrink-0 opacity-60 transition-opacity group-hover/url:opacity-100" aria-hidden="true" />
                                      </a>
                                    ) : (
                                      <CodeCell key={`${endpoint.protocol}:${endpoint.address}`} value={endpoint.address} />
                                    ),
                                  )}
                                </div>
                              );
                            })()}
                          </TableCell>
                          <TableCell className="text-muted-foreground">{app.regions.join(" · ") || "—"}</TableCell>
                          <TableCell className="text-muted-foreground">{app.nodes.join(" · ") || "—"}</TableCell>
                          <TableCell className="text-right tabular-nums">
                            {app.running}<span className="text-muted-foreground"> / {app.desired}</span>
                          </TableCell>
                          <TableCell>{renderActions(app)}</TableCell>
                        </TableRow>
                        );
                      })}
                    </TableBody>
                  </Table>
                </CardContent>
              </Card>
              <div className="flex min-w-0 flex-col gap-4 md:hidden">
                {filteredApplications.map((app) => {
                  const isPinned = pinnedSet.has(app.stack);
                  return (
                  <Card key={app.stack} className={cn(isPinned && "ring-primary/25")}>
                    <CardHeader>
                      <CardTitle className="flex items-center gap-1.5">
                        <button
                          type="button"
                          onClick={() => togglePin(app.stack)}
                          aria-label={
                            isPinned
                              ? lang === "zh"
                                ? `取消置顶 ${app.stack}`
                                : `Unpin ${app.stack}`
                              : lang === "zh"
                                ? `置顶 ${app.stack}`
                                : `Pin ${app.stack}`
                          }
                          aria-pressed={isPinned}
                          className={cn(
                            "inline-flex size-5 shrink-0 items-center justify-center rounded outline-none focus-visible:ring-2 focus-visible:ring-ring",
                            isPinned ? "text-amber-500" : "text-muted-foreground/60 hover:text-foreground",
                          )}
                        >
                          <PinStarIcon filled={isPinned} />
                        </button>
                        {appLink(app)}
                      </CardTitle>
                      <CardDescription>
                        {serviceCountLabel(app.services.length)}
                      </CardDescription>
                      <CardAction>
                        <StatePill
                          label={localizeState(lang, app.status)}
                          value={app.status}
                        />
                      </CardAction>
                    </CardHeader>
                    <CardContent>
                      <ApplicationProperties
                        items={[
                          {
                            label: t(lang, "accessAddress"),
                            value: (() => {
                              const endpoints = applicationEndpoints(app.services);
                              if (!endpoints.length) return t(lang, "internalOnly");
                              return (
                                <div className="flex min-w-0 flex-col gap-1">
                                  {endpoints.map((endpoint) =>
                                    endpoint.href ? (
                                      <a
                                        key={`${endpoint.protocol}:${endpoint.address}`}
                                        href={endpoint.href}
                                        target="_blank"
                                        rel="noreferrer"
                                        onClick={(event) => event.stopPropagation()}
                                        className="inline-flex max-w-full items-center gap-1 font-mono text-xs text-link hover:underline"
                                        title={endpoint.href}
                                      >
                                        <span className="truncate">{endpoint.address}</span>
                                        <ExternalLink className="size-3 shrink-0 opacity-60" aria-hidden="true" />
                                      </a>
                                    ) : (
                                      <CodeCell key={`${endpoint.protocol}:${endpoint.address}`} value={endpoint.address} />
                                    ),
                                  )}
                                </div>
                              );
                            })(),
                          },
                          {
                            label: t(lang, "region"),
                            value: app.regions.join(", ") || "-",
                          },
                          {
                            label: t(lang, "nodes"),
                            value: app.nodes.join(", ") || "-",
                          },
                          {
                            label: t(lang, "replicas"),
                            value: `${app.running}/${app.desired}`,
                          },
                        ]}
                      />
                    </CardContent>
                    <CardFooter>{renderActions(app)}</CardFooter>
                  </Card>
                  );
                })}
              </div>
            </>
          ) : (
            <Empty>
              <EmptyHeader>
                <EmptyMedia variant="icon">
                  <Box />
                </EmptyMedia>
                <EmptyTitle>{t(lang, "noApplications")}</EmptyTitle>
                {filters.query ||
                filters.status !== "all" ||
                filters.region !== "all" ? (
                  <EmptyDescription>
                    {lang === "zh"
                      ? "调整搜索词或筛选条件后重试。"
                      : "Try another search or filter."}
                  </EmptyDescription>
                ) : null}
              </EmptyHeader>
              {filters.query ||
              filters.status !== "all" ||
              filters.region !== "all" ? (
                <EmptyContent>
                  <Button
                    variant="outline"
                    onClick={() => {
                      setSearchQuery("");
                      setFilters(() => ({
                        query: "",
                        status: "all",
                        region: "all",
                      }));
                    }}
                  >
                    {lang === "zh" ? "清除筛选" : "Clear filters"}
                  </Button>
                </EmptyContent>
              ) : null}
            </Empty>
          )}
          {applicationPage ? (
            <Pagination
              className="flex flex-wrap items-center justify-between gap-3"
              aria-label={lang === "zh" ? "应用分页" : "Application pagination"}
            >
              <p className="text-sm text-muted-foreground" aria-live="polite">
                {lang === "zh"
                  ? `显示 ${filteredApplications.length ? applicationPage.offset + 1 : 0}–${filteredApplications.length ? applicationPage.offset + filteredApplications.length : 0} / ${applicationPage.total} 个应用`
                  : `Showing ${filteredApplications.length ? applicationPage.offset + 1 : 0}–${filteredApplications.length ? applicationPage.offset + filteredApplications.length : 0} of ${applicationPage.total} apps`}
              </p>
              <PaginationContent>
                <PaginationItem>
                  <Button
                    variant="outline"
                    disabled={applicationPage.offset <= 0}
                    onClick={() =>
                      changePage(
                        Math.max(
                          0,
                          applicationPage.offset - applicationPage.limit,
                        ),
                      )
                    }
                  >
                    {lang === "zh" ? "上一页" : "Previous"}
                  </Button>
                </PaginationItem>
                <PaginationItem>
                  <Button
                    variant="outline"
                    disabled={!applicationPage.hasMore}
                    onClick={() =>
                      changePage(applicationPage.offset + applicationPage.limit)
                    }
                  >
                    {lang === "zh" ? "下一页" : "Next"}
                  </Button>
                </PaginationItem>
              </PaginationContent>
            </Pagination>
          ) : null}
        </>
      ) : null}
      {detailPage}
      {confirmDialog}
    </div>
  );
}
