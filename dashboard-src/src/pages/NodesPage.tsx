import { useState } from "react";
import { ArrowLeft, Check, Copy, CircleAlert, Plus, Server } from "@/components/icons";
import { Tabs, TabsList, TabsTrigger, TabsContent } from "@/components/ui/tabs";
import { Button } from "@/components/ui/button";
import { Card, CardAction, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Empty, EmptyContent, EmptyHeader, EmptyMedia, EmptyTitle } from "@/components/ui/empty";
import { NodeFleetMap } from "../components/NodeFleetMap";
import { RegionPanel } from "../components/RegionPanel";
import { NodeTopology } from "../components/NodeTopology";
import { TrafficPaths } from "../components/TrafficPaths";
import { DnsZonesPanel } from "../components/DnsZonesPanel";
import { nodePath } from "../objectRoutes";
import { useRouter } from "../router";
import type { DashboardNode, Lang } from "../types";
import type { DashboardViewModel } from "../dashboardViewModel";
import { PageHeader } from "./PageHeader";
import { PermissionNotice } from "../components/PermissionNotice";
import { hasPermission } from "../lib/rbac";
import { usePrincipal } from "../lib/rbacContext";
import "./InfrastructureWorkspace.css";

function joinCommand(nodeJoin?: { token?: string; domain?: string }, region?: string) {
  const rawOrigin = nodeJoin?.domain || (typeof window !== "undefined" ? window.location.origin : "https://<control-domain>");
  const origin = /^https?:\/\//i.test(rawOrigin) ? rawOrigin : `https://${rawOrigin}`;
  const token = nodeJoin?.token?.trim() || "";
  if (!token) return "";
  return `luma node join ${origin} --token ${token} --region ${region || "<region>"} --name <node-name>`;
}

export function NodesPage({
  lang,
  vm,
  theme,
  token,
  nodeJoin,
  onSelectNode,
  onTerminal,
  onRefresh,
}: {
  lang: Lang;
  vm: DashboardViewModel;
  theme: "light" | "dark";
  token: string;
  nodeJoin?: { token?: string; domain?: string };
  onSelectNode: (node: DashboardNode) => void;
  onTerminal: (node: DashboardNode) => void;
  onRefresh: () => Promise<void> | void;
}) {
  const zh = lang === "zh";
  const principal = usePrincipal();
  const canWriteNodes = hasPermission(principal, "cluster:nodes:write");
  const canNodeShell = hasPermission(principal, "node:shell");
  const { path, navigate } = useRouter();
  const requestedSection = path.split("/")[2] || "nodes";
  const section = ["nodes", "join", "regions", "network", "domains"].includes(requestedSection) ? requestedSection : "unknown";
  const defaultRegion = vm.regions.find((item) => !item.builtin)?.name || vm.regions[0]?.name;
  const command = joinCommand(nodeJoin, defaultRegion);
  const joinTokenAvailable = Boolean(nodeJoin?.token?.trim());
  const [copied, setCopied] = useState(false);
  const [copyError, setCopyError] = useState(false);

  const copyCommand = async () => {
    setCopyError(false);
    setCopied(false);
    try {
      await navigator.clipboard.writeText(command);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1600);
    } catch {
      setCopyError(true);
    }
  };

  return (
    <div className="infrastructure-workspace">
      <PageHeader
        meta={{
          eyebrow: zh ? "节点舰队" : "Fleet",
          title: section === "join" ? (zh ? "加入节点" : "Join a node") : section === "regions" ? (zh ? "区域管理" : "Regions") : section === "network" ? (zh ? "网络与拓扑" : "Network and topology") : section === "domains" ? (zh ? "域名" : "Domains") : (zh ? "节点" : "Nodes"),
          description: section === "join" ? (zh ? "在目标机器上安装并接入当前集群。" : "Connect a host to this cluster.")
            : section === "regions" ? (zh ? "管理调度区域及其出口策略。" : "Manage scheduling regions and egress policies.")
            : section === "network" ? (zh ? "查看入口流量路径、证书和节点拓扑。" : "Inspect ingress paths, certificates, and node topology.")
            : section === "domains" ? (zh ? "管理 DNS 域名及其所在的服务商。" : "Manage DNS zones and the providers that host them.")
            : (zh ? "查看节点资源、调度状态与终端可用性。" : "Inspect node resources, scheduling state, and terminal availability."),
          // The fleet map carries the live summary row; the header stays a title.
          metrics: [],
          // Joining is an action on the inventory, not a destination of its own.
          action: section === "nodes" && canWriteNodes ? (
            <Button type="button" onClick={() => navigate("/fleet/join")}><Plus data-icon="inline-start" />{zh ? "加入节点" : "Join node"}</Button>
          ) : section === "join" ? (
            <Button type="button" variant="outline" onClick={() => navigate("/fleet")}><ArrowLeft data-icon="inline-start" />{zh ? "返回节点列表" : "Back to nodes"}</Button>
          ) : undefined,
        }}
      />

      {section === "unknown" && <Empty>
        <EmptyHeader>
          <EmptyMedia variant="icon"><Server /></EmptyMedia>
          <EmptyTitle>{zh ? "此基础设施页面不存在。" : "This infrastructure page does not exist."}</EmptyTitle>
        </EmptyHeader>
        <EmptyContent><Button type="button" onClick={() => navigate("/fleet")}>{zh ? "返回节点列表" : "Back to nodes"}</Button></EmptyContent>
      </Empty>}
      {section === "nodes" && (
        <NodeFleetMap
          lang={lang}
          nodes={vm.nodes}
          services={vm.services}
          onSelect={onSelectNode}
          onTerminal={canNodeShell ? onTerminal : undefined}
          onCleanDisk={canWriteNodes ? (node) => {
            if (node.name) navigate(`${nodePath(node.name)}?focus=disk-cleanup`);
            else onSelectNode(node);
          } : undefined}
        />
      )}
      {section === "regions" && <RegionPanel lang={lang} token={token} regions={vm.regions} nodes={vm.nodes} onRefresh={onRefresh} />}
      {section === "domains" && <DnsZonesPanel lang={lang} token={token} />}

      {section === "join" && (!canWriteNodes ? (
        <PermissionNotice
          lang={lang}
          principal={principal}
          permission="cluster:nodes:write"
          onBack={() => navigate("/fleet")}
          backLabel={zh ? "返回节点列表" : "Back to nodes"}
        />
      ) : (
        <Card>
          <CardHeader>
            <CardTitle>{zh ? "在目标机器上执行" : "Run on the target host"}</CardTitle>
            <CardDescription className="col-span-full">
              {zh
              ? joinTokenAvailable
                ? "命令已包含当前集群的节点加入 Token 和可用区域。把 <region> 或当前区域按需调整，把 <node-name> 换成节点名后在目标机器执行。"
                : "控制面暂时没有返回节点加入 Token。请刷新 Dashboard；如果仍然缺失，请先升级 Manager 控制面。"
              : joinTokenAvailable
                ? "The command includes this cluster's node join token and an available region. Adjust the region if needed and replace <node-name> with the host name."
                : "Control did not return a node join token. Refresh the Dashboard; if it remains missing, update the Manager control plane first."}
            </CardDescription>
            <CardAction className="row-span-1">
              <Button variant="outline" size="sm" disabled={!joinTokenAvailable} onClick={() => void copyCommand()}>
                {copied ? <Check data-icon="inline-start" /> : <Copy data-icon="inline-start" />}
                {copied ? (zh ? "已复制" : "Copied") : (zh ? "复制命令" : "Copy command")}
              </Button>
            </CardAction>
          </CardHeader>
          <CardContent className="flex flex-col gap-3">
            {copyError ? <Alert variant="destructive"><CircleAlert /><AlertTitle>{zh ? "复制失败" : "Copy failed"}</AlertTitle><AlertDescription>{zh ? "无法自动复制，请选择下面的命令手动复制。" : "Could not copy automatically. Select and copy the command below."}</AlertDescription></Alert> : null}
            <pre className="overflow-auto rounded-lg bg-muted p-3 font-mono text-sm"><code>{command || (zh ? "等待控制面返回真实 Token…" : "Waiting for Control to return the real token…")}</code></pre>
          </CardContent>
        </Card>
      ))}

      {section === "network" && <Tabs defaultValue="routes" className="network-workspace">
        <TabsList variant="line" aria-label={zh ? "网络视图" : "Network views"}>
          <TabsTrigger value="routes">{zh ? "路由" : "Routes"}</TabsTrigger>
          <TabsTrigger value="nodes">{zh ? "节点拓扑" : "Node topology"}</TabsTrigger>
        </TabsList>
        <TabsContent value="routes"><TrafficPaths lang={lang} paths={vm.trafficPaths} theme={theme} token={token} onRefresh={onRefresh} /></TabsContent>
        <TabsContent value="nodes"><NodeTopology lang={lang} nodes={vm.nodes} services={vm.services} theme={theme} /></TabsContent>
      </Tabs>}
    </div>
  );
}
