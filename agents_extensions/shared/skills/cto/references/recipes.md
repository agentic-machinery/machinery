# Recipes and tool quirks

Ways of working earlier CTO sessions settled on. Each procedure lives with its owner; this
file only points there and adds what the CTO seat learned on top.

## Keep tool results small

Write the interpreter and scratch paths out in full in place of `/absolute/bound/python` (the value of
`LEARN_UKRAINIAN_PYTHON`) and the scratch placeholders. Run the capture in its own tool call, check its
exit status, and only after exit 0 run the separate `jq` projection. If either fails, report unknown
with the failed step and exit status. Keep raw replies, probe details and account data private. If a
hook refuses a command, read the reason, check the literal paths and report any remaining refusal with
the hook enabled.

### Scoped dispatch status

For a quick look, read `/api/delegate/tasks/<task ID>?run_nonce=<run nonce>` (409 means another run).
Use the command below for the receipt you act on.

```bash
/absolute/bound/python -I -m lu_machinery.dispatch status '<task ID>' \
  --run-nonce '<run nonce>' > '<absolute private scratch path>/task-status.json'
```

```bash
jq -ecs 'select(length == 1) | .[0] | select(all(.task_id,.run_nonce,.status; type == "string" and length > 0)) |
  {task_id,run_nonce,status,head_sha,delivery_merge_sha,worktree_disposition}' '<absolute private scratch path>/task-status.json'
```

For a predecessor task without a known nonce, omit `--run-nonce` on discovery and
record the full nonce for later reads. Do the same when the capture exits 2 with
`run nonce mismatch`: the file is empty and the task has run again under another nonce.
Verify the returned task ID and nonce before using its state. Select `error`, receipt
fields or nested provenance from the saved JSON on demand.
For long ID lists, count all matching rows and extract the fields for each candidate.
For logs, start with the stage and typed errors (see [Cycle telemetry](#cycle-telemetry)),
then read matching lines with `rg -n` or ranges with `sed -n`. A bounded preview cannot
establish that a record is absent. Use the complete body and fence for authority deliveries.

## Which Monitor read answers which question

Read fleet state from the Monitor; run `gh` by hand only for what no row below covers (one PR's
diff or checks, an issue's comments). Every route is on the loopback Monitor
(`http://127.0.0.1:8765`); an `unknown` or `stale` answer is unknown, never zero.

| Question | Read |
| --- | --- |
| All of it, in one screen | `"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.api.orient_steering --seat cto` (`--seat driver` for a lane) |
| Today's brief: owner answers, blocked work, limits, deliveries, machinery trouble | `/api/monitor/brief/v1` |
| Milestones and their progress | `/api/milestones` |
| What blocks the most work, what is ready now, pool burn against reset | `/api/fleet/model-stats/planning` |
| Open PRs, CI, review and queue state, live workers per project | `/api/git/pull-requests` |
| Owner waits | `/api/state/owner-waits/v1` |
| Burn, headroom and projected use at reset per account | `/api/state/pace/v1` |
| Load, memory and root disk per server | `/api/telemetry/v1/servers` |
| What fills each server's disk | `/api/ops/v1/disk` |
| Open journal incidents: owner, count and age | `/api/ops/v1/incidents` |
| Active dispatches; workers per server; lane coordinators | `/api/delegate/active`; `/api/fleet/workers/v1`; `/api/session-streams/v1/coordinators` |
| Test slots in use and queued | `/api/ops/v1/test-slots` |
| Sign-in state per account | `/api/runtime/logins` |
| Releases and their rollout | `/api/releases/v1`, `/api/releases/v1/<version>` |
| Security advisories and project news (untrusted text) | `/api/news` |
| Duplicate, already fixed and unlinked issues (check `generated_at`) | `/api/issues/upkeep` |
| One PR's whole history | `/api/telemetry/v1/work-item?repo=<key>&pr=<N>` |
| Queued or stuck Fleet jobs | `/api/fleet/authority/jobs?state=queued` |
| Where a document, data store or resource lives | `/api/knowledge/find?q=<words>` |
| Firing alerts | `/api/ops/v1/alerts` |
| Failures by stage and code | `/api/telemetry/v1/errors?hours=6` |
| Lane activity | `/api/journal?since=24h&limit=100` |
| Stream membership and pending links | `/api/issues/streams`, checked against native GitHub issue parents and linked PRs |
| Project goals and blockers | `/projects` |
| Dispatch and idle-settle exceptions | `"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.fleet_comms fleet progress` |
| Signal registry, open cases, ack/accept, and owner-problem gate | `"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.signals {validate\|status\|tick\|ack\|accept\|circuit-reset\|problem}` (`docs/runbooks/signals.md`) |

## Journal and owner promises

Save every page from `/api/journal?since=24h&limit=100`, then repeat for
`type=decision&since=7d&limit=100` and `type=note&since=7d&limit=100`. Follow
`next_offset` with `offset=<next_offset>` until it is null. The journal accepts `24h`,
`7d`, `30d`, `all` or an RFC3339 instant ending in `Z`, a limit of 1–100, and a
`project=<key>` from `projects`. Use a fresh literal scratch filename for each page.

```bash
curl -fsS 'http://127.0.0.1:8765/api/journal?since=24h&limit=100' > '<absolute private scratch path>/journal-page.json'
```

```bash
jq -ecs 'select(length == 1) | .[0] |
  select(.availability == "available") |
  select(((has("status") | not) or .status == "ok") and ((has("heartbeat") | not) or .heartbeat == true)) |
  def nonnegative_integer: type == "number" and . >= 0 and . == floor;
  select((.total | nonnegative_integer) and (.entries | type == "array")) |
  select(has("next_offset") and (.next_offset == null or (.next_offset | nonnegative_integer))) |
  select(all(.entries[]; (.id | nonnegative_integer and . > 0) and all(.type,.project; type == "string" and length > 0))) |
  {availability,total,next_offset,entries:[.entries[] | {id,type,project}]}' '<absolute private scratch path>/journal-page.json'
```

Treat failed reads and `availability` other than `available` as unknown. When present,
`status` must be `ok` and `heartbeat` must be `true`. Read the bodies of incidents, daily digests and candidates
for owner promises. Search all saved decision and note bodies for commitments to the owner
(for example “next”, “for owner review”, or “decisions I need from you”) and open those entries.

Read firing alerts at `/api/ops/v1/alerts`; even an `UnrecognizedAlert` needs an owner.
Save `lu-driver-state owner-wait list --json` and project `.items[] | {id,lane,what}`.
Check every candidate live (command, file or API read) and close satisfied waits. Before
claiming an item is missing, list all candidates in its source. Find each promise's delivery or give
it an owner and date. Before asking the owner, inspect the subject's tracker histories,
related journal entries and owner replies (Jean and Fleet Comms). Record an existing answer
with `lu-driver-state owner-wait answer <ID> --answer '<paraphrase>'`. Take any authorized
action that resolves the wait. If a decision remains, put options needing no owner action
first. Reuse the stable subject key with `owner-wait add --subject`
(for example `machinery#12/merge-grant`) and use any existing open ask the command names.

## Read-only PR metadata

Read the exact PR branch and head before preparing the brief in a separate tool call.

```bash
gh pr view '<PR number>' --repo '<owner/repo>' --json headRefName,headRefOid > '<absolute private scratch path>/pr-head.json'
```

```bash
jq -ecs 'select(length == 1) | .[0] |
  select(.headRefName | type == "string" and length > 0) |
  select(.headRefOid | type == "string" and length == 40 and test("^[0-9a-f]{40}$")) |
  {headRefName,headRefOid}' '<absolute private scratch path>/pr-head.json'
```

## Inbox scope and worker questions

### Drain ordinary deliveries

Use your [session worker ID](startup.md#4-identity-and-inbox) for the entire drain.
For each inbox you own, substitute its exact recipient below. Use a fresh private
scratch file for each receipt. Check the command's exit before reading the file.

```bash
/absolute/bound/python -I -m lu_machinery.fleet_comms deliveries receive \
  --recipient claude-cto --worker-id "$LU_INBOX_WORKER" > '<absolute private scratch path>/received.json'
```

On exit 0, `delivery: null` means nothing is claimable now. Otherwise require
`content_included: true` and read **all** of `delivery.body` with its sender, kind,
message ID, delivery ID and fence. For long bodies, extract the exact text without
an extra newline and read consecutive sections through the end. Never act on a preview.

```bash
jq -ej '.delivery.body | select(type == "string")' '<absolute private scratch path>/received.json' > '<absolute private scratch path>/body.txt'
```

Compare `sha256sum` of that file with `delivery.content_sha256`. Reconcile any earlier
effect by message ID before acting. A `delivery.effect_sha256` means an earlier session
already recorded an outcome for this delivery, so verify that outcome instead of repeating
the work. Otherwise apply the authorized instruction and record its outcome, including any
required [relay confirmation](#publish-orders). An instruction you must hold counts as
applied once its issue records it with an owner and a next action and an open tracker item
links that issue. The successor finds held work through `render`, not by searching issues,
and `render --lane cto` lists only some kinds. Give the item one of these: `operator_order`,
`standing_order`, `goal`, `inflight`, `blocker` or `owner_wait`.

For a `claude-cto` delivery without an `effect_sha256`, save the recorded outcome's text in
private scratch and bind its `sha256sum` to the delivery. If you stop before the
acknowledgment, your successor sees it. Skip this command for every other inbox, which
refuses it, and for a delivery that already carries a digest.

```bash
/absolute/bound/python -I -m lu_machinery.fleet_comms deliveries effect '<delivery-id>' \
  --worker-id "$LU_INBOX_WORKER" --fence-token '<fence-token>' --sha256 '<outcome digest>'
```

Acknowledge only that applied delivery, at least 15 seconds after claim, with the same
worker ID and its current `delivery.fence_token`.

```bash
/absolute/bound/python -I -m lu_machinery.fleet_comms deliveries ack '<delivery-id>' \
  --worker-id "$LU_INBOX_WORKER" --fence-token '<fence-token>'
```

Require exit 0, the matching delivery ID and `state: acknowledged`. Repeat receive
until null. On lost output, receive again and reconcile before repeating an effect.
Leave unread, refused or uncertain work unacknowledged. Record the ID, owner and
next action and resolve it before retrying that inbox. A current
lease can replay the same item. Never acknowledge a batch or reuse a stale fence.

### Inbox ownership

The durable recipient is `claude-cto`; the authority refuses publication to per-session names.

Inspect both `claude-epics` and `codex-epics` (see `area_assignments.yaml`,
`epics.slots`) on every start.
Check the epics lease at `/api/session-streams/v1/status/{stream_id}`
(`docs/runbooks/session-streams-monitor-api.md`). Drain that slot as an ordinary consumer
only while no other epics driver holds the lease. Return the drain to that driver when
it resumes. The authority filters legacy supervisory mail out of ordinary claim and replay
and refuses new supervisory mail for ordinary recipients.

Before deciding a worker's request, use `fleet_comms fleet exchange --recipient <task-id>
--since <dispatch time>` with the bare task ID and time from its task record. It lists
sender, time, state and digest across sessions. An empty list or a failed read gives no
proof that no order was sent. If the seat lacks the text of a listed `claude-cto` order,
ask the worker (the reader of that text) to quote it by `created_at` and wait for the quote.
Check `/api/fleet/deliveries?state=dead_lettered`, then `state=failed` (Monitor `/comms`).

## Cycle telemetry

Read `/api/telemetry/v1/errors?hours=6`, `/api/telemetry/v1/capacity?hours=6` and
`/api/telemetry/v1/trace/<task-id>` for stage timelines. `host_id=<opaque-id>` focuses the
first two on an emitter and `host_id=unknown` shows events without server attribution. Only
when the Monitor is down, run the same queries with `"$LEARN_UKRAINIAN_PYTHON" -I -m
lu_machinery.telemetry.query --scope all`. See `docs/runbooks/agent-telemetry.md`.
When telemetry misses the task, stage, attempt or head, check task records, failed logs or
JUnit. This includes failed commands, missing/unknown stages, incomplete logs, missing
coverage or JUnit, unbound attempts, unknown or null fields and empty lists.

## Lane keeper

The private operations doc names the host units and logs. Verify a clean tick, its wake
and every running lane pane. Fix a failed or empty tick before nudging lanes. For a keeper
alert, inspect the pane's process tree and confirm it can restart via the launcher child.
After a keeper config edit, verify one tick before nudging. The keeper publishes the
CTO's context request as ordinary mail to `claude-cto`. Only the user service starts the CTO.
Treat counts as diagnostics and prepare before the native limit. The context guard and
boot relaunch never restart the CTO.

## Queue and ownership

Compare candidate ancestry via
`gh api repos/<owner>/<repo>/compare/<fix-sha>...<candidate-sha>` (`ahead` or `identical`).
Check keeper reasons for approved green PRs outside the queue. Name each hold, its tracker
owner and release condition, and clear it when satisfied.

Run `"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.orchestration.pr_ownership check`.
It prints one JSON row per PR it cannot treat as owned. Exit 1 means at least one is
ownerless, even if other rows are unknown. Exit 2 means all rows are unknown or the
observation failed (`UNKNOWN` on stderr). An unobservable supervisor is unknown. A live
task on the branch or named by the head's `X-Agent`, an accepted handoff or recorded
custody can establish ownership. The keeper checks every five minutes and alerts after
15 minutes ownerless, then hourly. Assign a successor to each ownerless PR or keeper
alert this cycle, using the integration owner for queue work in CTO-only mode.
Begin the brief with `lu_machinery.orchestration.pr_ownership accept --pr <N> --repo <owner/name>`.

Read `pr_ownership status` before using custody. Unknown `custody.evidence` means the
last tick failed to observe or is missing. A delivery failure can leave known evidence
with `last_tick.ok` false. `waiting_for_grace` means no action yet. `recorded_custody`
names an assigned owner (by keeper or coordinator). `unknown_evidence` is unclassified.
`alert_outstanding` means an alert without recorded custody.

- If the prior worker is live and waiting in the merge queue, its successor runs
  `accept --pr <N> --repo <owner/name> --custody --from <predecessor-task>` and owns
  ejection, stale approval, merge confirmation and closeout
  ([queue custody](../../full-send/references/pr-watch.md#queue-custody)).
- For an open ownerless PR or an explicit hold for a decision, the CTO records
  `accept --pr <N> --repo <owner/name> --reason "<why>" --decision-owner "<who>"`.
  The keeper can also record custody after grace when it can verify the head and ownerlessness.
  Acceptance, custody or closure clears the alert. Release via `--release` restarts grace.

The forms are mutually exclusive and leave review, CI, enqueue and merge gates in force.
A successor inherits the review budget and any remaining single infrastructure rerun.

## Retro ledger

You are the sole writer of the infra checkout's `docs/cto/retros/<date>/decisions.yaml`.
Read `/api/cto/retros` (one retro `/api/cto/retros/<YYYY-MM-DD>`, UI `/retros`).
Each Sunday land one infra PR adding the documents and ledger, one cited row per change.
Give every due row a disposition (`status`, `status_reason`, `evidence`, `updated`)
or a supported new `review_by`. CI refuses open rows due by the newest retro folder.
At the first Monday UTC cycle, verify the infra checkout's head against remote main and run
`"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.retro_ledger validate docs/cto/retros --as-of <today>`.
Record the SHA and exit. On `retro_missed`/1 or exit 2, add one CTO blocker naming the
typed reason. Carry it until a clean run with evidence.

## Writes and merging

- Delivery follows the `full-send` and `full-stop` skills; publishing follows
  `workflow.md` § Public GitHub publishing; CI recovery follows `docs/runbooks/ci-gate.md`.
- Report an action's result only after checking its output; never build the report from an unchecked result in the same step.
- The merge-queue keeper usually enqueues on its own; check its log before enqueueing by
  hand.
- When the CTO rules that a PR must not land yet (for example until a review covers every item), it applies a hold the merge-queue keeper reads,
  the `hold` label (`HOLD_LABELS`) or the `[hold]` title marker (`HOLD_TITLE`) in `lu_machinery/orchestration/merge_queue_keeper.py`, in the same action
  as the ruling, and names the condition for removing it. An instruction to a lane alone does not stop the keeper.
- Before closing a PR as superseded, confirm from each PR's own changes against current main
  that the successor carries every change that is not a version pin; a newer release number
  alone does not make a PR a successor.

## Render a CTO draft

Use the bound machinery interpreter to render the template immediately before
an owner message or handoff. Write the free prose in your own words and put
changing facts in slots. Use `--help` for the slot names and selectors. A selector
locates the reading, and the live reader supplies the displayed value. For a
Codex context slot, pass `--codex-rollout` with the exact path from this session's
verified native binding. For a Claude context slot, use this session's verified
SessionStart ID and its fresh status-line measurement.

```bash
/absolute/bound/python -I -m lu_machinery.control_plane.cto_report \
  > '<absolute private scratch path>/cto-render.json' <<'EOF'
I checked at {{utc}}. Please review the closeout receipt when it is available.
EOF
```

Check the renderer's exit status. On exit 3, read the typed reason from
`cto-render.json`, resolve the reading at its source and render again before
calling the sender or writer. After exit 0, extract the plain body in a separate
tool call. Check that this extraction also exits 0.

```bash
jq -ej 'select(.status == "rendered") | .body | strings' \
  '<absolute private scratch path>/cto-render.json' > '<absolute private scratch path>/cto-body.txt'
```

Read back the body before sending. Keep the JSON `evidence` block in private
session scratch. It records the value and exact command for each slot. Give the
existing owner sender only `cto-body.txt` or its exact text. If sending was
delayed, render again before reviewing and sending.

## Publish orders

For an order with live claims, use the [rendered body](#render-a-cto-draft).
Write a prose-only order as literal text in private scratch. Review public text
for private details before publishing. Pass only the body on standard input
for Fleet or with `--body-file` for an authorized issue write. Use the existing
helper directly with the literal bound interpreter path.

```bash
/absolute/bound/python -I -m lu_machinery.fleet_comms channel publish cto - \
  --sender "$LU_INBOX_WORKER" --source cto --recipient '<registered-slot>' \
  --idempotency-key '<unique-order-key>' < '<absolute private scratch path>/cto-body.txt'
```

```bash
/absolute/bound/python -m lu_machinery.publish issue-create --repo '<owner/repo>' \
  --parent '<epic-number>' --milestone '<milestone>' --title '<public title>' \
  --body-file '<absolute private scratch path>/issue.md'
```

`$LU_INBOX_WORKER` is the sender (your consumer identity), never a recipient; the CTO's own
recipient is `claude-cto`.

For each relay, use only `channel publish` above. Verify the destination is a registered
slot or a live worker's bare task ID with a drain. Preserve the full original body,
kind, deadline and message references per `docs/runbooks/driver-seat-cli-move.md` § 5.
Require exit 0 and a JSON receipt with a nonempty `message_id` and `delivery_ids`.
Record the returned message ID alongside the original. A grep match or successful
publish alone cannot prove application by the recipient. If the receipt is lost,
retry the identical publication with the same key and confirm the same message ID
before acknowledging the source delivery.

Clear system temp only through `lu_machinery.hygiene.tmp_sweep` (or a reviewed change to it), never
with an ad-hoc deleter: one removed the tmux socket directory the context guard needs.

## Host changes

- The private infrastructure-as-code roles (for example `loopback_services`) render every host setting from their defaults, templates and inventory. Before explaining or changing host behaviour, read the role's value; ship any live edit with the matching role change, and re-read the live value after each role apply.
- Stop or skip the machinery release-cut timer before applying `loopback_services`, because the role starts the timer and it fires immediately.
- After swapping a venv's Python, restart every running unit that uses that venv and confirm no process still runs the old interpreter.

## Reviews

Seat, run and record every code or infra review with the `review-loop` skill; the reviewer
follows `local-code-review`. A review dispatch alone publishes nothing, and the merge-queue
keeper waits for the published verdict.
Name the commands the review route can run. See the [review brief's route table](../../review-loop/references/brief.md#commands-a-read-only-reviewer-can-run).
Read attestation from the task JSON's top-level `resolved_model_known`, `resolved_model`
and `resolved_model_source`; never grep nested status output for these fields.
Stage each input for a re-check or review from the artifacts the author's current receipt
binds, and compare each file's sha256 with the hash that receipt records before dispatch;
never copy from a previous check's staging directory, which can hold an older version.

The reviewer resolver and the recorder's `budget-check` subcommand take
`--repository <owner>/<name>`. Recording a verdict reads the GitHub name from the
review task (`--task-id`); `--repo` is a fleet repository key (the dispatcher, `closeout_cli
target`), never an argument of the resolver.
Every brief has the review take its `--risk` from `lu_machinery.review.tiers` at the pushed
head, as `review-loop` does before round 1, never from the paths the brief expects to change;
the resolver may still raise it. The review policy requires high or critical risk for a High-tier
change, and no landing check compares the risk a review ran at with the tier.

A CTO approval that widens a review-gate grammar (what a gate parser or matcher accepts) names,
in the same message, the held-out adversarial input set the change must refuse.

When a PR hits the review cap, read its full head SHA, rounds used, and open findings.
If another round can resolve the blockers, run
[`extend-budget`](../../review-loop/references/policy.md#4-convergence) on that PR.
Give the reason for the extra round and send the receipt to the worker. If the PR has
already used its extension or you decline the grant, record what the work is waiting
for or why it ends on the parent issue or ordered brief.

## Path grants

When you approve a worker's plan step that writes a path outside its owned paths, grant that
path in the same action with `lu_machinery.dispatch grant-paths`, before you send the approval
message.

## Disposition of a residual for a worker

Before recording a "not reachable" disposition for a worker, cite evidence of what that worker
can reach: its own worktree, branch and remote, from its task record or a command run as it
would run. An item's absence from a repository's default branch is not that evidence.

## Worktree disposition before re-dispatch

A branch missing on the remote is not unpushed work until
`gh pr list --repo <owner/name> --state all --head <branch>` shows no merged PR for it: a merged
PR's branch is deleted after landing.

A finished task's worktree and branch lease end when the dispatcher settles it and removes the
worktree. Before dispatching the same branch again, read its `worktree_disposition`; if the
worktree was retained, remove it only after confirming its content is published
(`workflow.md` § Post-merge cleanup, `docs/runbooks/worktree-cleanup.md`).
A retained worktree with modified tracked files is left for the dispatcher or reported to the
operator. Never discard its changes (or run any other command under "Dangerous Commands" in
`docs/best-practices/gitflow.md`) without the operator's explicit yes, even to satisfy the
guarded remover.

## Dispatch helpers

The owner's rules for briefs and dispatches are in
[drive-epic](../../drive-epic/references/routing-and-dispatch.md#cto-brief-and-dispatch-rules). Read
them before every brief and dispatch.
