# Orient, inbox count, topology (drive-epic §0, §0b, §1)

Read at cold start and whenever you lose track of fleet state. The inbox drain is in the [SKILL.md](../SKILL.md) loop.

## §0. Orient

1. Read the pinned provider facts in `.claude/<lane>-epic/DRIVER-STATE.md`, then run `lu-driver-state render --lane <lane>`
   and `lu-driver-state check --lane <lane>`. The launcher puts that wrapper on `PATH`; it is not part of the release. If
   `lu-driver-state render --help` fails, report it to the CTO and never edit tracker state by hand.
2. Read the program and plan first (the `operator_order` item and its `goal` items; `lu-driver-state show <id>` gives full
   history), then standing orders, the latest `handoff_note`, in-flight work, blockers, decisions and next actions. Treat
   `UNOWNED`, `STALE` and `OVERDUE` findings as a worklist. The database is the handoff; the markdown file only points to it.
3. Orient from live data:

   ```bash
   .venv/bin/python -m lu_machinery.fleet_comms cold-start-board   # cold-start first action
   curl -sS --max-time 2 "http://127.0.0.1:8765/api/orient?lean=true" || true
   "$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.api.orient_steering --seat driver  # Monitor steering snapshot
   "$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.fleet_comms fleet progress  # dispatch and idle-settle exceptions
   curl -sS --max-time 2 "http://127.0.0.1:8765/api/comms/v1/plane-status"  # message-plane mode
   ```

4. Check `/api/issues/streams` against native GitHub issue parents and the stream handoff. Monitor's `/projects`,
   `/api/milestones` and `/api/git/pull-requests` show project and PR progress; the CTO
   [recipes](../../cto/references/recipes.md#which-monitor-read-answers-which-question) say which read answers which question.
   Run `gh` by hand only for what no Monitor read covers, and verify issues, PR heads, review and CI on GitHub and in the Fleet records before you act.

The steering snapshot, which a Claude driver also gets at SessionStart and after every compaction, points to evidence and is
none itself: each section says `fresh`, `stale` or `unknown`. Missing, stale or partial evidence leaves that scope unknown.
Never infer an empty queue or permission to dispatch from it.

Know your `SESSION_EPIC`, stream and handoff slot. The launcher claimed the lease; never open or resume it. Session health by
seat: **gemini** has a canary lane (`.venv/bin/python -m lu_machinery.session_canary.gemini_lane mint --epic <epic>`);
**Claude** uses the native SessionStart and PostCompact hooks plus `thread-rollover`.

## §0b. Fleet Comms inbox count

The prompt hook `check-agent-inbox.sh` reports queued deliveries. This one-shot count reads no body and claims nothing, so the
drains still have to run:

```bash
curl -sS --max-time 2 "http://127.0.0.1:8765/api/comms/inbox?agent=$SESSION_HANDOFF_AGENT"
```

## §1. Read topology and metrics (query it, never hold it)

```bash
curl -sS "http://127.0.0.1:8765/api/comms/v1/metrics"        # efficiency metrics (no content)
curl -sS "http://127.0.0.1:8765/api/fleet/seats"             # queued deliveries per seat
curl -sS "http://127.0.0.1:8765/api/fleet/deliveries?state=running&since=all"  # claimed, not acknowledged
curl -sS "http://127.0.0.1:8765/api/comms/v1/dead-letters?since=all"   # stuck deliveries
```

When the Monitor does not answer, `.venv/bin/python -I -m lu_machinery.fleet_comms` has the same reads: `plane-status`,
`deliveries pending`, `metrics`, `backlog` and `dead-letters`. Lane budgets are in
[routing-and-dispatch](routing-and-dispatch.md#3-route-by-model--harness-fit).
