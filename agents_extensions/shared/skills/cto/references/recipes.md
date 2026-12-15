# Recipes and tool quirks

Ways of working earlier CTO sessions settled on. Each procedure lives with its owner; this
file only points there and adds what the CTO seat learned on top.

## Keep tool results small

In Claude and Codex, substitute the launcher-bound executable path from
`LEARN_UKRAINIAN_PYTHON` for `/absolute/bound/python` and your existing private session
scratch directory for each scratch placeholder. Fill in the other arguments with
literal values before submitting the command. Run the direct capture in its own tool
call and check its exit status. Only after exit 0, run the separate `jq` projection.
If the capture fails or the projection rejects non-JSON, missing fields or unusable
data, report unknown with the failed step and exit status. Keep the raw reply private.

### Scoped dispatch status

```bash
/absolute/bound/python -I -m lu_machinery.dispatch status '<task ID>' \
  --run-nonce '<run nonce>' > '<absolute private scratch path>/task-status.json'
```

```bash
jq -ecs 'select(length == 1) | .[0] | select(all(.task_id,.run_nonce,.status; type == "string" and length > 0)) |
  {task_id,run_nonce,status,head_sha,delivery_merge_sha,worktree_disposition}' '<absolute private scratch path>/task-status.json'
```

For a predecessor task without a known nonce, omit `--run-nonce` on discovery and
record the full nonce for later reads. Verify the returned task ID and nonce before
using its state. Select `error`, receipt fields or nested provenance from the saved
JSON on demand.
For long ID lists, count all matching rows and extract the fields for each candidate.
For logs, start with the stage and typed errors (see [Cycle telemetry](#cycle-telemetry)),
then read matching lines with `rg -n` or ranges with `sed -n`. A bounded preview cannot
establish that a record is absent. Use the complete body and fence for authority deliveries.

## Check the native Codex CTO window

The [startup probe](startup.md) checks the selected CLI's effective configuration
before launch. Read the current profile, effective window, automatic compaction
limit and accounting scope from that launch's evidence. Keep native automatic
compaction enabled.

After the next authorized start, verify the live readout independently. Use only
the rollout file bound to this session's verified native thread ID. In its latest
`event_msg` with `payload.type == "token_count"` and non-null `payload.info`,
compare `payload.info.model_context_window` with the effective window for that
launch and use its usage measurement for the configured accounting scope to
estimate the remaining compaction margin. A missing measurement is unknown. On drift
or `cto-codex-config-conflict` / `cto-codex-config-mismatch`, stop and report
the readout, CLI version and probe refusal. Check the installed launcher and the
selected model's maximum and usable percentage. Never compensate with a personal
config edit, a different account or extra launch flags.

### Provider readiness

Use the [startup probe](startup.md) for the provider you intend to start. Substitute
`codex` or `claude` for the provider argument.

```bash
/absolute/bound/python -IB -m lu_machinery.orchestration.cto_start_probe \
  --provider '<codex-or-claude>' > '<absolute private scratch path>/provider-readiness.json'
```

```bash
jq -ecs 'select(length == 1) | .[0] |
  select(.ready == true and (.checks | type == "array" and length > 0)) |
  select(all(.checks[]; (.code | type == "string" and length > 0) and .ok == true)) |
  {ready,checks:[.checks[] | {code,ok}]}' '<absolute private scratch path>/provider-readiness.json'
```

Exit 3 means readiness is unknown. Exit 2 means invalid usage. Keep probe details,
raw rollouts and account data private. If a native hook refuses a command, read the
reason, check the literal paths and report any remaining refusal with the hook enabled.

## Which Monitor read answers which question

Read fleet state from the Monitor; run `gh` by hand only for what no row below covers (one PR's
diff or checks, an issue's comments). Every route is on the loopback Monitor
(`http://127.0.0.1:8765`); an `unknown` or `stale` answer is unknown, never zero.

| Question | Read |
| --- | --- |
| All of it, in one screen | `"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.api.orient_steering --seat cto` (`--seat driver` for a lane) |
| Milestones and their progress | `/api/milestones` |
| What blocks the most work, what is ready now, pool burn against reset | `/api/fleet/model-stats/planning` |
| Open PRs, CI, review and queue state, live workers per project | `/api/git/pull-requests` |
| Owner waits | `/api/state/owner-waits/v1` |
| Firing alerts | `/api/ops/v1/alerts` |
| Failures by stage and code | `/api/telemetry/v1/errors?hours=6` |
| Lane activity | `/api/journal?since=24h&limit=100` |
| A stream's pick list | `/api/work/v1/next?stream=<stream>` |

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
effect by message ID before acting. Apply the authorized instruction and record its
outcome, including any required [relay confirmation](#publish-orders). Acknowledge
only that applied delivery, at least 15 seconds after claim, with the same worker ID
and its current `delivery.fence_token`.

```bash
/absolute/bound/python -I -m lu_machinery.fleet_comms deliveries ack '<delivery-id>' \
  --worker-id "$LU_INBOX_WORKER" --fence-token '<fence-token>'
```

Require exit 0, the matching delivery ID and `state: acknowledged`. Repeat receive
until null. On lost output, receive again and reconcile before repeating an effect.
Leave unread, refused, blocked or uncertain work unacknowledged. Record the ID,
owner and next action and resolve the hold before retrying that inbox. A current
lease can replay the same item. Never acknowledge a batch or reuse a stale fence.

### Inbox ownership

Once per session use `"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.fleet_comms backlog`
to locate and drain legacy `claude-cto-<id>` recipients with your session worker ID. Report
them as producer defects. The durable recipient is `claude-cto`; the authority refuses
publication to per-session names.

Inspect both `claude-epics` and `codex-epics` (see `area_assignments.yaml`,
`epics.slots`) during a provider transfer.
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

Use `"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.telemetry.query --scope all` with
`errors --hours 6`, `capacity --hours 6` and `trace <task-id>` for stage timelines.
`--host-id <opaque-id>` focuses the first two on an emitter and `--host-id unknown`
shows events without server attribution. See `docs/runbooks/agent-telemetry.md`.
When telemetry misses the task, stage, attempt or head, check task records, failed logs or
JUnit. This includes failed commands, missing/unknown stages, incomplete logs, missing
coverage or JUnit, unbound attempts, unknown or null fields and empty lists.

## Lane keeper

The private operations doc names the host units and logs. Verify a clean tick, its wake
and every running lane pane. Fix a failed or empty tick before nudging lanes. For a keeper
alert, inspect the pane's process tree and confirm it can restart via the launcher child.
After a keeper config edit, verify one tick before nudging. The keeper sends
the CTO a tokened handoff request. Read the installed keeper's current policy and
receipt for the exact native session and generation. Treat counts as diagnostics
and prepare before the native limit. The context guard and boot relaunch leave
CTO restarts to the keeper.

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
  --parent '<epic-number>' --title '<public title>' --body-file '<absolute private scratch path>/issue.md'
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
with an ad-hoc deleter: a one-off script that removed `/tmp/tmux-1000` left the context guard
unable to see or restart the seat for 13 hours.

## CI recovery

Before a rerun, identify the first failing step and its terminal error. A failing test node
(a JUnit failure or error) is never infrastructure (rules core P4): fix the test or the code,
or delete the test with the reason in the commit and a note on its issue, and never rerun,
re-enqueue or quarantine it. Only a failure with no failing test node (a lost runner, an empty
job list, a network fetch that failed before the change's code ran) may be recovered. Verify
that passing comparison runs executed that step. Compare failed paths with the full applicable
diff; follow `docs/runbooks/ci-gate.md` for the one evidenced recovery attempt.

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
target`). A brief that said "review-loop with `--repo <key>`" made `resolve-reviewer` fail
closed with `author task provenance conflicts with commit trailer`.
Every brief has the review take its `--risk` from `lu_machinery.review.tiers` at the pushed
head, as `review-loop` does before round 1, never from the paths the brief expects to change;
the resolver may still raise it. Edits to the `cto` skill's reference Markdown rated medium for
#1593; the release cut's follow-up PR (record the release, start the next version) rates high
(machinery #1589, #1546), and the review policy requires high or critical risk for a High-tier
change. No landing check compares the risk a review ran at with the tier, so the review must
use the pushed head's tier.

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

- Before dispatching an issue, read its latest comments for holds and decisions, not only the body.
- For an issue with a lifecycle ledger, put its canonical locator, repository, issue, identity
  and frozen AC hash in the author brief. Dispatch v2 does not forward the ledger. If the
  worker must initialize it with its own fresh thread ID, supply the remaining identity
  fields, AC policy, author family and required checks. Ask for the
  [worktree observation](../../full-send/references/delivery.md#capture-the-worktree)
  receipt ID and head in the hand-off. Check them against the ledger before relying on
  post-settlement reconciliation.
- In each brief for a reviewed change, state the reader-facing outcome. Check the issue's linked
  and referencing PRs. List the open PRs for the same issue, or record that a successful lookup
  found none. Explain how the brief relates to any overlapping work.
- Read the provider's full docs (`llms-full.txt` or equivalent) before the first paid call and put its request and response rules in the brief.
- Binding facts and rulings for a worker go in its brief or in a successor task, unless they answer a question it asked; a message to a live worker is only such an answer, because workers may never read other mid-task messages.
- Use the [read-only PR metadata](#read-only-pr-metadata) before writing a PR brief.
- Before dispatching an author onto an existing branch or PR, work out at the change's risk the full review plan the
  branch will need once the new author's family has committed to it, including both seats of a mixed-family pair, and
  pick an author only when every seat of that plan is eligible. A resolver preview that only adds the new author's
  family can return a different plan, so it does not settle this.

Record each new in-flight task with
`lu-driver-state add --lane cto --kind inflight --task-id <task-id> --statement "<work>" --owner <owner> --done-when "<condition>"`.
Record the full run nonce with `lu-driver-state note <id> "<run-nonce>"` so the tracker
handoff can re-arm its wait. Use `next_action` for work without a dispatch and
`handoff_note` for session handoffs.

Run every dispatch through the scratch table helper. It builds each
`dispatch.py dispatch` argv from a table and logs stdout and stderr per task; grep the log
for `run_nonce=`, `SUBSTITUTE` and `queued behind`. Record the actual substituted identity.
Run Claude-account dispatches from the seat as `env -u CLAUDE_CONFIG_DIR "$LEARN_UKRAINIAN_PYTHON" -I
-m lu_machinery.dispatch dispatch ... --claude-account <label>`: the launcher exports
`CLAUDE_CONFIG_DIR` into the seat's shells, and the dispatcher refuses an explicit account
while that ambient value is set (`claude_account_ambient_conflict`).
CTO dispatches omit `--claude-account` and `--codex-account` unless a current order names an
exception. The dispatcher then runs the dispatch on the eligible account furthest behind pace
(`lu_machinery/dispatcher/pool_pace.py`) and records the inputs as the task's `account_choice`.
When pace is unknown, or the dispatch is a review, it keeps the saved default account. Run unpinned
Claude dispatches with `env -u CLAUDE_CONFIG_DIR` too, or the ambient conflict refuses account b
and only the default stays eligible. An explicit account wins; pass `--account-reason` with it.
Read pace from routing-budget `pools` before choosing a provider. A row's
`pace_deficit_pct_per_hour` above 0 means the pool is behind its target, and `extra_workers` is
how many more workers it can take. `target_source` and `window_start_source` say where its target
and window start come from (reset models in `lu_machinery/config/pool_pace.yaml`). `credit_pools`
lists the prepaid credits; API credits there are reported only, never routed to agent dispatches.
Before any read of `origin/main` below, fetch and pin it: `git fetch origin`, then
`BASE_SHA="$(git rev-parse origin/main)"`. Use `$BASE_SHA` for git log and diffs.
`--base` stays `origin/main`: a commit SHA is refused.
Dispatch a takeover that continues the existing PR with `--branch <the PR's head branch>` together with
`--base origin/main`, never the PR branch as base; the `takeover` skill checks out the PR branch.
A same-PR successor dispatched without `--branch` is refused by `lu_machinery.orchestration.pr_ownership accept`
with `publish_branch_required` and stops.
The same-PR successor's owned paths must cover the original PR's full diff against `$BASE_SHA`,
not only its own fixes, because `delivered_paths` counts the PR's inherited commits as the
successor's changes.
`delivered_paths` in `lu_machinery/dispatcher/ownership.py` excludes commits reachable from the
base and task start, so using the PR branch as base can make the ownership check count newer
main commits as the worker's changes and refuse the push when the worker brings main into its branch.
A brief never tells a worker to bring current main into its branch before review: the merge
queue tests the PR against main at enqueue, so a worker refreshes from main only when GitHub
reports a conflict or a required check fails because of a change on main, since each refresh
restarts exact-head CI.
A dispatch whose task includes review rounds, the merge queue or long authoring
passes sets `--hard-timeout 14400`, because the dispatcher default is 7200 seconds
(`lu_machinery/dispatcher/cli.py`) and a running task's deadline cannot be extended.
`--silence-timeout` (default 3600 seconds) applies separately, so a quiet wait can still end after 3600 seconds of silence.
Use exact owned file paths; never claim a shared subtree for an optional edit.
Before dispatch, check every owned path in the brief and the `--owned-path` flags with `git ls-files --error-unmatch <path>`, or mark it in the brief as a new file the worker creates.
Before dispatching an open issue, run `git log "$BASE_SHA" --oneline --grep='#<N>'` on the SHA pinned above and read the issue's linked PRs; if fixes already landed, verify the acceptance criteria on main and close or narrow the issue instead of dispatching.
A write brief names the open issue card its PR closes unless the change is Trivial tier, or Low tier with a top-level `## Card` section in the PR body whose visible prose states the outcome and acceptance criteria (a heading alone does not count): the publisher refuses any other PR without an open linked issue (`PR_ISSUE_LINK_REQUIRED`).
A brief's MAIN-PROBE line (its evidence for a claimed defect) quotes the output of the authoritative check for that defect, run on current main or the live host, for example `"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.agent_deploy --check --project-root <affected root>` (plus `--workspace` for the CTO workspace) for config drift, the merged-PR search for a stale card, or the live endpoint for a runtime claim.
A symptom message or an issue's line numbers alone are not evidence.
A brief's stop or proof condition names a proof the worker can run: before dispatch, check that a tool or CI path exists that produces that proof for this change, and rewrite any condition that has none (a census nobody measured, a hosted replay of a check that CI loads from the base commit).
Before briefing a fix for a refusal or a fail-closed check, confirm that the state after the fix is allowed by policy (attested model and variant, operator keep-list, honest provenance); a census or residual that names such a blocker stops the dispatch, and the item is recorded as blocked instead.
For a GitHub rate census, read `"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.common.github_usage pools` (sends, cache hits and refusals per pool, so Search and GraphQL volume too) and `limits` (GitHub's limit responses, oldest first, so the first one dates the trouble), both `--hours` up to 6; `top` names the heaviest core callers.
Before choosing owned paths, `git grep` the changed modules' names in `tests/`, including the
root `tests/*.py` files, and make every file that matches an owned path, so the worker can
update the tests that pin the changed behaviour.
A brief whose change adds or renames tracked files under `registry/` or `docs/` also owns
`docs/knowledge/catalogue.yaml` and `docs/README.md`, because the docs catalogue check
requires every tracked file under those roots to be covered by a family glob and, when that
catalogue changes, the generated family table in `docs/README.md` regenerated
(`"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.docs.catalogue readme`).
Retained evidence, evaluation material and anything a later session needs goes under
`<durable-state-root>/<topic>/` (mode 0700 when private), never a session scratchpad, and the
brief names that path.
Before writing a brief from a tracker item, read its full history with `lu-driver-state show <id>`
(all notes): operator amendments are recorded as notes.
Each brief also sets the worker's follow-up cap: how many follow-up tasks it may start and in
which owned paths (rules core P1).
A brief's tool-block or question line says: report to claude-cto and wait for the reply as
`full-send` describes for a coordinator question. It never says only "stop and report": a worker
reads that as the end of its task and exits before the reply arrives.
A brief for a Sonnet 5.5 workspace-write worker, or a Haiku 5.5 one dispatched with `--advisor opus`,
tells it that it has an Opus advisor and may consult it at most twice per task: before committing
to an approach and before declaring done. Claude Code has no call-cap setting, so the brief is the
only limit (`model-assignment.md`, Claude headless advisor).
Briefs state expected eligible PR lines and files; require a one-line size justification
above the `workflow.md` small-batch threshold, including data files.
A brief or acceptance criterion never makes regenerated or deployed gitignored copies
(for example from `npm run agents:deploy`) a deliverable. A worker that edits `agents_extensions`
sources still redeploys in its worktree when the pre-push gate reports deploy drift, because the
gate requires it, and never commits or deletes the deployed copies. Before writing an acceptance criterion
about generated files, check `.gitignore` and whether those files belong in the PR: a worker that
deployed agent copies in its worktree hit the pre-push refusal of untracked inputs, deleted the
copies, broke its own hooks and could not finish.
Limit worker-local checks to Ruff and explicitly named test files for the changed module,
under a 10-minute timeout. Never expand to all importers. PR CI Gate runs admission checks
and the affected tests; the merge-group CI Gate runs the full suite.
