# Service log alerts

Dashboard → Observability → Rules → Service log matches. Select one application
(the Nomad job ID), optionally one task, and enter a case-sensitive text match,
an exclusion, or a JSON field/value pair. Conditions are ANDed. JSON fields use
dotted paths. Preview returns aggregate counts and one bounded log sample. It does not save or send a notification. A threshold of 4 means more
than 4 matching lines; threshold 0 means at least one. Count summary events, not
stack frames. Retried attempts are separate lines, not unique business failures.

Control stores the rule and reads small cached aggregates. `observe/log-alerts`
executes native VictoriaLogs queries, outside Control and outside SQLite locks.
Existing Control incidents, acknowledgement, silence, recovery and notification
outbox remain authoritative. These rules do not also send through Alertmanager.
Neither an observe outage nor an absent preview blocks deployments or heartbeats.

## Budgets and failure semantics

- Maximum 20 log rules, one application per rule, windows 60–900 seconds.
- One serial query, at least 2 seconds between queries, each rule at most once
  per 60 seconds (evaluation can take longer when all rules are busy). VictoriaLogs query timeout 1 second; client timeout 2 seconds.
- A single coalesced preview slot, at most one new preview per 10 seconds; previews
  share the oldest-first query budget, never run in Control request handlers. UI polling stops after
  50 seconds. Users may request again if pending.
- Aggregate responses and rule exchange are capped at 256 KiB, including at most
  16 source counts per rule. Control has a
  500 ms loopback timeout, independent of query execution. No log files, temp
  directories, disk caches, recording-rule files, volumes or background retries.
- Runtime root filesystem is read-only, bytecode disabled, memory limit 96 MiB,
  CPU scheduling share 50 MHz. Luma uses elastic CPU shares, not hard CPU quotas.
  VictoriaLogs remains the existing bounded-retention data store; query workload
  is bounded by scope, serial concurrency and deadline, not claimed zero-cost.
- Source coverage requires the shipper to catch up every allocation/stream for
  the selected task(s). Failed reads/exports and stale coverage make samples
  unavailable. Detected export loss or log rotation gaps keep the affected window
  unavailable until the gap ages out. Coverage state is capped at 2048 streams;
  over this limit alert coverage is unavailable. Statistics older than 150 seconds
  are ignored. Missing configured JSON fields are unavailable, not a zero count.
- No source logs in the window is unknown, not zero/recovered. Idle services can
  remain unknown; use a heartbeat or application metrics when silence is normal.
- Logs are counted by collection time, as in the existing shipper. They are not
  deduplicated events; delayed ingestion/restarts can distort a window. A quieter
  error window is not proof that lost business tasks were compensated.

## Delivery

Upgrade Control (API + bundled Dashboard) and redeploy `observe/` to install the
loopback-only log-alerts service on 9109 and updated shipper coverage endpoint.
Older observe installations return unavailable, never fabricated success. No
business application changes are required for text logs. No rules are enabled
by deployment; the operator creates rules and selects notification channels.
The optional `logQuery` field is preserved on rule edits and changes reset active
incidents, just like metric/threshold edits.

`luma/log_alert_rules.py` is the shared contract. The identical committed copy
in `observe/log_alert_rules.py` keeps the existing self-contained observe build
context (without uploading the repository); a regression check enforces equality.

First-version configuration is intentionally declarative. Arbitrary LogsQL,
unbounded regular expressions, cross-service queries and historical backfills
are not accepted by this API. Metrics-based SLO alerts remain the recommended
next step for high-value business completion and backlog monitoring.

## Incident evidence and application navigation

Application details include an Alerts tab. The central incident and rule views
also accept an application filter. Incident counts and pagination are scoped in
SQL using application indexes; global app rules remain visible in scoped rule
lists. Infrastructure alerts are not attributed to an app by a coincidental name.

The native aggregate selects at most three representative log rows with
`json_values(...) limit 3`. Structured task samples retain trace/span identity
before truncation. One additional batched lookup (1-second server deadline,
2-second client timeout) fetches matching `task.failure.detail` records in
the same app, service, allocation and execution, extending the window start by
60 seconds for boundary ingestion. Detail lookup failure never suppresses a
valid alert count.
Samples are redacted for common credential patterns and bounded to 512 UTF-8 bytes
of message text (head and tail), 900 encoded bytes per row. The 256 KiB rule/result
exchange cap, serial query schedule and 96 MiB worker limit are unchanged.

An incident replaces one bounded evidence snapshot only on a new breached sample;
no append-only sample history is created. Recovery keeps the last breached window.
Lists receive a single summary, while detail views read the saved snapshot from
SQLite without querying VictoriaLogs. Notifications include the same window,
counts, source and readable exception summaries, plus a link to the app's incident page.
The detail page separately reads the retained original stack for the exact
trace/span and message ID. Unavailable, missing and truncated evidence remain
explicit; retained logs can expire while the bounded snapshot survives. Opening
log search explicitly uses the recorded app/task and original time range, capped
at 100 initial lines. Deleted rules do not erase incident ownership or evidence.

These are log-line samples, not complete traces or unique business failures.
The arbitrary sample order and deduplication may yield fewer than three examples.
Logs in snapshots follow existing alert-history retention. Older incidents without
evidence show an explicit missing-evidence state; current logs are not substituted
for historical failures.


## Task failure semantics

Set `logQuery.mode` to `task_failures` for SDK tasks. This mode uses a fixed
predicate on `task.finished`: business `failed` OR execution `failed`, regardless
of framework success. Do not combine it with text/JSON predicates. The application,
optional service (`task`), window, severity, threshold and notification channels
remain configurable. Duplicate log delivery for the same trace/span is counted
once. Failure details, phases and producer publications do not increase the count.

Application failure ratios and task result tables use the same retained completion
records and deduplication. Failure wins over retry/cancellation; otherwise retries,
cancellations and unknown business states (including `needs_review`) are separate.
The ratio is failed / (failed + succeeded). No decided completions, unavailable
queries and response limits produce unknown, not zero. These are observed attempts,
not unique orders or guaranteed complete records; missing lifecycle emission or
expired/lost logs cannot be repaired from sampled spans. Framework-only tasks
without SDK completion logs remain unknown. Duration and activity still use metrics.
Subsequent successful retries preserve previous failed attempts.

The status page shows both app-wide incidents that were firing during the selected
window and current firing/pending counts. An alert's recovery means the condition
cleared, not that its failed business task was compensated.

Delivery requires Control/Dashboard and the independently deployed `log-alerts`
worker. Change SDK task failure rules to `mode: task_failures` after both are
updated; remove overlapping framework/text failure rules for the same instrumented
services. Keep producer failure and legacy non-SDK rules separately scoped.


For prebuilt-image Compose deployments, maintainers can publish just this worker
from an already validated immutable Luma release tag with
`gh workflow run addon-images.yml --ref v0.2.38 -f image=luma-observe-log-alerts`. It publishes
`ghcr.io/liutianjie/luma-observe-log-alerts:v0.2.38` (`linux/amd64,linux/arm64`) without changing other Observe images.
Deploy it through the recorded Compose workflow; publishing an image does not
upgrade a running stack or enable/change rules.

## Expiring source silences

Incident details offer 1, 6 and 24 hour source silences. The incident list shows
active scopes and expiry times, with an option to resume early. A matcher contains
the rule ID, actual target and exact source identity: SDK `attributes.task.name`,
the collected service `task` label for ordinary logs, or the metric rule's task,
service or target. Luma has no registry of business tasks, orders or payment codes.

Source counts come from the full native aggregation, independently of the three
display samples. At most 16 identifiable sources are exchanged per rule. Remaining
unidentified or overflowing matches stay eligible for notification. Silences filter
notification counts and samples, while raw measurements still determine recovery.
A different unmuted source bypasses another source's repeat interval. Expiry or
early removal resumes notifications on the next fresh evaluation. Matchers survive
recovery and recurrence within the same scope; changing rule conditions clears them.

### Feishu card actions {#feishu-source-actions}

Enable card actions in Notifications → Edit channel and save the Feishu app's
Verification Token and Encrypt Key. Credentials are never returned by the API;
channels using the same App ID share callback settings. In Feishu's developer
console, select callback delivery to your server, enter the displayed
`https://<Control domain>/v1/alerting/feishu/callback/<App ID>` URL, subscribe to
`card.action.trigger` and publish the configuration as required by Feishu.

New firing/reminder cards offer duration buttons for up to three exact sources.
Group members can silence a source from their alert group's card. Requests verify
the app, signature, timestamp, chat and persisted action capability; duplicate
callbacks are idempotent. Only the clicked card is updated with the silence expiry.
Recovery is a separate new card carrying the same incident ID, so it remains visible
in a busy group. Dashboard management APIs retain their existing authentication.

Deploy matching Control and log-alerts versions for log source actions. Older
aggregators keep notifying without deriving scopes from sample text. Configure the
callback credentials and Feishu subscription before using new card buttons; existing
cards retain their incident links for dashboard actions.
