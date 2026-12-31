# Agent telemetry queries

Agents and the owner query the `telemetry-event.v2` log through one reader,
`lu_machinery/telemetry/query.py`. The Monitor serves it under `GET /api/telemetry/v1/*`; the CLI reads the
same local files. Every answer is one JSON document (`telemetry-query.v1`) with `caller_scope`, the `scopes` read,
`freshness.events_last_ts`, `denominators` (events read and considered, per-scope drop and emit-error counters in
`log_loss`, `log_complete`) and `provenance`. A `null` value means unknown, never zero.
The drop and emit-error counters are lifetime totals per scope; `log_loss.<scope>.last_loss_at` dates the latest
one. An answer with a `window` is complete for a scope when it has no loss or its latest
loss is older than the window, and counting had begun by the window's start (the scope's first successful write
creates its counters). A scope with no counters file yet reads as unknown (`null`): a drop the reserve refused
before that first write could not be counted. A `reserve` drop means the state filesystem's free space fell below the event log's
reserve (10% of the filesystem, at least 5 GiB): free space on that filesystem to stop it.

## Who sees what

| Caller | Reads | How it is decided |
| --- | --- | --- |
| Trusted local caller | `events/public/` and `events/private/` | The request passes the shared local body-read guard: bound loopback listener, direct loopback peer, exact `Host`, no `Forwarded` or `X-Forwarded-*` header, same-origin browser headers. |
| Everyone else | `events/public/` only, re-classified against the fleet registry | Default. |
| CLI `--scope public` (default) | `events/public/` only | |
| CLI `--scope all` | both scopes | For a caller that already holds read access to the state root. |

No header, parameter or bearer a caller writes widens its scope. A public caller asking for a private, unclassified
or unknown task, run or PR gets the same `404 {"detail":"not_found"}` (CLI exit 3), and public aggregates are
computed from public events only, so a private settlement changes no public answer. Legacy v1 lines
(`events/YYYY-MM-DD.jsonl`) are never read. Answers carry typed codes and bounded fields only: no error text,
stderr, paths or parameterized test ids. Never paste a `--scope all` answer into a public repository, issue or PR.

## Recipes

Run the CLI from a machinery checkout with the project interpreter; `--batch-state <dir>` reads another store.
The global options (`--scope`, `--batch-state`, `--junit-root`) go before the subcommand.
Use `--host-id <opaque-id>` after `trace`, `work-item`, `errors` or `capacity` to select the server that emitted the
event. The separate `telemetry.process_report` command accepts the same option. For example,
`.venv/bin/python -m lu_machinery.telemetry.query errors --hours 6 --host-id unknown` selects events with no server
attribution, including older events with no `host_id` field. The equivalent Monitor query parameter is `host_id`.
Emitters use the `host_id` of the host binding, else the Fleet launcher identity: `LU_MONITOR_HOST_ID`, the
occupancy self-mapping, or the main Linux server when no mapping is configured. A run placed on a placement server
exports that server's name. The field identifies where the telemetry record was emitted, including for CI events
about work that ran elsewhere, with one exception: the settlement and review events of a placed task name the
placement server it ran on (the task record's `placement.server`, also recorded as `server`), although main writes
them. Dispatched task records carry `server` (`main` or the placement server).

| Question | CLI | Monitor route |
| --- | --- | --- |
| Which tasks were active recently? | *(Monitor UI picker)* | `/api/telemetry/v1/tasks?hours=24&limit=200` |
| What is my task's ticket, which stage failed, and which records did it write? | `.venv/bin/python -m lu_machinery.telemetry.query trace <task-id>` | `/api/telemetry/v1/trace/<task-id>` |
| What happened on this ticket or PR? | `... query work-item --ticket owner/repo#N` or `... query work-item --repo <key> --pr <N>` | `/api/telemetry/v1/work-item?ticket=owner%2Frepo%23N` or `/api/telemetry/v1/work-item?repo=<key>&pr=<N>` |
| What failed recently? | `... query errors --hours 6` (or `--since <ISO time>`) | `/api/telemetry/v1/errors?hours=6` |
| Did CI observe the reviewer's trigger, or is the path uncovered? | `... query triggers --repo <fleet key> --pr <N>` | `/api/telemetry/v1/triggers?repo=<key>&pr=<N>` |
| Which exact test failed in this CI attempt? | `... query --scope all tests --repo <key> --run-id <id> [--run-attempt <n>]` | `/api/telemetry/v1/tests?repo=<key>&run_id=<id>` |
| Did the deploy regress? | `... query deploy-check --deployed-at <ISO time> --live-revision <sha> [--expected-sha <sha>]` | `/api/telemetry/v1/deploy-check?deployed_at=<ISO time>` |
| Was my dispatch refused for capacity? | `... query capacity --task-id <id>` or `--hours 24` | `/api/telemetry/v1/capacity?task_id=<id>` |
| Where did delivered tasks spend their run: queue, review, CI or authoring? | `... query --scope all stage-aggregate` (default `--hours 168`) | *(CLI only; per task: `runs` in `trace`)* |

How to read the answers:

- **trace and work-item.** The timeline includes settlements, review rounds, CI, merge groups and the merge.
  A task lookup starts with its recorded ID or the requested ID on a refusal. It follows recorded ticket,
  PR and span links. Use the qualified issue ticket for all its recorded PRs, or use a fleet repository
  key and PR number for one PR. A shared trace ID or a similar task name is insufficient evidence.
  `stages` holds the latest outcome per stage. `failed_stage` is the first stage whose latest outcome is
  `failed`. Earlier outcomes remain in the timeline. `unknown_reasons` explains missing joins or stages.
  A PR association (`binding`) can be known while the Actions attempt (`ci_binding`) is unknown.
  A legacy record with no ticket or PR can still have a task timeline. If you know the PR number, query the PR
  directly for its recorded history.
  Each timeline page is ordered oldest to newest. The first page shows the newest events. Use
  `next_offset` as the route's `offset` or the CLI's `--offset` to see older ones.

  `ticket` names the task's GitHub issue as `owner/repo#N`. `ticket_url` links to the issue, which holds the
  Definition of Ready and Definition of Done. Dispatch takes the reference from `--task-card` or, when the
  flag is omitted, a `Card: owner/repo#N` line in the brief. The dependency gate runs only for the explicit flag.
  A file passed to `--task-card` supplies dependencies and yields an unknown ticket.
  A review inherits the ticket from the author task attributed to its pinned head when that record has one.
  Settlement and review round entries carry their ticket in `timeline`. A dispatch with no issue uses `"none"`.
  Earlier events or an unreadable reference give `null`.

  | Event | Fields |
  | --- | --- |
  | `task.settled` | `repo` and integer `pr` identify the PR when known; `pr_source` says where it came from: `dispatched` (the PR the task was dispatched for), `merged_delivery` (its verified merged delivery) or `opened` (either an open `--pr-scope` delivery with no `delivery_merge_sha`, or the one PR the task opened from its branch in any state, so an author run joins its PR while it is open, closed or merged by a successor). `opened_prs` lists the PRs the task opened from its own branch since it started (empty when none); it is null when the settlement could not read them (`opened_prs_lookup` in the task record) and on runs settled before it was recorded. `requested_task_id` is the ID supplied to a refused dispatch. `delegated_children` holds the known live child IDs when visible to the caller. `settle_cause` holds the typed cause, including `orchestrator_orphaned_children`. For a run that started and did not deliver it is the dispatcher's own code from the record's error, for example `changes_report_missing_or_invalid`, if that code is in the closed list `_ERROR_CODES` in `telemetry/emit.py`; any other error text gives null. |
  | `ci.result` | `repo`, integer `pr`, and `head_sha` identify the PR and its head. `ticket` names the issue when resolvable, `page` the content page (`<kind>/<slug>`) when the tasks named by the head commit agree on one. `binding` is `exact` when the run ran this head and its `pull_requests[]` names this PR alone. It is `by_head_sha` when the run ran this head but the list is unreadable (missing, not a list, or with any malformed row) or names this PR with others. Otherwise it is `unbound` with a `binding_reason`. The keeper writes no event for a readable list that excludes this PR, including an empty one. |
  | `merge_group.result` | `pr` is a list of PR numbers for the candidate's observed queue ref. `head_sha`, `ticket`, `page`, `binding`, and `binding_reason` describe that association. `receipts` names candidate membership, and `blamed_pr` identifies a PR when the evidence attributes a failure to it. |

  `records` groups everything the task wrote by its `task_id`, in four kinds: `events`, `metrics`, `logs` and
  `traces`. Each kind has a `state` and its `sources`:

  | Kind | Sources |
  | --- | --- |
  | `events` | `telemetry_v2` (this log: `count` and `by_type` of the events naming the task, `linked` for the PR, review and CI events joined to it; `missing` when only a child's review names the task), `telemetry_v1` (the legacy event files), `primary_integrity` |
  | `metrics` | `model_stats` (the settlement row; `latest` gives its status, times, duration and tokens), `review_publications`, `verdict_receipts`, `finding_outcomes`, `api_usage` |
  | `logs` | `stdout` and `stderr` (the task's own log files) and `sources.<run_nonce>` (a run's Sources relay capture); file `count` and total `bytes` only, never text or locations |
  | `traces` | `trace_context`: the trace and span IDs on the task's settlement and review events |

  A source is `present` (with a `count` or `bytes`), `missing` (`no_store`, or `no_record_of_the_task`), `unknown`
  (`store_unreadable`, `store_oversize` past `QuerySettings.ledger_max_bytes`, or `unparsed_lines_name_the_task`) or
  `withheld` (`trusted_scope_only`: public callers read only the public v2 log). A kind is `present` when any source
  is, else `unknown`, `withheld` or `missing`, in that order: missing data is never an empty list or a zero.
  A refused dispatch looked up by the ID its caller requested is stored under the refusal's own `task_id`; both
  IDs are searched.
  `ci.result`, `merge_group.result` and `pr.landed` are PR records written by the keeper and closeout. They carry no
  `task_id` and join a task through its recorded span and PR, as in `timeline`.

  Trusted local traces also read the issue's canonical lifecycle ledger when available. Each
  `acceptance_criteria` entry gives the criterion ID, due state, and state at the latest reconciliation.
  `evidenced` means all required evidence types were valid in that reconciliation. `pending` means some were
  missing. `not_applicable` comes from the criterion's policy, and `unknown` means no usable reconciliation was
  available. Public callers and traces without a readable ledger get `null` for `acceptance_criteria`. With
  `--batch-state <dir>`, the CLI looks for the ledger under the parent of `<dir>`.

  Each settlement entry also says which part of the run was slow. The task record and its settlement event carry
  five UTC stage times: `requested_at` (the dispatch began), `admitted_at` (its slot was admitted), `running_at`
  (its provider first started), `provider_exited_at` (its last provider launch ended) and `finished_at` (it
  settled). `run_stages_s` gives the seconds between consecutive times: `admission`, `setup`, `execution` and
  `closeout`. `slowest_run_stage` names the longest of the four, and only when all four are known. A stage with
  either end missing (a record from before these times existed, a run refused before it started, a supervisor that
  died) or ending before it starts (a clock step) is `null`: unknown, never zero.
  `runs` splits each delivered run's execution (`running_at` to `provider_exited_at`) further. `spans` holds the
  raw spans of its delivered PRs as observed: `queue` stays (merge-queue entry to exit), `review` runs (a reviewer
  task pinned to the PR, from its dispatch request to its settlement, with its round and verdict) and `ci` attempts
  (an attempt's own start to its completion). `stage_seconds` is additive. Each span is clipped to the execution,
  and every instant goes to one stage, in the order queue, review, CI. The rest is `authoring_other` (the author's
  work, local checks and anything else), so the four totals sum to `execution_s` (`reconciliation_delta_s`).
  `slowest_stage` is the largest clipped total. Missing, open-ended or conflicting evidence makes that stage, every
  later stage in the order and the remainder `null` (`unknown_reasons` says why), and `split_state` is then
  `incomplete`. Examples: no `pr.landed` record, a reviewed head without a recorded CI attempt, or a review child of
  a task that ran twice which does not name the run that dispatched it, or a review verdict on the PR whose review
  run is not visible and that was not published before the run began. CI history is recorded only when every
  candidate run is classified: a malformed run, a listing that is partial, duplicated or contradicts its own
  filters, a CI Gate check that does not name the run fetched for it, or a run inside the PR's branch, repository
  and lifetime that names another PR, makes CI unknown; only a run outside those bounds is skipped as foreign.
  `split_state` is `legacy` for a run settled
  before delivery was recorded and `no_delivery` for a run without a merged PR. The split uses the merged PRs
  the dispatcher verified at settlement and the PRs with a unique `opened_prs` receipt and a matching
  `pr.landed` receipt in the same repository. The opener's execution bounds still apply when a successor or
  keeper lands its PR. A dispatch target, ticket or shared branch alone gives a run no delivery credit.
  Reviews dispatched by an active author run can carry `review_author_span_id`. The dispatcher matches the
  inherited trace context to that run's record. A review that the relay starts for a writer placed on another server
  carries that writer's trace too. In public events the link requires a confirmed public author
  in the same repository. Public review events still redact the parent's nonce. A review dispatch refused before admission still
  carries its recorded request time. When the request time is unavailable, the review span stays unknown.
  `pr.landed` is written once per merged PR by
  `merge_closeout --apply`, from the PR's own timeline and the PR CI workflow's run attempts on its branch, so heads
  superseded between keeper passes are covered. The PR CI workflow is the one with the CI Gate check. Where the final
  head has no such check, it is every workflow that `required_workflow` in `fleet_repos.yaml` names for the
  repository, and CI stays unknown unless one of them ran on the final head. When a landing has more attempts than its
  event may carry, attempts that others of the same head cover end to end are left out; the CI time stays the same.
- **errors.** `failures_by_stage` and `failures_by_code` count failures using recorded typed causes.
  `review_outcomes` counts approved, changes requested and unrecorded verdicts. `delegated` counts
  turns with recorded `delegated_children` or the typed `settle_cause` `orchestrator_orphaned_children`. A review verdict or delegation
  contributes no failure. A legacy `no_deliverable` settlement without a recorded cause counts as unknown.
  See `unknown_by_reason` for the missing evidence. A failed merge queue candidate counts once in errors.
  The task and work-item views show unknown attribution for a PR when the result does not name it as the cause.
  `accounting` partitions every event in the window into normal/delivered events plus five disjoint non-ok
  buckets (`failed_work`, `recovered`, `refused`, `cancelled`, `reporting_faults`) with `unaccounted: 0`.
  `work_health` groups started failures, recovered items, refused starts (once per logical task with try count
  and whether it started later), cancelled work, unknown outcomes, and missing traces.
  On `GET /api/telemetry/v1/errors?view=monitor`, Monitor adds a `monitor` projection with configured project
  attribution (`config.monitor_projects()`, flagging repository/ticket mismatches rather than guessing), safe
  plain-English descriptions, recorded task-record ownership (trusted local callers only), delivered-work
  `stage_timing` from `stage-aggregate`, `token_freshness` reusing `TokenDataStale` copy (never inferring
  freshness from the absence of an alert), and unrelated firing alerts from `ops_router`. Any other `view`
  value returns `422`.
- **tasks.** The first page defaults to 200 rows. Supply `limit` from 1 to 200 and an optional nonnegative
  `offset`. To continue, use `next_offset` and pass `page_until` back as `until` with the same `hours` or
  `since`. For example, the next request is
  `/api/telemetry/v1/tasks?hours=24&offset=200&until=<URL-encoded-page_until>`.
  `total_tasks` counts all matching tasks, `tasks_truncated` indicates the response has fewer rows than
  the total, and a null `next_offset` ends the listing. The time bound excludes later events, including
  new settlement writes for existing runs. Start a new listing if retention changes during paging.
- **stage-aggregate**: delivered tasks in the window (default `QuerySettings.stage_window_hours`, 168).
  Direct delivery counts at settlement. Delivery joined through an opener receipt counts once the opener
  has settled and the PR has merged. Each task counts once, by its delivering runs. `complete_splits` counts
  tasks whose every delivering run split
  completely; per stage, `known`/`unknown` counts and nearest-rank `p50_s`/`p95_s` over known tasks.
  `landed_prs` counts the retained GitHub-backed landing receipts by merge time. `unmatched_landed_prs`
  counts receipts with no verified task delivery or unique opener, with details in the bounded
  `unmatched_landings` list. The task denominator flag `denominator_complete` is false while the window has
  legacy settlements whose eligibility cannot be established.
- **triggers**: per reviewed head, `observed_trigger` (an exactly bound CI attempt, or a merge group blaming this
  PR, failed), `exact_pass`, or `missing_coverage` (no exact CI evidence at that head: missing, ambiguous, stale or
  pending). Missing coverage is never a pass. `candidate_only_failures` counts merge-group failures that named no PR.
  `ci.result` events come from the merge-queue keeper (`lu_machinery/orchestration/merge_queue_keeper.py`, both
  `--report` and `--apply`), one event per completed CI Gate run attempt of an open PR head, except a run whose
  readable `pull_requests[]` excludes that PR (including an empty list), which it skips. In a repository with a merge
  queue the keeper does not read a draft or a PR on hold that is neither queued nor armed, so a head that was replaced
  before the PR left that state has no event. PR association is `exact`
  only when the list names that PR alone and the run's head matches the PR's. With a matching head, a list naming
  that PR with others, or an unreadable list, gives `by_head_sha`: `ci_binding` is `ambiguous` and the conclusion
  is `unknown` (a cancelled run stays `cancelled`). Ownership remains unknown unless the task attributed to the
  head names the same PR and head.
  A repository with no keeper running for it has no `ci.result` events. `triggers` answers `not_found` for a PR
  with no events and `missing_coverage` for a head known from review. Recorded events remain readable throughout
  retention.

  The attempt also needs the tested commit and its own job list before `ci_binding` can be `exact`. Product
  CI outcomes remain unknown until the product's CI Gate publishes the `ci-tested-commit` notice.
- **tests**: `failing_tests` holds `file::[Class::]test_name` ids with `[...]` parameters stripped, from the
  attempt's own JUnit (default: the newest recorded attempt). `evidence` is `exact_attempt_junit`,
  `missing_junit` (the run id is then in `queue_missing_junit_run_ids`: no JUnit is not zero failures) or
  `unbound_attempt`. A failing id that is not a repository-relative `file.py::name` (an absolute or `..` path, a
  malformed name) is never served and is counted in `unrecognized_failing_ids`. On observing an exact failed
  PR CI attempt, the merge-queue keeper stages supported JUnit from the targeted test jobs and any failed
  pytest shards into `<batch_state>/telemetry/junit/<repo>/<run_id>/<run_attempt>/*.xml`.
- **deploy-check**: the route reads the live `service_code.commit_sha` itself (the CLI takes `--live-revision`
  from `GET /api/health` or `lu_build_info{revision}` on `/metrics`). The baseline is the equal-length window just
  before `deployed_at`, over the same scopes and event types (settlements and CI and merge-group attempts; review
  verdicts are not service health). `verdict` is `regression` (higher failure rate after, with at least
  `min_samples` judged events in each window), `no_regression`, `insufficient_data`, or `unknown` when the live
  revision is unknown.
- **capacity**: `constraint_recorded` (a typed `never_started_reason` such as `admission_capacity`), `admitted`,
  or `unknown` (the reason was present but unreadable). With no settlement in the window the counts are `null` and
  `state` is `unknown`.

Exit codes of the CLI: 0 answered, 2 malformed arguments, 3 not found, 4 telemetry unreadable (for example a
symlinked scope directory; the route answers `503 telemetry_unavailable`). Arguments are checked before the log is
read, so malformed query arguments return 422 or exit 2. Requests that arrive during two active scans wait
for a scan slot. The scan pool is separate from the Monitor request worker pool.

## Memory in admission snapshots

The task record's `admission.worker_mem_reserve_basis` describes the incoming worker.
`test_slot_mem_gib` and `test_slot_mem_basis` describe one test slot. A measured basis gives the percentile,
sample count and window, even if the price equals the configured fallback. With lock accounting,
`test_slot_mem_charge_bytes` gives the effective charge, which can stay higher while earlier locks survive.
Missing or null fields provide no evidence of a charge. Older snapshots remain readable.

## Traces of a content page

The spans of a task, a review verdict, a CI result and a merge-group run carry `lu.page` (`<kind>/<slug>`) when the
task belongs to a content page, so one search for `lu.page` finds them all. A task gets its page from `--page` or the
`Page:` line of its brief, a review also from the task whose change it reads, and a CI or merge-group result from the
public tasks that the tested head commit names. A review, CI or merge-group span whose task's trace may not be named
stands in a trace of its own. A merge that went through is on the task's span (`lu.merge_sha`): the keeper records
only failed merge-group runs. A message sent through `fleet_comms channel publish` carries the page of the sending
task as `Page` in its provenance.

## Permanent history of a content page

Telemetry and messages are deleted after 30 days. What was done to a page stays in
`batch_state/page-history/<kind>/<slug>.json` (`page-history.v1`): its tasks, review verdicts and messages, one row
per event. The dispatcher adds a task when it settles, and the page collector adds on each refresh what telemetry, the
task records and the message store still show. Rows are added or completed, never removed. The nightly backup keeps
the directory.

`GET /api/state/page/v1/<kind>/<slug>` shows it: recorded tasks and verdicts stand among the page's own, and
`history` holds the messages, private tasks without their names, and the state. `state: fault` names in `reason` why
the record could not be read or written: `record_damaged`, `record_unreadable`, `record_too_large`, `lock_busy` or
`record_not_written`. A record that cannot be read is never overwritten; restore it from the backup.
`messages_reason` says that the message store could not be read. A record holds no secrets, server paths or private
tutor texts, and of a private task only its id, times and status.

## Test runs in task spans

`lu.tools.tests.runs` counts commands with evidence of a test call, once per command. A zero exit from
a simple `&&` chain establishes that the guarded runner was reached. A runner-specific summary can also
confirm a single call. A failed chain alone does not distinguish a failed prerequisite from a failed test.
An unconfirmed call contributes only to `lu.tools.tests.unparsed_runs`, with no runner name or test totals.
This counter also includes confirmed runs with unreadable results, so it can exceed the run count.
`lu.tools.commands_skipped` tracks parser size limits.

## Weekly process report

The daily improvement loop's data pack (#1880, #1938):
`"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.telemetry.process_report --scope all` (`--json` for the document,
`--prom-out <file>` for Prometheus gauges, `--until <ISO time>` within the last 7 days). The Monitor route is
`GET /api/telemetry/v1/process-report`.

- **Decisions due** (text output with `--scope all` for all servers) comes first. It lists each active warning and each
  failure group of the last 24 hours that has no row in the table of card #2897, or whose date has passed. A row
  starts with the key in backticks (`` `AlertName` `` or `` `run:cause` ``) and ends with the owner and an ISO date.
  Decide each line the same day: repair it, change a wrong limit, or name why it stays. `UNKNOWN` names a source
  that could not be read. The daily timer sends this report to `claude-cto`.
  From seven days before the model catalog's review expires, a line names the last day and the owner, because no
  release can be installed after it; it goes away with the release that holds the new review.
  Below it stand the dashboard readings that got clearly worse: the last day against the 7 and the 30 days before, with
  size and owner. Readings, limits and the reason for the limits are in `lu_machinery/config/health_round.yaml`; a card
  row that starts with `` `reading:<key>` `` names the owner.
- **Review safety filters.** The all-server text report counts reviews ended by each provider's safety filter in the
  24 hours ending at `until`. It counts each refused attempt and credits the first completed retry on the same
  repository, pull request or branch, and head once. A day without a recorded refusal has no line. Older records
  with an unnamed error cannot identify a safety filter. An unreadable task store leaves the count unavailable.
- **Weeks.** This week is the 7 days ending at `until` (default now); last week is the 7 days before. Each metric
  shows both weeks, the change, and per week its `denominator`, `known` items and `unknown_share`. `null` is
  unknown, never zero, and an unknown item never counts as a success.
- **Metrics.** Lead time from the delivering run's dispatch to merge (p50, with p95), review rounds per merged PR
  (the recorder's round number), first-pass review approval (by task family and risk tier), PR CI failure rate
  (failures split into failing test node, confirmed infrastructure, named check, or unknown when evidence is
  missing), merged PRs that re-entered the merge queue (an ejection or a deliberate dequeue; the timeline records
  no cause), the share of
  delivered tasks with a complete stage split (unknown while the window holds runs the reader cannot classify), and
  worker outcomes (done, no_deliverable, failed, timeout and the other terminal statuses). Each metric's
  `definition` names its source and what counts as unknown (for `lead_time_p50_s`, the delivering run's
  `delivery_prs`, falling back to a unique `workspace-write` `opened_prs` run when the task settled before
  merge). The `gaps` map remains available for readers of earlier reports. `merge_queue_ejections` was removed
  with a recorded reason under `removed_metrics` because `merge_queue_reentry_rate` covers merge-queue stability
  with a complete `pr.landed` queue-timeline denominator and includes `failed_merge_group_attempts` in its
  detail. A missing ledger or event log is a withheld metric with a reason, never an empty week.
- **Review quality (#1966).** Read these four unranked measures beside first-pass approval. Each reports
  `detail.numerator`, the total denominator and the unknown share. The rate divides by known items only.
  All four need the trusted all-server view and use distinct `pr.landed` deliveries by repository and PR.
  - `later_round_findings` counts merged PRs with findings on a head after the first published review.
    `detail.findings` counts those findings, including nonblocking findings recorded on approvals.
    A repeat publication of the same review on the same head counts once. A missing review history or
    missing later counts leave the PR unknown unless a later finding is already known.
  - `confirmed_real_share` counts fixed findings among those with a checked real or refuted label by
    the end of the week. A label must match the published task, repository, PR, finding, head and run.
    Contested, dismissed and unlabelled findings remain unknown. A verdict label or a changed file
    cannot establish an individual finding. The denominator uses structured priority counts or the
    recorded finding IDs where those counts are absent. `detail.prs_without_counts` gives the number
    of PRs with missing review counts, whose missing findings cannot be enumerated.
  - `rework_after_merge` and `revert_after_merge` count PRs separately for repairs and reverts. Each
    weekly cohort contains merges whose 14 days of observation end in that week. The report reads
    local first-parent `origin/main` history once per delivering repository. It counts a named PR in
    a fix or revert title, an explicit link such as `Fixes PR #42` or `Reverts PR #42`, a fix naming
    `finding <review-task>:<finding-id>` from a published review, or a Git revert naming the merge SHA.
    Multiple hits of one kind count once. These links indicate follow-up work. They cannot establish
    defect causality or capture unnamed repairs. A missing merge or a tip short of the deadline leaves
    a delivery unknown unless there is a positive link. `detail.recent` shows hits so far for PRs
    merged in the report week itself. Other recent deliveries remain unknown. The report withholds
    week-over-week change when retention cuts into either cohort.
- **Daily counts (#3325).** For each of the last 7 completed UTC days the log still holds, `daily_outcomes` has the
  false failures and the refused starts. A false failure is a write run that settled other than `done` or `cancelled`
  although every pull request it opened had merged by then. `merged_part_or_later` counts the runs of which only some
  had merged, or merged after the end or at an unknown time. The report uses the landing event's merge time when
  available and falls back to the verified time carried by the run's settlement event. `refused_starts` over
  `refused_jobs` shows how often callers submitted the same task again. The days start with the first one of which every scope still has
  a segment. An earlier day is shown only if one of its runs remains. The counts are minimums (`complete: false`) for
  those earlier days, when the log lost events that day or later, or when a qualifying run opened a PR with no
  retained merge time. Without verified delivery, a PR that never merged and one whose landing aged out look
  identical. Neither supplies evidence for the merge counts.
  Not covered: a task that delivers only a reply, and one that only finished another task's pull request. Only the
  trusted caller gets them.
- **Sources.** Telemetry metrics read the event log. First-pass approval and worker outcomes read the durable
  model-stats ledgers, which mix private repositories, so only the trusted caller (`--scope all` or the local
  Monitor caller) gets them. Everyone else gets `null` with `trusted_scope_only`.
- **Partial weeks.** Both weeks fit within the 30 UTC dates the log retains. Each week's `retained_share`
  measures how much of its window falls within the age limit. If the cutoff falls inside last week, the report
  compares the retained part with the same span of this week using `matched_window`
  (`change.basis` is `matched_retained_window`, with the compared `values` and `known`).
- **Bottleneck.** The top bottleneck is the flow metric with the largest adverse change (`adverse_score`: the
  change in the bad direction over last week's value, or over a per-unit floor when last week is near zero), among
  metrics with at least `min_samples` known items in both compared windows. Data-quality and gap metrics are never
  ranked, and telemetry metrics are not ranked while the event log reports dropped events. Bounds live in
  `ReportSettings`.
- **Delivery.** A host timer delivers the rolling 7-day report to `claude-cto` through
  `lu_machinery.fleet_comms channel publish cto -` and writes the gauges with `--prom-out` for
  the host textfile collector. The CTO skill's daily learn step reads it each day and sends a
  short weekly summary to the owner on Sunday.

Exit codes: 0 report written, 2 malformed arguments, 4 telemetry or a ledger unreadable, or `--prom-out` not
written. The route answers 422 and 503 for the same cases.

### Tokens spent on lost work

The model-stats token report and `lu_tokens_waste` count a failed run's tokens as waste only when its work was lost.
The end status alone does not say that. Each failed run falls in one group:

| Group | Runs | Where it shows |
| --- | --- | --- |
| Used | A commit trailer, a verified delivery, a published verdict or a merged pull request it opened shows the work was used. Also a planned handover (`orchestrator_handoff`), an ordered and delivered report (`counts_as_lost: false` from `task_record_causes.counts_as_lost_work`), and a coordinator turn with a child that finished. | its ordinary work type |
| Undecided | A pull request that has not merged, a reply without a commit of its own, a coordinator turn whose children are unknown, or no retained public settlement event. | `by_work.undecided`, `work_type="undecided"`; never waste, never zero |
| Lost | Everything else, by `waste_class`: `not_pushed`, `commits_missing` (on the second server), `landing_refused`, `stopped` (timeout, cancel, crash, rate limit), `other`. | `lost_by_cause`, `lu_tokens_waste` |

The log keeps settlement events for up to 30 UTC dates including today. Runs whose settlement events have
aged out stay undecided. An undecided run moves to used when its pull request merges.
`supplemental_review` stays a waste class of its own.

### Improving from the report

Anchor the loop on DORA's flow and stability metrics plus first-pass review approval, following the
[DORA metrics guide](https://dora.dev/guides/dora-metrics) (improve the biggest constraint, keep
metrics in tension, never turn a metric into a quota) and blameless source fixes (Google SRE book,
ch. 15, *Postmortem Culture*):

- **Metrics and counter-metric pairs:** Anchor on DORA's flow and stability axes using only
  series with a recorded denominator: lead time (`lead_time_p50_s`) paired with PR CI failure
  rate (`ci_failure_rate`); delivery throughput (the week's merged count—`lead_time_p50_s`
  denominator, or `/7` for merges per day) paired with merge-queue re-entry
  (`merge_queue_reentry_rate`); first-pass review approval (`first_pass_approval_rate`) paired
  with review rounds (`review_rounds_per_merged_pr`); and worker done rate (`worker_done_rate`)
  paired with `lead_time_p50_s` or `ci_failure_rate`. Check later findings, confirmed-real share,
  repairs and reverts before interpreting higher first-pass approval as improvement. Recovery time
  (time-to-restore) still lacks a recorded denominator.
- **Daily check:** Every day read the rolling 7-day process report and 24-hour errors/capacity,
  check every open improvement item (`IMP-` in CTO driver state) against its baseline, target,
  direction and counter-metric (reached: close with evidence; moving or inconclusive: keep with a
  new check date; landed with no effect after two daily reads: revert, drop or replace), pick the
  biggest constraint when under cap, and dispatch its fix the same day. A worker's question or stop
  that names two disagreeing texts, or one that is out of date, is a finding too: delete the wrong
  text the same day, in every repository that repeats it. Sunday is a short weekly summary for the
  owner.
- **Guardrails:** (1) at most 3 open improvement items; a new one waits until one closes; (2) each
  item names one existing outcome metric, a target and a counter-metric—never improve telemetry
  for its own sake (a data gap qualifies only when it blocks a decision on a real item), and
  targets are CTO check values only, never quotas in worker or reviewer briefs; (3) improvement
  work uses at most about one worker slot in five so product work (lessons, word cards, KubeDojo)
  keeps priority; (4) a landed fix that has not moved its metric after two daily reads is reverted,
  dropped or replaced, never stacked with another fix; (5) prefer removing or simplifying a step,
  check or rule over adding one—any new gate, wrapper, ritual or report must state why a source
  fix cannot solve it; (6) closed stays closed: open no follow-up on the same metric unless the
  next week's report shows it slipping back.
- **Commands:**
  `"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.telemetry.process_report --scope all`,
  `"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.review.first_pass_report --days 30`,
  `"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.telemetry.query --scope all errors --hours 24`,
  `"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.telemetry.query --scope all capacity --hours 24`.

## Bounds

The CLI and HTTP window queries accept **1 to 720 hours**. For example, use `errors --hours 720` or
`GET /api/telemetry/v1/errors?hours=720`. The Monitor page still offers up to 14 days (336 hours).
The 336-hour errors response is prepared in advance. A 720-hour request runs on demand.

`deploy-check` accepts a deploy time within the last **360 hours**. It compares the time since deployment
with an equally long interval immediately before deployment. Both intervals together fit within 720 hours.

`telemetry/reader.py` reads only retained events and follows no symlinks. The log keeps up to 30 UTC dates
including today, with limits of 192 MiB per scope and 4 KiB per record. The start of a rolling 720-hour
window can precede the oldest retained date. The size limit can also shorten coverage.
Lists return up to 200 entries per response. `timeline_truncated` reports a shortened timeline, and the
task listing supports additional pages. Query defaults live in `QuerySettings` and log limits in `EventLogLimits`.

## Monitor UI (`/telemetry`)

The Monitor page at `/telemetry` (`lu_machinery/api/dashboards/telemetry.html`) reads only `/api/telemetry/v1/*`:

- Leads with **Work health & failures** (`GET /api/telemetry/v1/errors?view=monitor`): started work that did not deliver, one line per piece of work in plain English (project, safe work summary, failed stage, observed symptom, known cause or `Cause unknown`, recorded owner or `Owner not recorded`, next check, and exact-attempt drill-down). Recovered work moves down; work cancelled on purpose is not counted as a failure.
- Keeps **Work not started (refused before running)** apart, counted once per logical task with try count and whether it started later.
- Keeps **Faults in measuring and reporting** apart: token & cost data freshness (reusing `TokenDataStale` copy and responsible role, marking cost unknown when stale or missing, and never reading the absence of an alert as proof of freshness), missing traces, log completeness, unclassified outcomes, and unrelated reporting/infrastructure alerts. Ages keep advancing while the tab stays open.
- Shows **Time per stage for delivered work** (from `stage-aggregate`): queue, writing & uncovered execution (`authoring_other`), review, and non-overlapping CI, with complete/incomplete task denominators and explicit non-double-counting of concurrent review and CI.
- Keeps run IDs, nonces, raw codes, and stage/code filters inside the **Attempt drill-down** and collapsed technical breakdown.
- Lists recent visible tasks inside a collapsible section and fetches the next page when you select **Load more tasks**. Search and filters apply to the pages you have loaded. You can also open any visible `task_id` via `?task_id=<id>`.
- The **Project** and **Server** selectors filter the health view (and **Server** filters the API queries). Trace links can connect events emitted on different servers. `unknown` is a separate choice for records with no attributed server.
- Shows the selected task's timeline through admission, execution, review, CI, the merge group and the merge.
  The page also shows PR trigger coverage, admission constraints, exact-attempt CI test failures, errors and
  deploy regression checks.
- **Process health** builds the [weekly process report](#weekly-process-report) when you ask for it. It shows each
  core metric this week against last week, with item counts, unknown shares and the top bottleneck. For trusted
  callers it links the Grafana process dashboard, which charts the weekly gauges as series.
  A server-filtered report selects each metric's event cohort by emitter and uses linked events as evidence.
  It withholds metrics from ledgers without server attribution. `--prom-out` exports the all-server report.
- Inherits the exact `/api/telemetry/v1` caller boundary: untrusted callers see confirmed-public tasks only, receive uniform `404 not_found` for private/unclassified/unknown task IDs, and never receive host Grafana URLs.
- Rebuilds no charting library; links to Grafana dashboards and Loki Explore are enabled only for trusted local callers when configured through host environment settings (never hardcoded to `localhost:PORT`):
  - `LU_GRAFANA_URL`: base `https://`/`http://` URL or root-relative prefix (e.g. `/grafana`); unset or invalid fails closed.
  - `LU_GRAFANA_TELEMETRY_DASHBOARD`: Grafana dashboard UID (default `lu-telemetry`).
  - `LU_GRAFANA_MODEL_STATS_DASHBOARD`: Grafana model-stats dashboard UID (default `lu-model-stats`).
  - `LU_GRAFANA_PROCESS_DASHBOARD`: Grafana dashboard UID charting the weekly `lu_process_*` gauges over time
    (default `lu-process`), linked from **Process health**.
  - `LU_GRAFANA_LOKI_DATASOURCE`: Grafana Loki datasource UID (default `loki`).
  - `LU_GRAFANA_LOKI_SELECTOR`: LogQL stream selector (default `{job=~".+"}`).

## Shared scrape

`/metrics` serves the public scope to every caller: `lu_telemetry_public_*` and `lu_build_info{revision}` (the
serving commit, cached for a minute; absent when unknown). Private numbers are never exported there. Only a
direct loopback scrape also gets the process totals and the fleet hygiene series of repositories not confirmed
public (see Fleet hygiene metrics below).

Related: [model-stats](model-stats.md), [ci-gate](ci-gate.md), [flake-quarantine](flake-quarantine.md).

## GoatCounter metrics

Set `LU_GOATCOUNTER_SITE_URL` to the HTTPS site origin and `LU_GOATCOUNTER_API_TOKEN` to a token
with the Stats permission. Configure a site whose aggregate counts may appear on `/metrics`.
The collector is disabled unless both settings are valid.

The exporter schedules one background request to `GET /api/v0/stats/total` at most once a
minute. Monitor metrics refresh from the cached result while the request runs.
The socket timeout applies to individual operations. DNS, response status and headers can
exceed it, and it sets no total request deadline. A stuck request holds one GoatCounter
thread while the Monitor continues publishing other metrics.
On HTTP 429 it also applies the API's numeric `X-Rate-Limit-Reset` delay, capped at one hour. [GoatCounter API](https://www.goatcounter.com/help/api)

| Metric | Meaning |
| --- | --- |
| `lu_goatcounter_visitors` | Visitors including events over GoatCounter's default window of about one week. |
| `lu_goatcounter_event_visitors` | Event visitors over the same window. |
| `lu_goatcounter_collection_success` | 1 when valid counts are current, 0 before the first success, after the counts expire, or after a failure. |
| `lu_goatcounter_snapshot_age_seconds` | Age of the last successful count at snapshot collection. Absent before the first success. |
| `lu_goatcounter_last_error{reason}` | 1 with the error reason if the most recent completed request failed. Absent otherwise. |
| `lu_goatcounter_collection_errors_total{reason}` | Failed attempts since process start. The fixed reasons are `rate_limited` for HTTP 429, `upstream` for other HTTP or connection failures, and `missing_data` for absent or invalid counts. |

Both traffic gauges are absent when the exporter has no current counts.

Within one Monitor process, collectors with the same site and token share the in-flight
request and its cached observation across snapshot ticks. Only `total` and `total_events`
supply the counts. Missing or malformed optional `stats` entries do not invalidate them.
At the refresh deadline or after a failed request, the counts expire. Restarting clears the cache.

### Daily visitors on Projects

The snapshot collector reads the same stored Prometheus history as the analytics dashboard.
It asks for one point at midnight for each of the last 14 completed UTC days. The dashboard
expression looks forward two days from each date and takes the last eligible sample in
its 23-hour window. The scrape timestamp excludes old textfiles. A failed
`goatcounter_source_ok` alone does not exclude a retained sample.

Projects reads `visitors` from `project_status` in the Monitor milestones snapshot.
KubeDojo and Learn Ukrainian show daily counts, including real zeros. A dash marks a
missing day. Other projects show “not measured.” An unavailable or expired reading
shows no counts. Page requests never query Prometheus or GoatCounter. The aggregate
exporter and both metrics snapshots remain separate from this history.

## Fleet hygiene metrics

`lu_machinery/api/git_prometheus.py` exports the counts of `GET /api/git/cleanup?repo=<key>`.
The `repo` label holds the fleet registry key. The Monitor refreshes each report in the background
once its 120-second cache expires. The remote refs and issue counts share a 15-minute GitHub cache.
The PR history index uses the same refresh interval. Scrapes read the stored report without contacting GitHub.
The scrape omits counts until a complete report is available and once the stored report reaches 240 seconds old.

The public scrape carries a repository only while it is confirmed public now, the rule the route applies to
its rows. The direct loopback scrape carries every repository.

| Metric | Meaning |
| --- | --- |
| `lu_fleet_git_report_age_seconds{repo}` | Age of the stored report the repository's series come from. |
| `lu_fleet_git_entries{repo,kind,class}` | Entries by kind (`worktrees` in the host checkout, `local_branches`, `remote_branches`) and the report's class: `protected`, `running_task`, `open_pr`, `merged`, `closed`, `no_pr`, `unknown` (a row a failed read left without a class). A branch belongs to a PR whose head it is or whose head branch it names. |
| `lu_fleet_git_entry_count{repo,kind}` | Total entries of each kind, summed across classes. |
| `lu_fleet_git_entries_without_issue{repo,kind}` | Entries held by an open, merged or closed PR or by no PR that tie to no issue: the PR closes none, the branch name starts with no issue number and the task record that names the entry (same repository) has no issue ticket. Protected and running-task entries are not counted. A `#N` in a PR title is no link, because squash-merged titles end with the PR's own number. |
| `lu_fleet_git_tip_at_merged_or_closed_pr_head{repo}` | Local and remote branches whose tip is a merged or closed PR's head. |
| `lu_fleet_git_remote_leftovers{repo}` | Remote branches that are not an open PR's, protected or a running task's. |
| `lu_fleet_git_leftovers{repo}` | Local branches, remote branches and worktrees in the `merged`, `closed` or `no_pr` class. Each local and remote ref counts separately. |
| `lu_fleet_git_no_pr_local_older_than_7_days{repo}` | Local branches with no PR, last committed over 7 days ago. |
| `lu_fleet_git_worktrees_idle_over_24_hours{repo}` | Worktrees with no running task, last committed over 24 hours ago. |
| `lu_fleet_github_open_pull_requests{repo}`, `lu_fleet_github_open_issues{repo}` | GitHub's open pull request and open issue counts, read in the same GraphQL call as the remote branches. |
| `lu_fleet_github_open_issues_stale_14_days{repo}` | Open issues whose last update was more than 14 days before the GitHub read. |
