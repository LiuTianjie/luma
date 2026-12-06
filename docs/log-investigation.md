# Application log investigation

Use `luma app log-query` for retained historical logs and `luma app logs` for
current Nomad allocation tails and live streams. Historical reads require
the Observe log reader and VictoriaLogs. No new service or public port is needed.

```sh
luma app alerts my-app --format json
luma observe tasks my-app --since 1h --view events --outcome problem --format json
luma app log-query my-app --since 1h --errors --format json
luma app log-query my-app --since 2026-11-01T08:00:00Z --until 2026-11-01T09:00:00Z --task worker --contains 'request-id' --format json
luma app log-query my-app --cursor 'NEXT_CURSOR' --format json
```

## Saved filters

Use **Application → Logs → Saved filters** or the CLI. Preview an inline definition on a fixed window before saving. The preview and the saved query use the same reader. `failed` selects failed completion **lines**, including framework success with a reported business failure; `problems` also selects retrying completions. Neither proves final failure after all retries. `errors` is broader and keeps diagnostic evidence. The installed Observe image supplies the mode catalog; a new v1 mode needs no CLI, Control or Dashboard change.

```sh
luma app log-filter modes my-app
luma app log-query my-app --mode failed --since 2026-11-01T08:00:00Z --until 2026-11-01T09:00:00Z
luma app log-filter save my-app worker-problems --mode failed --expected-revision 0
luma app log-query my-app --filter worker-problems --since 1h
luma app log-filter history my-app worker-problems
luma app log-filter save my-app worker-problems --mode problems --expected-revision CURRENT_REVISION
luma app log-filter rollback my-app worker-problems --to-revision EARLIER_REVISION --expected-revision CURRENT_REVISION
```

Each app has up to 32 named filters with 10 retained revisions each. `mode`, `field`/`equals`, `task`, `stream`, `contains` and `exclude` can be saved. Conditions are ANDed; time, allocation, limits and cursors remain per search. Do not put secrets in literals. Use the actual current revision from `list` or `history`; conflicting edits are rejected. Restoring a different definition creates a new head. An unchanged definition is a no-op. Deleting a filter deletes its history. Pagination pins the revision; if retired, restart the search explicitly. A saved search never modifies default error matching, counts, alert rules or notifications.

## Component upgrades

First upgrade the existing **Observe `log-alerts` image** (backwards compatible `/sync` and `/preview`, plus loopback-only v1 log search on the same port 9109). Then upgrade **Control** for the authenticated bridge, app scoping, redaction, cursor and configuration storage. Update the Dashboard or CLI for the editor/commands; old CLI `--errors` works with the upgraded pair. A new Control with a missing/old reader reports unavailability, not empty data and not the old regex. Restart pre-upgrade error-search cursors. No SDK update, application redeploy, data migration or reingestion is necessary. On rollback, restore the prior Control before downgrading Observe. Edits within the supported catalog take effect on the next new search without deploying either component.

## API

`GET /v1/logs/query` requires the same authenticated deploy-token or Dashboard
session access as other Control reads. VictoriaLogs stays on manager loopback;
clients do not need Grafana credentials or direct storage access.

| Parameter | Meaning |
| --- | --- |
| `app` | Required exact application/stack ID |
| `task`, `allocation` | Optional exact task and allocation ID |
| `stream` | Optional `stdout` or `stderr` |
| `since`, `until` | Unix seconds, timezone-qualified RFC3339, or duration relative to now; defaults last hour |
| `contains`, `exclude` | Literal substring filters, not regex or arbitrary LogsQL |
| `errors` | `true` selects SDK failure/retry evidence, reported error levels and heuristically matched error text |
| `mode`, `field`, `equals` | Observe mode ID, optionally restricted to an exact JSON path/value pair |
| `filter` | App-scoped saved name instead of `errors`/`mode`/JSON conditions; other literal and scope filters intersect it |
| `limit` | 1–500, default 100 |
| `cursor` | Opaque next page; send only `app`, `cursor` and optional `limit` |

`GET /v1/logs/filters?app=APP` lists current versions; add `name` for history. `GET /v1/logs/filters/modes?app=APP` returns the live catalog. `POST /v1/logs/filters/{save,rollback,delete}` requires `app`, `name` and `expectedRevision`, plus `definition` for save or `revision` for rollback. All require management authentication.

Responses to log searches contain `source`, `app`, normalized `query`, absolute `range`, `entries`,
`returned`, `page: {limit, hasMore, nextCursor}`, `warnings` and `updatedAt`.
Each entry contains `observedAt`, `line`, `task`, `allocationId`, `stream`, `node`,
`app` and `truncated`. There is no duplicated legacy `logs` array or per-line cursor.
`returned` is this page's size, not a total match count. Common credential patterns
are redacted using the shared log sample sanitizer; arbitrary personal data is not.

Queries are scoped to one app, at most 24 hours, four concurrent backend reads,
five seconds of storage query time and an 8 MiB response. Cursor offsets stop at
10,000; narrow the window or filters to continue beyond that. Invalid parameters,
storage failure and timeouts are explicit errors, never successful empty results.

Pagination freezes the query window and uses deterministic observation-time sorting
with secondary keys. It is not an immutable storage snapshot. Late ingestion and
retention may change pages, and same-timestamp batches have no original line-order
guarantee. Identical lines are retained, not deduplicated. Time filtering refers to
collector observation time, not application timestamps embedded in the message.

`--errors` selects the Observe reader’s built-in `errors` mode, not a client regex or alert rule. It returns **lines**, not a count of failed tasks. Known SDK lifecycle events are matched by failure event, framework/business outcome or phase failure, not by queue names or other metadata. A successful framework result can still report a business failure. For problem executions use **Executions → Failures and retries**; use the task overview for counts of completed attempts. `stderr` is an output stream, not a severity.

To read traceback context, remove text/error filters and query the same task and
allocation around the observation time. Logs absent from collection or already
expired cannot be recovered by this API. Retention is configured by the observe
deployment, not by the CLI.

`luma app alerts APP` wraps `GET /v1/alerting/incidents?app=APP` with `limit`,
`cursor` and optional `status`. It preserves the existing incident IDs, evidence
summaries and links. A resolved incident is not proof of business-task recovery.

The [luma-logs skill](../skills/luma-logs/SKILL.md) provides the Agent workflow.
The query compiler uses the documented [LogsQL sort and offset pipeline](https://docs.victoriametrics.com/victorialogs/logsql/#sort-pipe).
