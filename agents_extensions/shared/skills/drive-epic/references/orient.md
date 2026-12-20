# Orient, inbox count, topology (drive-epic §0, §0b, §1)

Read at cold start and whenever you lose track of fleet state. The §0a inbox drain itself is
stated once in the core `SKILL.md` loop.

## §0. Orient

Read the pinned provider facts in `.claude/<lane>-epic/DRIVER-STATE.md`, then run
`lu-driver-state render --lane <lane>` for open work and `lu-driver-state check --lane <lane>`
(your assigned lane key). `lu-driver-state` is a wrapper the launcher environment puts on `PATH`,
not a command of the installed release (full syntax in [handoff](handoff.md)); if
`lu-driver-state render --help` fails, whether the wrapper is absent or its backing executable is
missing, report that failure to the CTO and do not hand-edit tracker state. Treat `UNOWNED`, `STALE` and `OVERDUE` findings as a worklist. Read the
program and plan first (the `operator_order` item and its child `goal` items; `lu-driver-state
show <id>` gives full history), then standing orders, the latest `handoff_note`, in-flight work,
blockers, decisions and next actions. The database is the lane's handoff; the markdown file is
only a pointer ([handoff](handoff.md)).

```bash
.venv/bin/python -m lu_machinery.fleet_comms cold-start-board   # cold-start first action
curl -sS --max-time 2 "http://127.0.0.1:8765/api/orient?lean=true" || true
"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.api.orient_steering --seat driver  # Monitor steering snapshot
"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.fleet_comms fleet progress  # dispatch and idle-settle exceptions
curl -sS --max-time 2 "http://127.0.0.1:8765/api/comms/v1/plane-status"  # message-plane mode
```

The steering snapshot is a pointer, not evidence: each section says `fresh`, `stale` or
`unknown`, and the question-to-route table in the CTO
[recipes](../../cto/references/recipes.md#which-monitor-read-answers-which-question) names where
to read the detail; run `gh` by hand only for what no Monitor read covers.

`cold-start-board` probes fleet, plane and stream state so you orient from live data. Query the
plane mode fresh. Check `/api/issues/streams` against native GitHub issue parents and the
stream handoff. Use Monitor's `/projects`, `/api/milestones` and
`/api/git/pull-requests` for project progress and PR status. Verify linked issues, PR heads,
review and CI against GitHub and Fleet records before acting. Fleet progress reports
exceptions across streams. Missing, stale or partial evidence leaves the affected scope
unknown. Never infer an empty queue or permission to dispatch from it.

Know your `SESSION_EPIC`, stream and handoff slot; the launcher already claimed the lease, so
never open or resume it. Session health by seat: **gemini** has a canary lane
(`.venv/bin/python -m lu_machinery.session_canary.gemini_lane mint --epic <epic>`); **Claude** and
**Sonnet** use the native SessionStart and PostCompact hooks plus `thread-rollover`.

## §0b. Fleet Comms inbox count — cold start

The prompt hook `check-agent-inbox.sh` (`agents_extensions/shared/hooks/`) reports queued
deliveries, and this body-free count is the one-shot equivalent:

```bash
curl -sS --max-time 2 "http://127.0.0.1:8765/api/comms/inbox?agent=$SESSION_HANDOFF_AGENT"
```

It never reads a body and never claims a delivery; the §0a / §4a / §5a / §8a drains in the core
loop still read, apply and acknowledge everything it points at.

## §1. Read topology and metrics (query it, never hold it)

```bash
curl -sS "http://127.0.0.1:8765/api/comms/v1/metrics"        # efficiency metrics (no content)
curl -sS "http://127.0.0.1:8765/api/fleet/seats"             # queued deliveries per seat
curl -sS "http://127.0.0.1:8765/api/fleet/deliveries?state=running&since=all"  # claimed, not acknowledged
curl -sS "http://127.0.0.1:8765/api/comms/v1/dead-letters?since=all"   # stuck deliveries
```

When the Monitor does not answer, `.venv/bin/python -I -m lu_machinery.fleet_comms` has the same
reads: `plane-status`, `deliveries pending`, `metrics`, `backlog` and `dead-letters`.

Per-lane budget health and the pace check before dispatch are in
[routing-and-dispatch](routing-and-dispatch.md#3-route-by-model--harness-fit).
