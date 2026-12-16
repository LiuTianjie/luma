import { ShieldCheck } from "@/components/icons";
import { Card, CardContent } from "@/components/ui/card";
import { Empty, EmptyContent, EmptyDescription, EmptyHeader, EmptyMedia, EmptyTitle } from "@/components/ui/empty";
import { Button } from "@/components/ui/button";
import { roleLabel, type Principal } from "../lib/rbac";
import type { Lang } from "../types";

export function PermissionNotice({
  lang,
  principal,
  permission,
  title,
  description,
  onBack,
  backLabel,
}: {
  lang: Lang;
  principal: Principal;
  permission: string;
  title?: string;
  description?: string;
  onBack?: () => void;
  backLabel?: string;
}) {
  const zh = lang === "zh";
  return (
    <Card>
      <CardContent>
        <Empty>
          <EmptyHeader>
            <EmptyMedia variant="icon"><ShieldCheck /></EmptyMedia>
            <EmptyTitle>{title || (zh ? "当前角色无操作权限" : "Permission required")}</EmptyTitle>
            <EmptyDescription>
              {description || (zh
                ? `当前账号（${roleLabel(principal.role, lang)}）缺少权限 ${permission}，无法执行此操作。如需开通请联系集群所有者。`
                : `Your current role (${roleLabel(principal.role, lang)}) does not have the ${permission} permission for this action. Contact a cluster owner if you need access.`)}
            </EmptyDescription>
          </EmptyHeader>
          {onBack ? (
            <EmptyContent>
              <Button variant="outline" size="sm" onClick={onBack}>
                {backLabel || (zh ? "返回" : "Go back")}
              </Button>
            </EmptyContent>
          ) : null}
        </Empty>
      </CardContent>
    </Card>
  );
}
