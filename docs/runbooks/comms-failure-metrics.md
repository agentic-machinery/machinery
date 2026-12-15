# Fleet Comms failure metrics

The authority-mode `metrics` CLI and `/api/comms/v1/metrics` expose
`observed_at`, `failure_windows.24h` and `failure_windows.7d`. Each window
contains `dead_letters`, `failed_deliveries` and `failed_jobs`, with a `total`,
`by_recipient` and canonical `by_seat` (in public JSON). `failure_lifetime`
contains separate lifetime totals (`dead_letters`, `failed_deliveries`,
`failed_jobs` and `dead_letters_excluded_cleanup`). The older `dead_letters`,
`deliveries` and `jobs` fields retain their lifetime meanings for compatibility,
with raw `dead_letters` derived from the same scan as
`failure_lifetime.dead_letters + failure_lifetime.dead_letters_excluded_cleanup`.
The Comms panel and summary chip warn from recent values only. Missing recent
measurements display `?`; they are not inferred from lifetime counts.

Multi-statement authority reads run inside one read-only snapshot transaction
(`BEGIN`/`ROLLBACK` on SQLite; `BEGIN TRANSACTION ISOLATION LEVEL REPEATABLE
READ READ ONLY`/`ROLLBACK` on PostgreSQL). Windows truncate `observed_at` to
whole-second UTC, include both `[since, until]` endpoints and exclude future
events. Dead letters use `created_at`; failed deliveries and jobs use
`completed_at`, falling back to `updated_at` for historical rows. An old job
that fails today counts today.

Designed cleanup dead letters (`EXPECTED_CLEANUP_REASONS`: `expired_by_cleanup`
from deliberate `deliveries expire-stale --apply` runs, and `recipient_settled`
from expected cleanup of mail to a settled task) are not unresolved faults. No
recent failure window total, `by_cause` count, `failure_lifetime.dead_letters`
total, alert gauge or fleet authority-health window (`/api/fleet/health` and
`/api/fleet/overview`) counts them. Instead, each `dead_letters` window reports
them explicitly under `excluded_cleanup` (`total` and `by_reason`), and
`failure_lifetime.dead_letters_excluded_cleanup` reports their lifetime total;
the raw compatibility `dead_letters` total still includes both reasons. A
genuine `deadline_expired` row, even in the same cleanup batch, still counts.
Only state `failed` counts in the two failure measures; expired/dead-lettered
rows remain represented by the separate dead-letter measure.

Each `dead_letters` window also carries:

- `by_cause`, one count per cause: `recipient_not_registered`,
  `recipient_settled` (zero here because settled-recipient rows are counted
  under `excluded_cleanup`), `attempts_exhausted`, `expired_unread` (reason
  `deadline_expired`), `worker_failed`, `job_expired` (a job's deadline) and
  `other`. The causes sum to `total` (unresolved dead letters) in both the CLI
  and `/api/comms/v1/metrics`.
- `recent`, up to 50 most recent unresolved dead letters ordered by
  `(dead_lettered_at DESC, dead_letter_id DESC)`, each carrying
  `dead_letter_id`, `dead_lettered_at`, `cause`, `recipient`, `state` and
  `subject_kind` (`delivery` or `job`), plus canonical `seat` in
  `/api/comms/v1/metrics`.
- `recent_coverage`, reporting `returned`, `total`, `omitted`, `truncated`,
  `undated_excluded`, `event_set_version` (the 64-hex SHA-256 fingerprint of
  the ordered matching `dead_letter_id` list), `reason` (`complete`,
  `truncated_recent_sample` or `undated_dead_letters_excluded` in the CLI;
  `/api/comms/v1/metrics` also adds `unrecognized_event_ids`,
  `detail_route: "/api/comms/v1/dead-letters"`, and `unrecognized_event_id` /
  `roster_unavailable` reasons) and `owner` (`none` when complete, else
  `fleet-comms`).

A request job inherits its message's recipient only when there is exactly one.
Other jobs use `authority-job`, so fan-out never multiplies the event count.
Older PostgreSQL job schemas without subject metadata also use `authority-job`;
when they lack `completed_at`, the reader uses `updated_at`.
The CLI preserves exact recipients. Public JSON (`by_recipient`) and Prometheus
(`lu_fleet_comms_*_recent_by_recipient`) retain fixed agent names,
`claude-cto`, `kimi`, `authority-job` and configured driver-lane and external
recipients loaded from `driver_lanes.json` and `area_assignments.yaml`,
combining other identities in `other`. They do not expose private session
identities or unbounded labels. Public JSON also exposes canonical `by_seat`
(and per-event `seat`), mapping each unambiguous configured recipient alias to
its seat key (such as `cto`, `infra`, `eggbot` or `other`) so metrics and
detail endpoints share one owner key. Both `/api/comms/v1/metrics` and
`/api/comms/v1/dead-letters` honor the configured Fleet Comms authority (SQLite
or PostgreSQL), skipping the local SQLite file-existence gate under PostgreSQL
and deriving `store.reachable` from the collector outcome. `/api/comms/v1/metrics`
also always includes a top-level `coverage` object (`complete`, `reason`,
`owner` and `detail_route`), so missing stores, unresolvable plane roots,
collector errors, missing tables or unavailable rosters report
`coverage.complete: false` and `coverage.owner: "fleet-comms"` alongside the
existing `db_missing` / `db_error` compatibility fields. Legacy mode retains
its older metrics; recent authority measurements are unavailable there.

## Dead-letter detail and reconciliation (`GET /api/comms/v1/dead-letters`)

`GET /api/comms/v1/dead-letters` serves body-free paginated dead-letter events
covering both `delivery` and `job` subjects over the exact same whole-second
UTC bounds and single read-only snapshot as `/api/comms/v1/metrics`.

Query parameters:

- `since`: `24h`, `7d` (default) or `all` (`422 unknown_since` otherwise).
- `until`: optional ISO-8601 UTC timestamp (truncated to whole seconds; pass
  `observed_at` from `/api/comms/v1/metrics` to pin the same window). Invalid
  timestamps or windows that underflow `datetime.min` return `422 invalid_until`.
- `event_set_version`: optional 64-hex SHA-256 fingerprint (`422
  invalid_event_set_version` if malformed). Pass it on every page when
  `offset > 0` so pagination stays pinned to one event set:
  - The fingerprint in `/api/comms/v1/metrics`
    (`failure_windows.<window>.dead_letters.recent_coverage.event_set_version`)
    hashes the **unfiltered** unresolved window (`since=24h` or `7d`,
    `until=<observed_at>`, `include_cleanup=false`, no `seat`, `subject_kind`
    or `cause` filter). Reuse it only on that matching unfiltered detail query.
  - For any filtered query (`seat`, `subject_kind`, `cause`,
    `include_cleanup=true` or `since=all`), start at `offset=0` without
    `event_set_version` (pinning `until=<observed_at>`), then pass the
    `event_set_version` returned by page 0 on all subsequent pages
    (`offset > 0`) with the identical bounds and filters.
  - Drift (or supplying the unfiltered metrics fingerprint on a filtered query
    whose membership differs) returns `dead_letters: []`, `total: null`,
    `next_offset: null`, `coverage.complete: false`,
    `coverage.reason: "event_set_changed"`, `coverage.owner: "fleet-comms"`,
    `expected_event_set_version` and the current `event_set_version` so callers
    can restart from `offset=0`.
  - Omitting `event_set_version` with `offset > 0` sets
    `coverage.complete: false` and
    `coverage.reason: "unpinned_pagination_offset"`.
- `seat`: canonical seat key from the configured roster or `other` (complement
  of all unambiguous configured seat recipients; `422 unknown_seat` otherwise).
- `subject_kind`: `delivery` or `job` (`422 unknown_subject_kind` otherwise).
- `cause`: closed cause name (`recipient_not_registered`, `recipient_settled`,
  `attempts_exhausted`, `expired_unread`, `worker_failed`, `job_expired`,
  `other` or `expired_by_cleanup`; `422 unknown_cause` otherwise).
- `include_cleanup`: boolean, default `false`. When `false`,
  `expired_by_cleanup` and `recipient_settled` rows stay out of `dead_letters`
  and `total` and are counted under `excluded_cleanup`.
- `limit` (`1..100`, default `50`) and `offset` (`>= 0`, default `0`).

Each item carries `dead_letter_id`, `dead_lettered_at`, `cause`, `is_cleanup`,
`recipient`, `seat`, `state`, `subject_kind`, `delivery_id`, `message_id`,
`job_id` and `job_kind`, with `content_included: false` and `read_only: true`.
For display, `recipient` resolves registered public recipients, registered
stream supervisors (`supervisor:<stream>` from `issue_streams.yaml`) and
verified dispatched tasks (present in the task store), falling back to `other`;
`seat` always stays the canonical configured seat key (or `other`) so `by_seat`
reconciliation stays exact. Per-request responses emit snapshot freshness
headers with a 60-second display bound (`COMMS_DEAD_LETTERS_STALE_AFTER_S`).
Unavailable rosters (checked before validating `seat`, so a saved seat filter
during a partial or full roster outage returns `roster_unavailable` rather than
`422 unknown_seat` or a partial total), missing databases/tables or collector
errors fail closed with `total: null`, `dead_letters: []`,
`coverage.complete: false`, a typed `coverage.reason` (`roster_unavailable`,
`plane_root_unavailable`, `db_missing`, `table_missing` or
`collector_unavailable`) and `coverage.owner: "fleet-comms"`. Undated rows or
unrecognized IDs similarly set `coverage.complete: false` with
`undated_dead_letters_excluded` or `unrecognized_event_id`.

To reconcile unresolved delivery dead-letter totals on **both SQLite and
PostgreSQL**, query `GET /api/comms/v1/dead-letters` with
`subject_kind=delivery`, the metric's exact `since` (`24h` or `7d`),
`until=<observed_at>`, and `include_cleanup=false` (default), starting at
`offset=0` without `event_set_version` and reusing page 0's returned
`event_set_version` on subsequent pages (`offset > 0`). Always pass `since`
explicitly (because `since` defaults to `7d`, omitting it when reconciling the
`24h` metric selects a wider 7-day window).

To cross-check delivery rows under **SQLite only** (`GET /api/fleet/deliveries`
disables PostgreSQL reads and returns `availability:
"authority_unsupported_component"`, `total: null`, and in reconciliation modes
`coverage.owner: "fleet-comms"` under PostgreSQL):

- Default `window_by=created` preserves the dashboard creation-cohort view
  while exposing `dead_lettered_at` and `dead_letter_cause` on every row.
- Pass `window_by=dead_letter` with matching `since` (`24h` or `7d`), `until`
  and optional `seat` (including `seat=other`) as a raw delivery row
  cross-check filtered strictly on `authority_dead_letters.created_at`
  (including `worker_failed` rows in state `failed`). Its raw `total`
  **includes both expected cleanup causes** (`expired_by_cleanup` and
  `recipient_settled`), so it reconciles against
  `GET /api/comms/v1/dead-letters?subject_kind=delivery&since=<window>&until=<observed_at>&include_cleanup=true`
  with the **exact same `seat` filter** (pass `&seat=<seat>`, including
  `seat=other`, on both requests when filtering by seat, or omit `seat` on both
  requests for the whole-fleet total), and not against unresolved
  `include_cleanup=false` totals when expected cleanup rows are present. If
  `authority_dead_letters` is absent, `window_by=dead_letter` fails closed with
  `availability: "table_missing"`, `total: null` and `coverage.owner:
  "fleet-comms"`.
- Pass `window_by=event&state=failed` with matching `since`, `until` and
  optional `seat` to reconcile `failed_deliveries` on delivery completion time
  (`completed_at` / `updated_at`). If `authority_dead_letters` is absent on an
  older SQLite store, `window_by=event` queries that depend on dead-letter
  timestamps (`state` omitted, `dead_lettered` or `expired`) preserve fallback
  delivery rows while reporting `coverage: {"complete": false, "reason":
  "table_missing", "owner": "fleet-comms"}`.
- In both reconciliation modes (`window_by=dead_letter` and `window_by=event`),
  roster unavailability is checked before validating `seat`, failing closed
  with HTTP 200, `availability: "roster_unavailable"`, `total: null` and
  `coverage: {"complete": false, "reason": "roster_unavailable", "owner":
  "fleet-comms"}` for every seat filter.

## Alert integration

The existing Monitor `/metrics` scrape collects independently of page visits:

- `lu_fleet_comms_dead_letters_recent{window="24h"}` and `{window="7d"}`
- `lu_fleet_comms_failed_deliveries_recent{window="24h"}` and `{window="7d"}`
- `lu_fleet_comms_failed_jobs_recent{window="24h"}` and `{window="7d"}`
- Each measure also has a `_recent_by_recipient{window,recipient}` gauge.
- `lu_fleet_comms_collection_success` is 1 on collection success and 0 when
  unavailable. Unavailable measurements are omitted rather than emitted as zero.

These are rolling gauges, not monotonic counters. Do not apply `rate()`.
Suggested initial alert: `lu_fleet_comms_dead_letters_recent{window="24h"} > 0`
for 5 minutes. Alert separately on collection success 0 or absent scrape data.
The private infrastructure repository owns alert rules and routing to the CTO;
this change supplies measurements and does not install those rules.

## Only readers get mail

The authority creates a delivery only for a recipient a drain reads: `claude-cto`,
a slot in `config/area_assignments.yaml`, a lane sender in
`config/driver_lanes.json`, a supervisory watcher (`supervisor:epic:<n>`) or a
live task id (task record status `spawning` or `running`). Publishing or
subscribing to anything else fails before any write with a typed error that
names the recipient: `recipient_not_registered: <name> ...` (bare provider
names, retired seats and ad-hoc worker names) or `recipient_settled: <task> ...`.
Request and discussion jobs are their own queue, so their messages create no
delivery.

When a task settles, the next delivery claim or reclaim expires its open
deliveries as `recipient_settled` dead letters, which keeps the rows, notifies
`claude-cto` of its unread messages and ends the task's channel subscriptions. A
channel broadcast also skips a subscriber that no drain reads and ends that
subscription.

Doubt never removes mail. A task counts as settled only at a terminal status
(`done`, `failed`, `timeout`, `rate_limited`, `cancelled`, `crashed`,
`no_deliverable`); a record with a missing, empty, non-string or unrecognized
status leaves its standing unknown. The roster is complete only when both
`config/area_assignments.yaml` (at least one slot) and `config/driver_lanes.json`
(at least one lane) load. A recipient of unknown standing, or any name while the
roster is incomplete, is admitted with a logged warning instead of refused, and
no expiry, hygiene or broadcast path ends its deliveries or subscriptions.

## One-time hygiene of unread mail

Count first; this writes nothing:

```bash
.venv/bin/python -m lu_machinery.fleet_comms deliveries expire-stale
```

`unreadable` gives the open deliveries whose recipient no drain reads, by cause,
and the number of such subscriptions; `roster_complete: false` means nothing
was counted and `--apply` will remove nothing until both roster files load.
`--apply` expires those rows as
`recipient_not_registered` or `recipient_settled` dead letters (rows and
messages stay, nothing is deleted), ends those subscriptions and sends one
summary notice per cause to `claude-cto`. It then applies the usual 7-day
cutoff to the rest. Queued rows to the retired Kimi seats are expired too, as
`recipient_not_registered` (a state change only; it is the one writer that does
this). `recipient_not_registered` expiries count in the recent windows under their
cause; `recipient_settled` expiries are excluded from unresolved failure totals
and reported under `excluded_cleanup`.

## Remove a stale subscription

```bash
.venv/bin/python -m lu_machinery.fleet_comms channel unsubscribe CHANNEL RECIPIENT \
  --idempotency-key UNIQUE-REMOVAL-KEY
```

The command removes future implicit fan-out only. Existing messages, deliveries,
explicit recipients and acknowledgments are unchanged. All subscribers must
exist or the transaction fails. Retired identities can be removed without
re-admitting them. An unknown channel also fails.

A durable `authority_idempotency` receipt records the operation's channel,
payload hash, key and timestamp atomically with removal. Reuse the key for a
retry. A retry after re-subscription leaves the new subscription intact; use a
new key to remove that new subscription. Reusing a key with a different channel
or recipient set fails.
