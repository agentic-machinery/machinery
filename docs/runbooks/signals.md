# Signal handling runbook (slice 1)

Public reference for `lu_machinery/config/signals.yaml` (`signal-registry.v1`) and the
`lu_machinery.signals` CLI (`#3112`, design `docs/research/signal-handling-design-2026-12-20.md`).

> **OPSEC notice:** This repository is public. Numeric thresholds, private alert rules,
> host names, addresses, credentials, and host-specific infrastructure recovery procedures
> live exclusively in the private infrastructure repository and runtime config overlays.

## Common CLI commands

```bash
.venv/bin/python -I -m lu_machinery.signals validate --json
.venv/bin/python -I -m lu_machinery.signals tick --observe-only --json
.venv/bin/python -I -m lu_machinery.signals status --json
.venv/bin/python -I -m lu_machinery.signals ack \
  --case-id <case-id> --actor <lane> --deadline <ISO-UTC> --reason lane_triage
.venv/bin/python -I -m lu_machinery.signals accept \
  --case-id <case-id> --signal-id <signal-id> --actor <lane> --owner <lane> \
  --review-by <YYYY-MM-DD> --workaround "<neutral summary>" \
  --return-metric <metric> --return-threshold <number>
.venv/bin/python -I -m lu_machinery.signals circuit-reset \
  --signal-id <signal-id> --actor <lane> --reason owner_circuit_reset
.venv/bin/python -I -m lu_machinery.signals problem add \
  --summary "<neutral summary>" --owner <lane> --gap-class <class> --actor cto
.venv/bin/python -I -m lu_machinery.signals problem close \
  --problem-id <id> --signal-id <signal-id> --cause-fix <ref> \
  --replay-test <ref> --control-check <ref> --action-ledger-id <n> --actor cto
```

External alerts carry only level, opaque category, random non-sequential case reference
(`SIG-…`), and UTC timestamp. Always open the loopback Monitor or run `signals status --json`
to inspect the underlying subject and evidence reference.

## Monitor API unhealthy

- **Signal ID:** `monitor-api-unhealthy` (`act-now`, owner `infra`, parent of Monitor-backed signals)
- **What it means:** Loopback `GET /api/health` is unreachable or reporting a non-`ok` status.
  While breached, child signals continue tracking state in the ledger while suppressing redundant
  child notifications until the parent clears.
- **Response:**
  1. Verify whether loopback `GET /api/health` responds on the Monitor service.
  2. Acknowledge the case with a follow-through deadline via `signals ack`.
  3. Follow the Monitor service recovery procedure in the private infrastructure repository.
  4. Confirm the next tick records `verified` and `resolved` and reassesses child signals.

## Monitor page list

`monitor-pages-stale` tells the Monitor lane when `GET /api/state/pages/v1` stops
returning a fresh, usable list. A live collector heartbeat can coexist with a stalled job.
The first check with a list older than seven minutes triggers the normal `act-now` escalation.
Only the escalation sends a message. The proposal handler stays in observe mode.
A Monitor API outage suppresses duplicate child alerts.

1. Acknowledge the case with a follow-through deadline using `signals ack`.
2. Compare the list's `collected_at`, `age_s` and `stale` with the last successful
   `state:pages:v1` collection. Check for timeouts, an unavailable source or an empty list.
3. Restore publication and confirm that a fresh list with page identities resolves the case
   on the next tick. A successful health check alone cannot clear it.

## Retro decisions overdue

- **Signal ID:** `retro-decisions-overdue` (`this-week`, owner `cto`, `propose` mode)
- **What it means:** One or more open retro decisions have `review_by <= today`, or the newest
  retro ledger exceeds its configured cadence (`retro-missed`). Exit 2 / unreadable ledgers emit
  `UNKNOWN` and never clear open cases.
- **Response:**
  1. Run `.venv/bin/python -I -m lu_machinery.retro_ledger validate docs/cto/retros --as-of <YYYY-MM-DD>`
     against the retro repository checkout.
  2. Give each due decision a verified disposition (`status`, `status_reason`, `evidence`, `updated`)
     or a justified new `review_by` per `#2897`.
  3. Acknowledge the case if remediation is in progress, then confirm the case resolves on the next tick.

## Monitor dashboard reports

The five-minute loop checks the trusted and public process reports separately. Monitor gets an
act-now notice for each affected view. The proposal handler stays in observe mode to avoid a
duplicate. The daily CTO publication and the weekly completeness check serve different purposes.

Check the affected job's last successful output, including both parent timeouts and child
errors with TimeoutError. Check public visibility confirmation before diagnosing public HTTP 503.
The trusted job has a 300-second freshness budget. The API can flag an ordinary refresh after
120 seconds, so the loop checks generation time. The public endpoint also enforces its shorter
visibility deadline. A missing, empty, unreadable or wrong-scope response cannot clear the case.
Confirm a current report with measures in the affected view before closing the incident.

## Telemetry completeness

- **Signal ID:** `telemetry-completeness` (`this-week`, owner `monitor`, `propose` mode)
- **What it means:** Live `/api/telemetry/v1/process-report` or `/api/telemetry/v1/errors?window=7d`
  shows an unknown share above the private overlay threshold, a measure with no recorded source or
  denominator (`result.gaps`), or settled runs with `settlement_cause_not_recorded` above threshold.
  Missing overlay thresholds or stale readings emit `UNKNOWN`.
- **Response:**
  1. Inspect `.venv/bin/python -I -m lu_machinery.telemetry.query process-report` and
     `/api/telemetry/v1/errors?window=7d` on loopback Monitor.
  2. Acknowledge the case (`signals ack`) or record a bounded `#2897` known-bug decision (`signals accept`)
     with a workaround, owner, `review_by <= 90` days, and return threshold.
  3. Fix the underlying emitter/ingestion gap at source; verify the detector clears on a fresh reading.

## Operator CLI signed out

- **Signal ID:** `operator-cli-signed-out` (`act-now`, owner `infra`, `escalate_owner_immediately: true`,
  `security_sensitive: true`)
- **What it means:** `CliHealthSignedOut` is active on `/api/ops/v1/alerts`. Because only the
  operator can renew interactive sign-in credentials, escalation goes directly to the operator
  channel without waiting on the CTO hop. Known-bug acceptance is unconditionally refused (`#2897` Rule 5).
- **Response:**
  1. Open loopback Monitor (`/api/runtime/logins` or `/api/ops/v1/alerts`) to identify the affected CLI seat.
  2. Perform operator re-authentication using the procedure in the private infrastructure repository.
  3. Confirm `CliHealthSignedOut` clears and the ledger appends `verified` and `resolved`.

## Review verdict unrecorded

- **Signal ID:** `review-verdict-unrecorded` (`this-week`, owner `cto`, `observe` / manual in slice 1)
- **What it means:** A formal cross-family review settled without a matching trusted verdict on the
  PR head. Slice 1 strictly forbids automated verdict publication from the handler loop.
- **Response:**
  1. Verify the PR head SHA, review task attestation (`resolved_model_known`, `resolved_model`),
     and prior finding outcomes.
  2. Route the task to the authorized author or driver lane to run `record_cf_verdict` or resolve
     head drift per `docs/runbooks/ci-gate.md`.

## Backup and WAL health

- **Signal ID:** `backup-and-wal-health` (`act-now`, owner `infra`, `lost_data_risk: true`,
  egress owned by Alertmanager in slice 1)
- **What it means:** Backup freshness, WAL archiving, replica lag, or evidence-store integrity
  alerts fired. Known-bug acceptance is unconditionally refused (`#2897` Rule 5).
- **Response:**
  1. Inspect firing alerts on loopback `/api/ops/v1/alerts`.
  2. Execute the backup and WAL recovery procedure in the private infrastructure repository.

## Security and secrets health

- **Signal ID:** `security-and-secrets-health` (`act-now`, owner `infra`,
  `escalate_owner_immediately: true`, `security_sensitive: true`, egress owned by Alertmanager)
- **What it means:** Certificate expiry, listener audit, secret hygiene, or security alert rules
  fired. Known-bug acceptance is unconditionally refused (`#2897` Rule 5).
- **Response:**
  1. Inspect firing alerts on loopback `/api/ops/v1/alerts` without copying sensitive values to
     public channels.
  2. Follow the security and secret-rotation procedures in the private infrastructure repository.

## Host capacity and disk

- **Signal ID:** `host-capacity-and-disk` (`act-now`, owner `infra`, egress owned by Alertmanager)
- **What it means:** Disk usage, memory/CPU pressure, OOM kills, log-store capacity, or temp
  hygiene alerts fired.
- **Response:**
  1. Inspect loopback `/api/ops/v1/disk`, `/api/ops/v1/load-samples`, and `/api/ops/v1/test-slots`.
  2. Use approved cleanup tools (such as `lu_machinery.hygiene.tmp_sweep`) and the host capacity
     procedures in the private infrastructure repository. Never kill active tasks blindly.

## Service and scrape availability

- **Signal ID:** `service-and-scrape-availability` (`act-now`, owner `infra`, egress owned by Alertmanager)
- **What it means:** Service probes, scrape targets, systemd unit health, log shipping, or
  journal error-burst alerts fired.
- **Response:**
  1. Inspect loopback `/api/ops/v1/alerts`, `/api/ops/v1/incidents`, and `/api/cluster/readiness`.
  2. Triage journal error fingerprints via `lu_machinery.ops.error_digest` and follow the service
     recovery procedures in the private infrastructure repository.

## Scheduled job overdue

- **Signal ID:** `scheduled-job-overdue` (`this-week`, owner `infra`, egress owned by Alertmanager)
- **What it means:** A packaged systemd timer or scheduled intake/rehearsal job missed its cadence
  or exited with a failure status. A healthy run that finds zero items is not a failure.
- **Response:**
  1. Check the job's own status report (for example `/api/news` or `/api/releases/v1`) and timer
     status in the private infrastructure environment.
  2. Fix the underlying failure before re-triggering the job.

## Fleet coordination and watchers

- **Signal ID:** `fleet-coordination-and-watchers` (`this-week`, owner `cto`, egress owned by
  existing watchers in slice 1)
- **What it means:** Coordinator health, Fleet Comms delivery/job failures, stalled work, ownerless
  PRs, CI recovery bursts, or merge-queue stalls were reported by existing watchers.
- **Response:**
  1. Inspect loopback `/api/session-streams/v1/coordinators`, `/api/fleet/deliveries`,
     `/api/git/pull-requests`, and `/api/state/owner-waits/v1`.
  2. Follow `docs/runbooks/ci-gate.md` and CTO recipes for ownership, queue recovery, or lane restarts.

## Subscription allowance and usage

- **Signal ID:** `subscription-allowance-and-usage` (`this-week`, owner `cto`, egress owned by
  `account_watch` in slice 1)
- **What it means:** Subscription pool headroom, drain pacing, or usage-cache freshness warnings
  were reported.
- **Response:**
  1. Inspect loopback `/api/state/pace/v1`, `/api/runtime/subscriptions`, and `/api/state/routing-budget`.
  2. Follow `docs/runbooks/account-watch.md` to queue bounded work or repair stale usage collection.
