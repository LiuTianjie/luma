import { useEffect, useMemo } from "react";
import { applicationPath, parseApplicationPath } from "../components/applicationRoutes";
import { Plus } from "@/components/icons";
import { Button } from "@/components/ui/button";
import { ApplicationManagementPanel, type ApplicationUpdateRequest } from "../components/ApplicationManagementPanel";
import { groupApplications } from "../components/applicationModel";
import { t } from "../i18n";
import type { DashboardAddonsSummary } from "../addonCapabilities";
import type { DashboardPayload, DashboardService, Lang } from "../types";
import { PageHeader } from "./PageHeader";
import { useRouter, useSearchParams } from "../router";
import { canAccessApp, hasPermission } from "../lib/rbac";
import { usePrincipal } from "../lib/rbacContext";

export function ApplicationsPage({
  lang,
  token,
  payload,
  addons,
  onRefresh,
  onCreateApplication,
  onUpdateApplication,
  onNavigateToDeployments,
  onServiceTerminal,
}: {
  lang: Lang;
  token: string;
  payload: DashboardPayload;
  addons?: DashboardAddonsSummary;
  onRefresh: () => Promise<void> | void;
  onCreateApplication: () => void;
  onUpdateApplication: (request: ApplicationUpdateRequest) => void;
  onNavigateToDeployments?: () => void;
  onServiceTerminal?: (service: DashboardService, stack: string) => void;
}) {
  const searchParams = useSearchParams();
  const { path, navigate } = useRouter();
  const legacySelect = searchParams.get("select");
  const selectApp = parseApplicationPath(path).stack || legacySelect;
  useEffect(() => {
    if (legacySelect && !parseApplicationPath(path).stack) navigate(applicationPath(legacySelect), { replace: true });
  }, [legacySelect, path, navigate]);
  const zh = lang === "zh";
  const principal = usePrincipal();
  const canDeploy = hasPermission(principal, "app:deploy");
  const applications = useMemo(
    () => groupApplications(payload.services || []).filter((app) => canAccessApp(principal, app.stack)),
    [payload.services, principal],
  );
  const counts = payload.applicationPage?.counts;
  const healthy = counts?.healthy ?? applications.filter((app) => app.status === "healthy" || app.status === "running").length;
  const degraded = counts?.degraded ?? applications.filter((app) => app.status === "degraded" || app.status === "pending").length;
  const failed = counts?.failed ?? applications.filter((app) => app.status === "failed").length;
  return (
    <>
      {!selectApp ? <PageHeader
        meta={{
          eyebrow: zh ? "应用管理" : "Applications",
          title: zh ? "应用" : "Applications",
          description: zh
            ? "管理应用、服务实例与发布版本。"
            : "Manage applications, service instances, and releases.",
          metrics: [
            { label: zh ? "全部" : "Total", value: counts?.total ?? applications.length },
            { label: zh ? "健康" : "Healthy", value: healthy },
            { label: zh ? "降级" : "Degraded", value: degraded },
            { label: zh ? "失败" : "Failed", value: failed },
          ],
          action: canDeploy ? (
            <Button onClick={onCreateApplication}>
              <Plus data-icon="inline-start" />
              {t(lang, "createApplication")}
            </Button>
          ) : undefined,
        }}
      /> : null}
      <ApplicationManagementPanel
        lang={lang}
        token={token}
        payload={payload}
        addons={addons || payload.addons}
        applications={applications}
        onRefresh={onRefresh}
        onUpdateApplication={onUpdateApplication}
        onNavigateToDeployments={onNavigateToDeployments}
        onServiceTerminal={onServiceTerminal}
        selectedStack={selectApp}
        onSelectApplication={(stack) => {
          navigate(stack ? applicationPath(stack) : "/apps");
        }}
      />
    </>
  );
}
