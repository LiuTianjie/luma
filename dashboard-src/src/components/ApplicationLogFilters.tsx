import { useEffect, useId, useMemo, useRef, useState } from "react";
import { apiGet, apiPost } from "../apiClient";
import { observationQuery } from "../observeContext";
import { useRouter } from "../router";
import { SelectControl } from "./primitives";
import { Button } from "./ui/button";
import { Input } from "./ui/input";
import { Field, FieldGroup, FieldLabel, FieldDescription } from "./ui/field";
import { Alert, AlertDescription } from "./ui/alert";

type Mode = { id: string; label: string; zh: string };
type Definition = {
  mode: string;
  task?: string;
  stream?: string;
  contains?: string;
  exclude?: string;
  field?: string;
  equals?: string;
};
type Saved = { name: string; revision: number; definition: Definition };
type Page = {
  entries: { observedAt: string; line: string; stream: string }[];
  page: { hasMore: boolean };
  query: { filterRevision?: number };
};
const base = "/v1/logs/filters";

export function ApplicationLogFilters({ app, token, zh }: { app: string; token: string; zh: boolean }) {
  const [data, setData] = useState<{ items: Saved[]; modes: Mode[] }>();
  const [selected, setSelected] = useState("");
  const [reload, setReload] = useState(0);
  const [error, setError] = useState("");
  const { search } = useRouter();
  const range = useMemo(() => observationQuery(search), [search]); // freeze a relative window across draft edits
  const id = useId();
  useEffect(() => {
    const c = new AbortController();
    setError("");
    setData(undefined);
    const query = "?" + new URLSearchParams({ app });
    Promise.all([
      apiGet<{ items: Saved[] }>(base + query, token, c.signal),
      apiGet<{ modes: Mode[] }>(base + "/modes" + query, token, c.signal),
    ])
      .then(([list, catalog]) => {
        if (!c.signal.aborted) setData({ items: list.items, modes: catalog.modes });
      })
      .catch((e) => {
        if (!c.signal.aborted) setError(String(e));
      });
    return () => c.abort();
  }, [app, token, reload]);
  const saved = data?.items.find((row) => row.name === selected);
  return (
    <section
      className="flex min-w-0 flex-col gap-4"
      aria-label={zh ? "应用日志筛选器" : "Application log filters"}
    >
      <p className="text-sm text-muted-foreground">
        {zh
          ? "先在选定的时间窗预览，再保存到当前应用。预览显示日志行，不是失败任务数；保存不会改变默认错误筛选或告警。"
          : "Preview a time window, then save the filter for this app. Preview rows are not failed-task counts. Saving does not change default error matching or alerts."}
      </p>
      {error && (
        <Alert variant="destructive">
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      )}
      <div className="flex flex-wrap items-end gap-2">
        <Field className="max-w-sm">
          <FieldLabel htmlFor={id}>{zh ? "已保存的筛选器" : "Saved filter"}</FieldLabel>
          <SelectControl
            id={id}
            value={saved?.name || ""}
            disabled={!data}
            onChange={setSelected}
            options={[
              { value: "", label: zh ? "新建筛选器" : "New filter" },
              ...(data?.items || []).map((x) => ({ value: x.name, label: `${x.name} · #${x.revision}` })),
            ]}
          />
        </Field>
        <Button variant="outline" size="sm" onClick={() => setReload((v) => v + 1)}>
          {zh ? "重新加载" : "Reload"}
        </Button>
      </div>
      {data ? (
        <Editor
          key={`${app}:${saved?.revision || 0}`}
          {...{ app, token, zh, saved, modes: data.modes }}
          since={Number(range.since)}
          until={Number(range.until)}
          onSaved={(row) => {
            setData({
              ...data,
              items: [...data.items.filter((x) => x.name !== row.name), row].sort((a, b) =>
                a.name.localeCompare(b.name),
              ),
            });
            setSelected(row.name);
          }}
        />
      ) : (
        !error && <p role="status">{zh ? "正在读取筛选器…" : "Loading filters…"}</p>
      )}
    </section>
  );
}

function Editor({
  app,
  token,
  zh,
  saved,
  modes,
  since,
  until,
  onSaved,
}: {
  app: string;
  token: string;
  zh: boolean;
  saved?: Saved;
  modes: Mode[];
  since: number;
  until: number;
  onSaved: (row: Saved) => void;
}) {
  const id = useId();
  const [name, setName] = useState(saved?.name || "");
  const [draft, setDraft] = useState<Definition>(saved?.definition || { mode: "errors" });
  const [versions, setVersions] = useState<Saved[]>([]);
  const [revision, setRevision] = useState("");
  const [sample, setSample] = useState<{ signature: string; page: Page }>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const active = useRef<AbortController | null>(null);
  useEffect(() => () => active.current?.abort(), []);
  useEffect(() => {
    if (!saved) return;
    const c = new AbortController();
    apiGet<{ items: Saved[] }>(`${base}?${new URLSearchParams({ app, name: saved.name })}`, token, c.signal)
      .then((r) => {
        if (!c.signal.aborted) setVersions(r.items.filter((x) => x.revision < saved.revision));
      })
      .catch((e) => {
        if (!c.signal.aborted) setError(String(e));
      });
    return () => c.abort();
  }, [app, token, saved]);
  const signature = JSON.stringify([since, until, draft]);
  const page = sample?.signature === signature ? sample.page : undefined;
  const unchanged =
    saved &&
    (Object.keys({ ...saved.definition, ...draft }) as (keyof Definition)[]).every(
      (k) => (draft[k] || "") === (saved.definition[k] || ""),
    );
  const valid =
    Boolean(draft.field) === Boolean(draft.equals) &&
    (!draft.field || /^[A-Za-z][A-Za-z0-9_.]{0,127}$/.test(draft.field));
  const inRange = until > since && until - since <= 86400;
  const update = (key: keyof Definition, value: string) => setDraft((d) => ({ ...d, [key]: value }));
  async function run(action: "preview" | "save" | "rollback") {
    if (active.current) return;
    const c = new AbortController();
    active.current = c;
    setBusy(true);
    setError("");
    try {
      if (action === "preview") {
        setSample(undefined);
        const params = new URLSearchParams({ app, since: String(since), until: String(until), limit: "30" });
        if (saved && unchanged) params.set("filter", saved.name);
        else for (const [k, v] of Object.entries(draft)) if (v) params.set(k, v);
        const result = await apiGet<Page>(`/v1/logs/query?${params}`, token, c.signal);
        if (c.signal.aborted) return;
        if (saved && unchanged && result.query.filterRevision !== saved.revision) {
          setError(
            zh
              ? "此筛选器已被更新。请重新加载后预览当前版本。"
              : "This filter changed. Reload before previewing the current revision.",
          );
          return;
        }
        setSample({ signature, page: result });
      } else {
        const body = {
          app,
          name,
          expectedRevision: saved?.revision || 0,
          ...(action === "rollback" ? { revision: Number(revision) } : { definition: draft }),
        };
        const result = await apiPost<Saved>(`${base}/${action}`, token, body, c.signal);
        if (!c.signal.aborted) onSaved(result);
      }
    } catch (e) {
      if (!c.signal.aborted) setError(String(e));
    } finally {
      active.current = null;
      if (!c.signal.aborted) setBusy(false);
    }
  }
  const input = (key: Exclude<keyof Definition, "mode" | "stream">, label: string) => (
    <Field key={key}>
      <FieldLabel htmlFor={`${id}-${key}`}>{label}</FieldLabel>
      <Input
        id={`${id}-${key}`}
        value={draft[key] || ""}
        disabled={busy}
        maxLength={key === "field" ? 128 : 512}
        onChange={(e) => update(key, e.target.value)}
      />
    </Field>
  );
  return (
    <>
      <FieldGroup className="grid gap-4 sm:grid-cols-2">
        <Field>
          <FieldLabel htmlFor={`${id}-name`}>{zh ? "筛选器名称" : "Filter name"}</FieldLabel>
          <Input
            id={`${id}-name`}
            disabled={busy || !!saved}
            maxLength={64}
            value={name}
            onChange={(e) => setName(e.target.value)}
            placeholder="worker-failures"
          />
          {!saved && (
            <FieldDescription>
              {zh
                ? "以字母或数字开头，可包含点、下划线和连字符，最多 64 个字符。"
                : "Start with a letter or digit. Dots, underscores and hyphens are allowed; 64 characters max."}
            </FieldDescription>
          )}
        </Field>
        <Field>
          <FieldLabel htmlFor={`${id}-mode`}>{zh ? "匹配口径" : "Match mode"}</FieldLabel>
          <SelectControl
            id={`${id}-mode`}
            disabled={busy}
            value={draft.mode}
            onChange={(v) => update("mode", v)}
            options={modes.map((m) => ({ value: m.id, label: zh ? m.zh : m.label }))}
          />
        </Field>
      </FieldGroup>
      <details>
        <summary className="cursor-pointer text-sm">
          {zh ? "服务、文本及 JSON 字段条件" : "Service, text and JSON field conditions"}
        </summary>
        <FieldGroup className="mt-3 grid gap-4 sm:grid-cols-2">
          {input("task", zh ? "服务名（精确）" : "Exact service name")}
          <Field>
            <FieldLabel htmlFor={`${id}-stream`}>{zh ? "输出流" : "Stream"}</FieldLabel>
            <SelectControl
              id={`${id}-stream`}
              disabled={busy}
              value={draft.stream || ""}
              onChange={(v) => update("stream", v)}
              options={[
                { value: "", label: zh ? "全部" : "Both" },
                ...["stdout", "stderr"].map((v) => ({ value: v, label: v })),
              ]}
            />
          </Field>
          {input("contains", zh ? "包含文本" : "Contains text")}
          {input("exclude", zh ? "排除文本" : "Exclude text")}
          {input("field", zh ? "JSON 字段路径" : "JSON field path")}
          {input("equals", zh ? "字段等于" : "Field equals")}
        </FieldGroup>
      </details>
      <p className="text-sm text-muted-foreground">
        {new Date(since * 1000).toLocaleString()} – {new Date(until * 1000).toLocaleString()}
        {!inRange && (zh ? " · 请选择 24 小时以内的窗口" : " · Choose at most 24 hours")}
        {!valid && (zh ? " · 字段路径和匹配值必须成对填写" : " · Supply both a valid field path and value")}
      </p>
      <div className="flex flex-wrap items-center gap-2">
        <Button disabled={busy || !inRange || !valid} onClick={() => void run("preview")}>
          {zh ? "预览日志" : "Preview logs"}
        </Button>
        <Button
          variant="outline"
          disabled={busy || !page || !!unchanged || !/^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$/.test(name)}
          onClick={() => void run("save")}
        >
          {zh ? "保存筛选器" : "Save filter"}
        </Button>
        {versions.length > 0 && (
          <>
            <SelectControl
              ariaLabel={zh ? "历史版本" : "Filter history"}
              disabled={busy}
              value={revision}
              onChange={setRevision}
              options={[
                { value: "", label: zh ? "选择历史版本" : "Choose revision" },
                ...versions.map((v) => ({
                  value: String(v.revision),
                  label: `#${v.revision} · ${v.definition.mode}`,
                })),
              ]}
            />
            <Button variant="outline" disabled={!revision || busy} onClick={() => void run("rollback")}>
              {zh ? "恢复此版本" : "Restore revision"}
            </Button>
          </>
        )}
      </div>
      {revision && (
        <p className="break-all text-sm text-muted-foreground">
          {zh ? "将恢复的条件：" : "Definition to restore: "}
          <code>{JSON.stringify(versions.find((v) => String(v.revision) === revision)?.definition)}</code>
        </p>
      )}
      {error && (
        <Alert variant="destructive">
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      )}
      {page && (
        <div className="min-w-0" aria-live="polite">
          <p className="text-sm">
            {zh ? `预览 ${page.entries.length} 行` : `${page.entries.length} preview rows`}
            {page.page.hasMore && (zh ? "（还有更多）" : " (more available)")}
            {page.query.filterRevision && ` · #${page.query.filterRevision}`}
          </p>
          {page.entries.length > 0 && (
            <pre className="mt-2 max-h-80 overflow-auto whitespace-pre-wrap break-all rounded border p-3 text-xs">
              {page.entries.map((r) => `${r.observedAt} [${r.stream}] ${r.line}`).join("\n")}
            </pre>
          )}
        </div>
      )}
    </>
  );
}
