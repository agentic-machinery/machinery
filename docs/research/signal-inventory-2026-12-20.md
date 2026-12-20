# Signal inventory, 2026-12-20

Owner request (2026-12-20): every signal the Monitor API, dashboards, alerts, timers and watchers produce must have a handler in code, a runbook and an audit log. This document gathers the facts only. An Opus researcher designs the handling next.

**Publication scope.** This repository is public. The full per-rule and per-timer evidence (host names, addresses, host paths, the private infrastructure repository's file paths, webhook routing and per-rule thresholds) is kept in the private detail file outside the repository. This document cites repo-relative paths in this repository (`lu_machinery/...`, `docs/...`) and in the product repository (`scripts/project_api/...`, marked `product:`). Server 1 is the primary host and server 2 the secondary (peer) host.

Live reads were taken 2026-12-20 11:08–11:20 UTC from the local Monitor API, the loopback Alertmanager, and `systemctl list-timers` on both servers. Values are point-in-time.

## Counts

| Item | Count | Basis |
| --- | ---: | --- |
| Monitor API operations in the live schema | 195 (181 GET, 14 POST) | `curl` of the local Monitor API `/openapi.json` |
| Monitor routes in the health, alert, pace, backlog and error families (section 1) | 55 table rows (some rows cover several paths) | section 1 |
| Alert rule definitions in the private infrastructure tree | 142 (139 distinct names, 22 files) | private detail A |
| Severity of those definitions | 106 warning, 32 critical, 2 info, 1 heartbeat, 1 templated | private detail A |
| Alert rules with a runbook annotation | 0 links; 13 carry a text pointer (`runbooks/...`); 129 have none | private detail A |
| Rule names the Monitor has no display text for (shown as `UnrecognizedAlert`) | 7 (one is firing now) | `tests/api/fixtures/alert_rule_names.txt` vs private detail B |
| Rule names absent from the private alert inventory | 7 | private inventory comparison |
| Alerts active in Alertmanager at read time | 13, plus the Watchdog heartbeat | loopback `/api/v2/alerts`; Monitor `/api/ops/v1/alerts` also reported 13 |
| Timers, server 1: user scope / system scope | 58 / 44 | `systemctl --user list-timers --all`; `systemctl list-timers --all` |
| Timers, server 2: user scope / system scope | 3 / 32 | same, over SSH |
| Server 1 user timers by class: acts on state (A) / wakes or notifies (B) / reports only (C) | 26 / 15 / 17 | section 3; private detail C |
| Unique system-scope names across both servers by class: A / B / C / OS-vendor (O) | 6 / 1 / 22 / 18 (47 names) | section 3; private detail D, E |
| Alert delivery paths | 6 (section 4) | section 4 |
| Owner-raised problems checked | 8: 2 with no signal (review records; server 2 idle), 4 with a Monitor read and no alert (unspent allowance, news intake, read-only research, retro follow-ups), 2 with a rule that existed but did not cover the case (server 1 overload; journal errors) | section 5 |

Classes used in section 3: **A** acts on state without a person (dispatch, restart, pull, delete, backup, upgrade, lane switch, merge enqueue). **B** wakes or notifies a session or person. **C** writes metrics, state or a report only. **O** OS or vendor maintenance.

## 1. Monitor API routes that report health, alerts, pace, backlog or errors

Handler column: `file:line` of the route decorator (or of the handler definition where the decorator was not located). Readers are from `git grep` across this repository, the product repository and the private infrastructure repository, tests excluded. A "docs only" reader means a Markdown reference and no page, skill or code consumer. Doc mentions are not runtime reads.

### 1A. Health, alerts, fleet and comms

| Route | Handler | What it signals | Readers found |
| --- | --- | --- | --- |
| `GET /api/health` | `lu_machinery/api/main.py:1628` | API process health, version | health checks, tests, agent docs |
| `GET /api/ops/v1/alerts` | `lu_machinery/api/ops_router.py:652` | Firing Alertmanager alerts in plain English; unlisted names become `UnrecognizedAlert` (`ops_router.py:631`) | `dashboards/index.html`, `orient_steering.py`, `snapshot_store.py`, cto skill recipes |
| `GET /api/ops/v1/disk` | `ops_router.py:964` | Disk use per host, filesystem and category, against retention limits | `dashboards/index.html`, `snapshot_store.py`, `hygiene/disk_census.py` |
| `GET /api/ops/v1/load-samples` | `ops_router.py:981` | CPU load attribution by command name | docs only |
| `GET /api/ops/v1/test-slots` | `ops_router.py:72` | Test-slot holders and queue waits | docs; `common/test_slots.py` |
| `GET /api/ops/v1/retention/latest` | `ops_router.py:36` | Latest retention run | none found |
| `GET /api/fleet/health` | `lu_machinery/api/fleet_router.py:809` | Fleet health | docs only |
| `GET /api/fleet/overview` | `fleet_router.py:1177` | Unified fleet observer: requests, jobs, messages, dead letters, operations health | docs only |
| `GET /api/fleet/operations` | `fleet_router.py:788` | Batch progress for operations panels | docs; product `scripts/project_api/batch_progress.py` |
| `GET /api/fleet/requests` | `fleet_router.py:1732` | Durable Fleet Comms requests | `snapshot_store.py`, docs |
| `GET /api/fleet/deliveries` | `fleet_router.py:1480` | Fleet Comms delivery records | `dashboards/comms.html`, `snapshot_store.py`, cto skill recipes |
| `GET /api/fleet/seats` | `fleet_router.py:1334` | Seats with queued counts and last activity | `dashboards/comms.html`, `dashboards/fleet.html`, `snapshot_store.py` |
| `GET /api/fleet/workers/v1` | `lu_machinery/api/fleet_workers_router.py:73` | AI worker map per host; reported or unreported status | `dashboards/fleet.html`, `snapshot_store.py`, docs |
| `GET /api/fleet/projects/v1` | `lu_machinery/api/project_state_router.py:358` (def) | Per-host checkout against origin, service SHA drift, attention items | `project_state_local.py`, `host_context.py`, docs |
| `GET /api/fleet/authority/jobs` | `fleet_router.py:1962` (def) | Authority queue jobs | docs only |
| `GET /api/comms/v1/plane-status` | `lu_machinery/api/comms_router.py:80` | Message plane status | docs only |
| `GET /api/comms/v1/metrics` | `comms_router.py:648` | Fleet Comms metrics | `dashboards/comms.html`, `dashboards/fleet.html`, `snapshot_store.py` |
| `GET /api/comms/v1/dead-letters` | `comms_router.py:672` | Dead-lettered messages | `dashboards/comms.html`, `snapshot_store.py` |
| `GET /api/comms/inbox` | `comms_router.py:140` | Body-free inbox counts | `lu_machinery/session_start.sh`, workflow rule (agents read at cycle start) |
| `GET /api/session-streams/v1/health` | `lu_machinery/api/session_streams_router.py:678` | Session-stream store health | docs only |
| `GET /api/session-streams/v1/coordinators` | `session_streams_router.py:585` | Coordinator roster, waits and 24h results | `dashboards/index.html`, `snapshot_store.py` |
| `GET /api/epics/v1/health` | `lu_machinery/api/epics_router.py:548` | Remote epic registry health | `session_supervisor/remote.py`, docs |
| `GET /api/cluster/readiness` | `lu_machinery/api/cluster_router.py:225` | Storage-seam authority readiness | `ai_agent_bridge/monitor_client.py` |
| `GET /api/occupancy` | `lu_machinery/api/occupancy.py:884` | Opaque host occupancy, burn state, attention items | docs; product architecture docs; dispatch (contract consumer) |

### 1B. Telemetry, pace, backlog and stalled work

| Route | Handler | What it signals | Readers found |
| --- | --- | --- | --- |
| `GET /api/telemetry/v1/errors` | `lu_machinery/api/telemetry_router.py:1027` | Error telemetry | `dashboards/telemetry.html`, `orient_steering.py`, cto skill recipes |
| `GET /api/telemetry/v1/triggers` | `telemetry_router.py:1044` | Trigger telemetry | `dashboards/telemetry.html`, docs |
| `GET /api/telemetry/v1/deploy-check` | `telemetry_router.py:1060` | Deploy check readings | `dashboards/telemetry.html`, docs |
| `GET /api/telemetry/v1/capacity` | `telemetry_router.py:1068` | Capacity readings | `dashboards/telemetry.html`, `snapshot_store.py` |
| `GET /api/telemetry/v1/process-report` | `telemetry_router.py:1093` | Process report | `dashboards/telemetry.html`, `telemetry/process_report.py` |
| `GET /api/telemetry/tool-timings` | `telemetry_router.py:266` (def) | Tool timing readback | product `docs/MONITOR-API.md`; writer hook `tool-timing.sh` |
| `GET /api/state/pace/v1` | `lu_machinery/api/state_router.py:4658` | Weekly subscription pace and 5-hour window per account; unknown stays unknown | `snapshot_store.py`; contract consumers index page, operators, agents |
| `GET /api/state/routing-budget` | `state_router.py:3624` | Per-agent soft-cap burn, routing recommendation, pool headroom | `dashboards/subscriptions.html`, `dashboards/model-stats.html`, CI gate, rules, skills (72 files) |
| `GET /api/state/owner-waits/v1` | `lu_machinery/api/journal_router.py:881` (def), mounted at `main.py:2772` | Decisions and actions waiting on the owner | `dashboards/machinery.js`, `orient_steering.py`, `snapshot_store.py`, cto recipes |
| `GET /api/state/reviewer-ghosts/{track}` | `product:scripts/project_api/reviewer_ghosts_router.py:97` | Reviewer ghosts per track | docs only |
| `GET /api/state/track-health/{track_id}` | `product:scripts/project_api/state_router.py:728` | Track health | docs only |
| `GET /api/state/review-coverage` | `product:scripts/project_api/state_router.py:447` | Review coverage | docs only |
| `GET /api/state/build-status/{track_id}` | `product:scripts/project_api/state_router.py:477` | Build status | docs only |
| `GET /api/batch/failures` | `product:scripts/project_api/batch_router.py:98` | Failure queue | docs only |
| `GET /api/batch/dispatcher` | `product:scripts/project_api/batch_router.py:60` | Dispatcher state | docs only |
| `GET /api/batch/usage` | `product:scripts/project_api/batch_router.py:107` | Batch usage | `lu_machinery/agent_runtime/usage.py` (producer side); docs |
| `GET /api/decisions/stale` | `product:scripts/project_api/decisions_router.py:102` | Stale decisions | docs only |
| `GET /api/decisions/budget` | `product:scripts/project_api/decisions_router.py:113` | Decision budget | docs only |
| `GET /api/atlas-jobs/health` | `product:scripts/project_api/atlas_jobs_router.py:390` | Atlas job health | docs; product runbook |
| `GET /api/cto/retros` and `/api/cto/retros/{date}` | `lu_machinery/api/cto_retros_router.py:137`, `:171` | Retros, decisions and each decision's delivery status | `dashboards/retros.html`, cto skill recipes, `retro_ledger.py` |
| `GET /api/issues/upkeep` | `lu_machinery/api/issues_router.py:297` | Likely duplicates, already-fixed, stale and no-stream issues | `hygiene/issue_upkeep.py`; cto contract consumer |

### 1C. Subscriptions, runtime, git, news and summaries

| Route | Handler | What it signals | Readers found |
| --- | --- | --- | --- |
| `GET /api/ai-accounts/v1` | `lu_machinery/api/ai_accounts.py:744` (def) | Server-ranked limits: weekly, 5-hour and credit run-outs; unspent-headroom verdict per account | `dashboards/subscriptions.html`, `dashboards/ai-accounts.html`, cto cycle |
| `GET /api/runtime/subscriptions` | `lu_machinery/api/runtime_router.py:3281` | Each subscription's weekly usage, unspent verdict, pace and renewal | `lu_machinery/api/subscriptions.py`; contract consumers index page, agents, operators |
| `GET /api/runtime/transport-health` | `runtime_router.py:3033` | Cached transport health | prompts, `codex-hooks` runbook, docs |
| `GET /api/credits` | `lu_machinery/api/credits_router.py:179` | Per-page credits gauges | `credits/__main__.py`, docs |
| `GET /api/git/pull-requests` | `lu_machinery/api/git_hygiene_router.py:1968` | Open PRs, CI rollup, review status, queue position | `dashboards/fleet.html`, `dashboards/pull-requests.html`, cto recipes, drive-epic |
| `GET /api/git/cleanup` | `git_hygiene_router.py:2058` | Cleanup dry-run | `git_prometheus.py` (exporter); full-send skill |
| `GET /api/news` | `lu_machinery/api/news_router.py:196` | Project news and security advisories, newest first | `dashboards/news.html`; intake writer `intake/persist.py` |
| `GET /api/monitor/brief/v1` | `lu_machinery/api/main.py:2100` | Daily brief: needs answer, blocked work, limits, machinery trouble (alerts, work failures) | `dashboards/index.html`, `orient_steering.py`, `snapshot_store.py` |
| `GET /api/orient` | `main.py:1950` | Agent and dashboard orientation snapshot; red pools first | `dashboards/orient.html`, `dashboards/index.html`, session-setup hook, cto skills |

Gaps found in section 1:
- `GET /api/comms/live-activity` appears in the live schema, but no handler was located by name in the tracked code of the three repositories. Not classified.
- `GET /api/ops/v1/retention/latest` has no reader in any repository.
- Most of the 1B product routes are referenced by docs only in the three repositories searched.

## 2. Alert rules

- **Definitions.** 142 rule definitions across 22 files in the private infrastructure tree, 139 distinct names. Severities: 106 warning, 32 critical, 2 info, 1 heartbeat (`Watchdog`), 1 templated. Per-rule file, line, severity and annotation are in private detail A.
- **Runbook links.** None of the 142 definitions carries a runbook link. 13 carry a text pointer in an `action:` annotation (for example a `runbooks/...` path). 129 have no runbook reference at all. The private alert inventory (`docs/runbooks/alert-inventory.md` in the infrastructure repository) has an Owner, Coverage and Action column for most rule families. Its latest census is dated 2026-12-05. It does not list 7 rule names (private detail B).
- **Display.** The Monitor shows only the names in its text map. Eight rule names are not in the Monitor's fixture list: seven real names (`AuditdServiceInactive`, `BotGatewayDeliveryUnwaked`, `BotGatewayWakeProbeFailed`, `KernelTlsMitigationUnconfirmed`, `TempoDiskUsageOverBudget`, `TempoScrapeDown`, `TraceArrivalStalled`) and the templated `StateRootDiskGrowth` family, which the Monitor handles by prefix (`ops_router.py:629–630`). The seven real names render as `UnrecognizedAlert` (`ops_router.py:631`). **`BotGatewayWakeProbeFailed` is firing now and is shown as `UnrecognizedAlert`**, with no meaning or next step.
- **Watchdog.** `Watchdog` is the dead-man heartbeat. It is reported as a flag, not a firing alert (`ops_router.py:104`, applied at `:626`), and it is the only alert that reaches a push target (section 4).
- **Grafana.** Unified alerting is enabled in the Grafana configuration, but the private tree has no provisioned alert rules or contact points. Grafana is not an alert destination.
- **Live state at read time.** Active alerts: a Monitor-visible set of 13 rows (`CliHealthBehind`, `DiskAlmostFull`, `DiskCensusIncomplete` x2, `LuFleetRepositoryGrowth` x2, `PRNeedsOwner`, `SecretAgeUnknown` x2, `SecretInventoryUntrackedFile`, `SecurityAlertsOpen`, `StateRootDiskGrowthMachinery`, `UnrecognizedAlert` x1) plus the heartbeat. Alertmanager's active set matches this count. Alert labels and annotations are withheld by design (`lu_machinery/api/route_contracts.py`, entry for `/api/ops/v1/alerts`).

## 3. Timers and watchers

Full per-timer rows with description, executable and class are in private detail C, D and E. The totals below are from the same captured output.

### 3.1 Server 1 user-scope timers (58): A 26, B 15, C 17

- **A (acts on state):** dispatch of approved CTO briefs; four fast-forward repository pulls (two also restart services); merge-queue keeper with `--apply`; reconcile sweep with `--apply` (marks dead-process tasks crashed and releases stale claims); sources-watchdog restart of a hung server; seven retention, expiry, worktree and cache cleanup jobs; a lane-switch job that moves a lane to another model at a usage cap; a driver keeper that sends input to tmux driver panes; a merge-queue requeue prover; backup, offsite copy and restore-test jobs; CLI upgrade; Cursor plugin pin enforcement.
- **B (wakes or notifies):** Fleet Comms `cto` channel posts from the SRE watch, pace watch, error digest, merge-queue stale alert and process report; wake notices to a CTO or QA session (CTO wake, ITSEC wake, Pages smoke, QA retest watch); stale-PR owner nudge and escalation; usage-threshold and overnight-count notices to the optional CTO webhook; the external-mail bridge; epic-roster issue update.
- **C (report only or state write):** textfile writers (disk census, CTO scorecard, metrics), data-tier tests, issue-quality and project-state reports, throughput and stalled-work reports, quota history sample, usage cache refresh, offsite check and freshness jobs, host verify, the driver job watch (report only by its own description), advise-only capacity pick, and a read-only process check.

### 3.2 Server 1 system-scope timers (44) and server 2 timers (32 system, 3 user)

Unique names across both servers: 47. Classes: **O** (OS vendor maintenance: apt, dpkg, fstrim, logrotate, man-db, sysstat, tmpfiles, scrub, snap, Ubuntu Pro, update notifier, motd): 18. **A**: database backups (2 on server 1), monthly package upgrade, reboot gate, safe cleanup, remote job sweep: 6. **B**: the dead-man heartbeat timer, which posts to the `cto` channel: 1. **C** (textfile collectors, node-exporter collectors, release rehearsal, post-reboot verify, secret staleness, security scan, sources selection, Litestream lag, Loki disk usage, temp textfile, host patching textfile): 22.

Two notes:
- The intake timer (daily news intake) is absent from all four timer lists (server 1 user and system, server 2 user and system).
- Server 2's user timers are disk census, CLI update and launchpad cache cleanup.

## 4. Alert delivery paths (current)

1. **Monitor pull (ordinary alerts).** Alertmanager has no push target for ordinary alerts: the receiver that handles them has no destination configured. The Monitor reads active alerts from loopback Alertmanager (`ops_router.py:652`) and the home page displays them. Reads are cached for 15 seconds (per the route contract).
2. **Dead-man heartbeat to Fleet Comms.** The `Watchdog` heartbeat goes to a relay on each host, and the dead-man timer publishes a firing or resolved message to the `cto` channel, addressed to `claude-cto` (`lu_machinery/fleet_comms/authority.py:134`).
3. **Fleet Comms `cto` channel.** Watchers and bottleneck alerts publish to `cto` with recipient `claude-cto` (`lu_machinery/fleet_comms/bottleneck_alerts.py:400`). This is the primary push path for the class-B timers in section 3.
4. **Optional CTO webhook.** A helper posts short summaries to a configured URL. The usage-threshold notice (private detail) states in its docstring that an unconfigured webhook or a failed send logs one journal line and posts nothing.
5. **External-mail bridge.** A timer bridges Fleet Comms threads to external mail threads. No other mail sender was found in the tracked trees.
6. **Host mail helper: none found.** `git grep` of this repository for `mail -s`, `sendmail`, `smtplib`, `msmtp` and `mailx` (outside tests) returns no matches. The private tree has no other mail sender.

Fleet Comms delivery failures and dead letters have alert rules in the private tree, but the rules deliver to the Monitor, not to a person.

## 5. Owner-raised problems and whether a signal existed

| Problem | Signal that existed | Evidence | Acted on |
| --- | --- | --- | --- |
| Finished reviews `rev-14118-47745eab-m` and `rev-kd4765-f8db224d-m` finished 08:55Z, recorded 10:03Z | **None found.** No alert concerns review-record lag. The IDs appear in no tracked repository, so the review record's source is outside git. | `git grep -F` for both IDs in the three repositories: 0 matches. No rule name mentions reviews, and no rule expression or comment concerns review-record lag (private rule files). | Not applicable |
| Unspent Claude allowance | Monitor verdict on `/api/ai-accounts/v1` and `/api/runtime/subscriptions`. Alerts for unspent headroom were removed on 2026-12-05 (private alert inventory). The remaining pool rule fires only when a pool runs out. Class-B `pace-watch` posts on change. | At read time, the four Claude-labelled accounts were two `red` (`unspent_urgent`) and two `runs_out`. | Not recorded |
| Server 1 overload | `HostCpuPressure` exists (private). `/api/ops/v1/load-samples` exposes CPU attribution. `DiskAlmostFull` was firing (the Monitor row names no host). | At read time: the primary host's 1-minute load was about 10 on 16 CPUs, with no CPU alert firing; its disk was at 87.5%, above the 85% warning. One reading cannot confirm a past overload. No history query was made. | Not recorded |
| Server 2 idle (secondary, peer host) | **No alert or attention item fired.** The empty-host attention item did not run for this host at read time. | `occupancy.py:139–147`: the attention path runs only when `idle_or_empty` is true. `occupancy.py:450–455`: a host is `active` if any single burn source is `active`. At read time the peer host had zero occupants but its `atlas_job` burn source was `active`, so the code did not treat it as idle. | Not recorded |
| Journal errors (infrastructure issue #2275, opened 2026-12-20 10:00Z, still open) | A daily error digest to the `cto` channel (private detail, class B). One burst rule (private): at least 20 errors in 5 minutes per host and unit. | Issue #2275 asks for fingerprinting, alerting and tracking of the current errors. A low-rate error stream does not trip the burst rule. | Issue open |
| Daily news intake never scheduled | `GET /api/news` exists; no alert or freshness rule for news. | `docs/runbooks/daily-intake.md:132–134`: the 05:30 UTC timer "lands separately in machinery-infra". No intake timer on any host. `/api/news?since=7d` returned `total: 0`. The private intake role is gated behind an explicit opt-in tag. | Not scheduled |
| Research tasks started read-only | Dispatcher maps `--mode read-only` to role `research` (`lu_machinery/dispatcher/cli.py:922`; `runtime_context.py:350`). `no_deliverable` is a terminal dispatch status. | No alert rule references `no_deliverable` (0 matches in the rule files). The Routing page's route `GET /api/runtime/routing` lists one row per dispatch and review seat over 24 hours (`lu_machinery/api/runtime_router.py`). | Not recorded |
| Retro follow-ups not acted on | `GET /api/cto/retros` shows each decision's delivery status. | Latest retro (2026-12-13) has 5 decisions: `done` 1, `in_progress` 3, `slotted` 1, `not_started` 0 (`/api/cto/retros/2026-12-13`). No rule name mentions retros or decisions. | Three in progress and one slotted at read time |

## 6. Facts the design still needs and does not yet have

- Source of the review record (where finished reviews are stored and how "recorded" is set). It is not in any tracked repository.
- Handler for `GET /api/comms/live-activity`.
- Whether each Monitor route has a runbook, and whether each timer and watcher writes an audit record beyond its journal output. Not checked here.
- Historical CPU and load for server 1 (the overload claim needs a time series, not a single reading).
- The exact runbook owner for each alert family. The private alert inventory names an owner per family (SRE, CTO, OMD), but this was not cross-checked against the rule files.
