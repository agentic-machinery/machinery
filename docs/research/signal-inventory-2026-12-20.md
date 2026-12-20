# Signal inventory, 2026-12-20

Owner request (2026-12-20): every signal the Monitor API, dashboards, alerts, timers and watchers produce must have a handler in code, a runbook and an audit log. This document gathers facts only. An Opus researcher designs the handling next.

**Publication scope.** This repository is public. Host names, addresses, host paths, notification topology, the layout of the private infrastructure repository, and per-rule thresholds are kept out of this document. They are in a private detail file outside the repository, cited below as "private detail" with a section letter (A to I). Repository paths are repo-relative. Product-repository paths are prefixed `product:` and refer to `learn-ukrainian` at `7cd98e1b0e5`.

**Read time.** Live reads were taken 2026-12-20 between 11:08 and 11:40 UTC from the local Monitor API, the alert manager's active set, and the systemd timer lists on server 1 and server 2. Values are point-in-time. Raw captures are kept outside the repository (private detail I).

## Counts

| Item | Count | Source |
| --- | ---: | --- |
| Monitor API operations in the live schema | 195 (181 GET, 14 POST) | local `/openapi.json` |
| Route rows in section 1 (1A 24, 1B 22, 1C 10) | 56 | section 1 |
| Alert rule definitions in the private infrastructure tree | 142 definitions, 139 distinct names, 22 files | private detail A |
| Alert rule severities | 106 warning, 32 critical, 2 info, 1 `none` (the dead-man heartbeat), 1 templated | private detail A |
| Alert rules with a runbook annotation | 13 (text, not a link) | private detail A |
| Alert rules with no runbook reference | 129 | private detail A |
| Rule names with no Monitor display text | 7 (one was firing at read time) | private detail B |
| Firing alert instances at 11:40Z and 11:56Z | 12 instances of 9 names each time, plus the heartbeat | alert manager active set (private detail I) |
| Server 1 user-scope timers | 58: acts on state 26, wakes or notifies 15, reports or writes state 17 | private detail G |
| System-scope timer names, both servers | 47 unique: OS vendor 18, acts on state 6, notifies 1, reports or writes state 22 | private detail G |
| Server 2 user-scope timers | 3: acts on state 2, reports or writes state 1 | private detail G |
| Numbered alert delivery paths | 5 (section 4) | section 4 |
| Owner-raised problems checked | 8 (section 5) | section 5 |

Timer classes: **A** acts on state without a person in the loop. **B** wakes or notifies a session or person. **C** reports or writes state only. **O** OS or vendor maintenance.

## 1. Monitor API routes that report health, alerts, pace, backlog or errors

Handler is the route decorator (`file:line`). Pages are files under `lu_machinery/api/dashboards/`. Code readers are files outside `lu_machinery/api/` that contain the path string, found with `git grep` over tracked files, tests and Markdown excluded. Markdown references are counted as "docs". "Reference" means the file contains the path string but was not confirmed as a consumer. Route paths are as in the live schema.

### 1A. Health, alerts, fleet and comms (24 rows)

| Route | Handler | Signals | Readers |
| --- | --- | --- | --- |
| `GET /api/health` | `lu_machinery/api/main.py:1628` | API health and version | code (3 listed of 9 files): `drill/clean-machine/drill.py`, `drill/clean-machine/probes.py`, `lu_machinery/orchestration/plane_tunnel_gate.py`; docs 5 |
| `GET /api/ops/v1/alerts` | `lu_machinery/api/ops_router.py:652` | Firing alerts in plain text; names without display text become `UnrecognizedAlert` (`ops_router.py:631`) | pages: `index.html`; API: `orient_steering.py`, `snapshot_store.py`; reference only: `lu_machinery/dispatcher/agy_sandbox.py`, `lu_machinery/intake/drift.py` |
| `GET /api/ops/v1/disk` | `lu_machinery/api/ops_router.py:964` | Disk use by host and filesystem | pages: `index.html`; API: `snapshot_store.py`; code: `lu_machinery/hygiene/disk_census.py` |
| `GET /api/ops/v1/load-samples` | `lu_machinery/api/ops_router.py:981` | CPU load attribution | none outside the API package; docs 2 |
| `GET /api/ops/v1/test-slots` | `lu_machinery/api/ops_router.py:72` | Test-slot holders | code: `lu_machinery/common/test_slots.py`; docs 2 |
| `GET /api/ops/v1/retention/latest` | `lu_machinery/api/ops_router.py:36` | Latest retention plan JSON (a dry-run artifact, read-only; reports `missing` when absent) | none; docs 1 |
| `GET /api/fleet/health` | `lu_machinery/api/fleet_router.py:809` | Fleet health | none; docs 3 |
| `GET /api/fleet/overview` | `lu_machinery/api/fleet_router.py:1177` | Requests, jobs, messages, dead letters | none; docs 3 |
| `GET /api/fleet/operations` | `lu_machinery/api/fleet_router.py:788` | Batch progress | none; docs 2 |
| `GET /api/fleet/requests` | `lu_machinery/api/fleet_router.py:1732` | Durable Fleet Comms requests | API: `snapshot_store.py`; docs 2 |
| `GET /api/fleet/deliveries` | `lu_machinery/api/fleet_router.py:1480` | Fleet Comms delivery records | pages: `comms.html`; API: `snapshot_store.py`; docs 3 |
| `GET /api/fleet/seats` | `lu_machinery/api/fleet_router.py:1334` | Seats with queued counts and last activity | pages: `comms.html`, `fleet.html`; API: `snapshot_store.py`; docs 1 |
| `GET /api/fleet/workers/v1` | `lu_machinery/api/fleet_workers_router.py:73` | Worker status per host | pages: `fleet.html`; API: `snapshot_store.py`; docs 1 |
| `GET /api/fleet/projects/v1` | `lu_machinery/api/project_state_router.py:357` | Checkout and service drift, attention items | code: `lu_machinery/host_context.py`; API: `project_state_local.py`; docs 2 |
| `GET /api/fleet/authority/jobs` | `lu_machinery/api/fleet_router.py:1961` | Authority queue jobs | none; docs 2 |
| `GET /api/comms/v1/plane-status` | `lu_machinery/api/comms_router.py:80` | Message plane status | none; docs 2 |
| `GET /api/comms/v1/metrics` | `lu_machinery/api/comms_router.py:648` | Fleet Comms metrics | pages: `comms.html`, `fleet.html`; API: `snapshot_store.py` |
| `GET /api/comms/v1/dead-letters` | `lu_machinery/api/comms_router.py:672` | Dead-lettered messages | pages: `comms.html`; API: `snapshot_store.py`; docs 2 |
| `GET /api/comms/inbox` | `lu_machinery/api/comms_router.py:140` | Body-free inbox counts | code: `lu_machinery/session_start.sh`; API: `state_router.py`; docs 3 |
| `GET /api/session-streams/v1/health` | `lu_machinery/api/session_streams_router.py:678` | Session-stream store health | none; docs 2 |
| `GET /api/session-streams/v1/coordinators` | `lu_machinery/api/session_streams_router.py:585` | Coordinator roster, waits, results | pages: `index.html`; API: `snapshot_store.py`; docs 1 |
| `GET /api/epics/v1/health` | `lu_machinery/api/epics_router.py:548` | Remote epic registry health | code: `lu_machinery/session_supervisor/remote.py`; docs 1 |
| `GET /api/cluster/readiness` | `lu_machinery/api/cluster_router.py:225` | Storage authority readiness | code: `lu_machinery/ai_agent_bridge/monitor_client.py`; docs 1 |
| `GET /api/occupancy` | `lu_machinery/api/occupancy.py:884` | Host occupancy, burn state, attention items | API: `main.py`; docs 1; a lint baseline file also contains the path (not a reader) |

### 1B. Telemetry, pace, backlog and stalled work (22 rows)

| Route | Handler | Signals | Readers |
| --- | --- | --- | --- |
| `GET /api/telemetry/v1/errors` | `lu_machinery/api/telemetry_router.py:1027` | Error telemetry | pages: `telemetry.html`; API: `orient_steering.py`, `snapshot_store.py`; docs 3 |
| `GET /api/telemetry/v1/triggers` | `lu_machinery/api/telemetry_router.py:1044` | Trigger telemetry | none; docs 2 |
| `GET /api/telemetry/v1/deploy-check` | `lu_machinery/api/telemetry_router.py:1060` | Deploy-check readings | none; docs 2 |
| `GET /api/telemetry/v1/capacity` | `lu_machinery/api/telemetry_router.py:1068` | Capacity readings | none; docs 2 |
| `GET /api/telemetry/v1/process-report` | `lu_machinery/api/telemetry_router.py:1093` | Process report | pages: `telemetry.html`; API: `snapshot_store.py`; code: `lu_machinery/telemetry/process_report.py`; docs 2 |
| `GET /api/telemetry/tool-timings` | `lu_machinery/api/telemetry_router.py:265` | Tool-timing readback | reference: `agents_extensions/shared/hooks/tool-timing.sh`; docs 1 |
| `GET /api/state/pace/v1` | `lu_machinery/api/state_router.py:4658` | Weekly and 5-hour pace per account; unknown stays unknown | API: `snapshot_store.py`, `state_router.py`; docs 1 |
| `GET /api/state/routing-budget` | `lu_machinery/api/state_router.py:3624` | Soft-cap burn and routing recommendation | code, 23 files including `.github/workflows/ci-gate.yml`, `drill/clean-machine/drill.py`, `lu_machinery/agent_runtime/model_pause.py`; pages: `machinery.js`, `subscriptions.html`; API: `snapshot_store.py`, `state_router.py`; docs 14 |
| `GET /api/state/owner-waits/v1` | `lu_machinery/api/journal_router.py:880` (mounted at `lu_machinery/api/main.py:2772`) | Decisions waiting on the owner | pages: `machinery.js`; API: `main.py`, `orient_steering.py`, `snapshot_store.py`; docs 2 |
| `GET /api/state/reviewer-ghosts/{track}` | `product:scripts/project_api/reviewer_ghosts_router.py:97` | Reviewer ghosts per track | product route table only (`product:scripts/project_api/route_contracts.py:14`); docs 1 |
| `GET /api/state/track-health/{track_id}` | `product:scripts/project_api/state_router.py:728` | Track health | none; docs 1 |
| `GET /api/state/review-coverage` | `product:scripts/project_api/state_router.py:447` | Review coverage | none; docs 1 |
| `GET /api/state/build-status/{track_id}` | `product:scripts/project_api/state_router.py:477` | Build status | none; docs 1 |
| `GET /api/batch/failures` | `product:scripts/project_api/batch_router.py:98` | Failure queue | none; docs 1 |
| `GET /api/batch/dispatcher` | `product:scripts/project_api/batch_router.py:60` | Dispatcher state | none; docs 1 |
| `GET /api/batch/usage` | `product:scripts/project_api/batch_router.py:107` | Batch usage | reference: `lu_machinery/agent_runtime/usage.py`, `lu_machinery/agent_runtime/__init__.py` |
| `GET /api/decisions/stale` | `product:scripts/project_api/decisions_router.py:102` | Stale decisions | none; docs 1 |
| `GET /api/decisions/budget` | `product:scripts/project_api/decisions_router.py:113` | Decision budget | none; docs 1 |
| `GET /api/atlas-jobs/health` | `product:scripts/project_api/atlas_jobs_router.py:390` | Atlas job health | none; docs 1 |
| `GET /api/cto/retros` | `lu_machinery/api/cto_retros_router.py:137` | Retro list, with counts by decision status | pages: `retros.html`; API: `main.py`, `snapshot_store.py`; code: `lu_machinery/retro_ledger.py`; docs 2 |
| `GET /api/cto/retros/{retro_date}` | `lu_machinery/api/cto_retros_router.py:171` | One retro's decisions, each with its delivery status | same readers as the list route |
| `GET /api/issues/upkeep` | `lu_machinery/api/issues_router.py:297` | Likely duplicate, already-fixed, stale and no-stream issues | code: `lu_machinery/hygiene/issue_upkeep.py`; API: `issues_router.py`; docs 1 |

### 1C. Subscriptions, runtime, git, news and summaries (10 rows)

| Route | Handler | Signals | Readers |
| --- | --- | --- | --- |
| `GET /api/ai-accounts/v1` | `lu_machinery/api/ai_accounts.py:743` | Limits and runs-out verdicts per account, unspent-headroom verdict | pages: `ai-accounts.html`, `subscriptions.html`; API: `snapshot_store.py`; docs 2 |
| `GET /api/runtime/subscriptions` | `lu_machinery/api/runtime_router.py:3281` | Per-subscription weekly usage, unspent verdict, pace | API: `subscriptions.py`; docs 1 |
| `GET /api/runtime/transport-health` | `lu_machinery/api/runtime_router.py:3033` | Cached transport health | none; docs 3 |
| `GET /api/runtime/routing` | `lu_machinery/api/runtime_router.py:2964` | One row per dispatch and review seat over 24 hours | pages: `routing.html`; API: `snapshot_store.py`; docs 4 |
| `GET /api/credits` | `lu_machinery/api/credits_router.py:179` | Per-page credit gauges | code: `lu_machinery/credits/__main__.py`; docs 3 |
| `GET /api/git/pull-requests` | `lu_machinery/api/git_hygiene_router.py:1968` | Open PRs, CI rollup, review status, queue position | pages: `fleet.html`, `machinery.js`, `projects.html`, `pull-requests.html`; API: `orient_steering.py`, `snapshot_store.py`; code: `lu_machinery/fleet_comms/cli.py`, `lu_machinery/fleet_comms/coordinator_watch.py`; docs 4 |
| `GET /api/git/cleanup` | `lu_machinery/api/git_hygiene_router.py:2058` | Cleanup dry run | API: `git_prometheus.py` (exporter); docs 4 |
| `GET /api/news` | `lu_machinery/api/news_router.py:196` | Project news and advisories, newest first | pages: `news.html`; API: `main.py`; code: `lu_machinery/intake/persist.py`; docs 3 |
| `GET /api/monitor/brief/v1` | `lu_machinery/api/main.py:2100` | Daily brief: needs answer, blocked work, limits, machinery trouble | pages: `index.html`; API: `main.py`, `orient_steering.py`, `snapshot_store.py`; docs 1 |
| `GET /api/orient` | `lu_machinery/api/main.py:1950` | Orientation snapshot | code: `agents_extensions/shared/hooks/session-setup.sh`, `lu_machinery/cursor_cold_start.py`, `lu_machinery/fleet_comms/cold_start_board.py`, `lu_machinery/orchestration/thread_handoff.py`, `lu_machinery/research/consumption.py`, `lu_machinery/intake/drift.py`; API: 8 modules; docs 15 |

Gaps found in section 1:
- `GET /api/comms/live-activity` is still in the live schema. Its handler was removed from tracked code by `ad1c99474` (#3047). The running build predates that commit. Not classified here.
- `GET /api/ops/v1/retention/latest` has no reader in any repository searched.
- Most product routes in 1B have no code reader in the repositories searched; their callers are not established.
- Several routes are consumed only by dashboard pages in this repository. Whether a timer or skill reads a route by URL is not established for every row; section 6 lists this.

## 2. Alert rules

- **Definitions.** 142 definitions across 22 files in the private infrastructure tree, 139 distinct names. Per-rule file, line, severity and annotation are in private detail A.
- **Runbook references.** 13 definitions carry a runbook annotation, as text rather than a link. 129 carry none. No definition carries a URL. The counts are from private detail A.
- **Display.** The Monitor displays only names in its text map. Seven rule names have no entry; the Monitor shows them as `UnrecognizedAlert` (`ops_router.py:631`). The templated family is matched by prefix (`ops_router.py:629`) and covered by the fixture wildcard in `tests/api/fixtures/alert_rule_names.txt`. The seven names are in private detail B, and one of them was firing at read time.
- **Heartbeat.** The dead-man heartbeat is a flag, not a firing alert (`ops_router.py:104`, applied at `:626`).
- **Firing alerts at 11:40Z.** 12 instances of 9 names, plus the heartbeat. Names are in private detail B.

## 3. Timers and watchers

Members of each class are in private detail G. Counts only are given here.

### 3.1 Server 1 user-scope timers (58)

- Acts on state: 26
- Wakes or notifies: 15
- Reports or writes state only: 17

### 3.2 System-scope timers, both servers (47 unique names)

- OS vendor maintenance: 18
- Acts on state: 6
- Wakes or notifies: 1
- Reports or writes state only: 22

### 3.3 Server 2 user-scope timers (3)

- Acts on state: 2
- Reports or writes state only: 1

Whether each timer's result is read by anything else is not established here. Section 6 lists this.

## 4. Alert delivery paths (current)

1. **Monitor pull.** `GET /api/ops/v1/alerts` (`ops_router.py:652`) serves the active alert set. Its result is cached for 15 seconds (`lu_machinery/api/route_contracts.py:221`).
2. **Bottleneck breach alerts to Fleet Comms.** The breach publisher selects recipients (`lu_machinery/fleet_comms/bottleneck_alerts.py:524`) and publishes the alert (`lu_machinery/fleet_comms/bottleneck_alerts.py:537–543`). Other watcher messages are in private detail C.
3. **Heartbeat.** The Monitor reports the heartbeat alert as a flag (`ops_router.py:104`, `:626`). The publisher of the heartbeat alert was not verified here.
4. **Other timers' messages.** Senders and delivery paths are in private detail C.
5. **Pull surfaces.** The daily brief (`/api/monitor/brief/v1`) and owner-waits (`/api/state/owner-waits/v1`) are read by dashboard pages and code in this repository (sections 1B and 1C).

No host mail helper was found in the tracked repositories. `git grep` for `mail -s`, `sendmail`, `smtplib`, `msmtp` and `mailx`, outside tests, returns no matches.

## 5. Owner-raised problems and whether a signal existed

Owner-reported times are taken as reported and are not verified here.

| Problem | Signal that existed | Evidence | Acted on |
| --- | --- | --- | --- |
| Finished reviews `rev-14118-47745eab-m` and `rev-kd4765-f8db224d-m`, owner-reported as finished 08:55Z and recorded 10:03Z | **None found.** | Searched at machinery `5468445ba84d`, learn-ukrainian `7cd98e1b0e5` and machinery-infra `bfea51897f0`: the only tracked match for either ID is this document. No alert rule name concerns review-record lag (private detail A). The place where review records are stored was not located, so this search does not show the records are absent. | Not applicable |
| Unspent Claude allowance | The unspent verdict on `GET /api/ai-accounts/v1` and `GET /api/runtime/subscriptions` (section 1C). The account-watch module forecasts unspent headroom and sends a `waste` notice through Fleet Comms (`lu_machinery/fleet/account_watch.py:384`; waste branch `:407–408`; notify `:443`). | At 11:12 to 11:18Z the four Claude-labelled accounts were two `red` (`unspent_urgent`) and two `runs_out` (I: `_api_ai-accounts_v1.json`). Whether a waste notice fired for this case is not established; no notice history was read. | Not established |
| Server 1 overload | A host CPU-pressure rule exists (private detail A). `GET /api/ops/v1/load-samples` exposes CPU attribution. | At 11:40Z and 11:56Z the rule was not among the firing alerts (I: `alertmanager-active-1156Z.json`). One reading cannot establish a past overload, and no history was queried, so whether the rule covered any overload event is not established. | Not recorded |
| Server 2 idle | The empty-host attention item (`occupancy.py:109`) runs only for hosts flagged idle or empty (`occupancy.py:139–147`). The flag is `"idle_or_empty": burn_state == "idle"` (`occupancy.py:483`). `_burn_state` returns `active` if any burn source is `active` (`occupancy.py:450–453`). | At 11:12:49Z the host the owner reports as idle had zero occupants, but one burn source was `active`, so the flag was false and no attention item was raised. Host mapping: private detail H. | Not recorded |
| Journal errors (infrastructure issue #2275, owner-cited, not read here) | A service-log error-burst rule (private detail A). | The error rate was not measured in this inventory, so whether the rule covers this event is not established. | Not verified; issue #2275 not read |
| Daily news intake not scheduled | `GET /api/news` exists. No rule name refers to news; the only intake-named rule concerns log-ingest volume (private detail A). | No intake timer appears in the four timer lists read (private detail F). The runbook describes the intake timer as separate work (`docs/runbooks/daily-intake.md:134`). At read time `GET /api/news?since=7d` returned `total: 0` (I: `_news.json`). | No intake timer in the timer lists read, 11:08–11:40Z |
| Research tasks started read-only | The dispatcher assigns role `research` when `--mode read-only` is set and no reviewer or coordinator branch applies (`lu_machinery/dispatcher/cli.py:921–922`). `no_deliverable` is a dispatch status (`lu_machinery/api/lane_health.py`). | A keyword search of the rule files found no `no_deliverable` match (not a complete audit). The affected dispatch rows were not identified. | Not recorded |
| Retro follow-ups not acted on | `GET /api/cto/retros/{retro_date}` shows each decision's delivery status. The list route shows counts only. | For 2026-12-13 at read time: 5 decisions, `done` 1, `in_progress` 3, `slotted` 1, `not_started` 0 (I: `_retro_1213.json`). A keyword search of the rule files found no retro or decision match (not a complete audit). | Three in progress and one slotted at read time |

Buckets: **no signal** 1 (review records). **Monitor read, no alert** 3 (news intake, research read-only, retro follow-ups). **Signal existed; the guard was shown not to cover the case** 1 (server 2 idle). **Signal existed; coverage of the event not established** 3 (unspent allowance, server 1 overload, journal errors).

## 6. Facts the design still needs and does not have

- Where review records are stored, and how "recorded" is set. Not found in the repositories searched.
- Whether `GET /api/comms/live-activity` is served only by the running build. Its code was removed by `ad1c99474`.
- Historical CPU and load for server 1. The overload question needs a time series, not a reading.
- Which timers, skills or pages read each route by URL. Only in-repository code and pages were searched; timers in the private infrastructure repository were not.
- Whether each route and timer writes an audit record beyond its journal output. Not checked here.
- The affected dispatch rows for the read-only research case, and the error rate that the journal burst rule would see.
