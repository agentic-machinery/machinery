---
name: full-send
description: Deliver one approved change end to end, through review, PR, merge and closeout, with no human stops. Use when a worker has received a brief, or when the accountable driver of the change's stream, the integration owner or the CTO is told "full send" or must land a change; use full-stop when the brief says so.
argument-hint: "[pr <number> | issue <number> | branch <name>]"
---

# Full send

Own one change from its current state to `MERGED` with a clean closeout receipt. Nobody is
watching: decide reversible in-scope questions yourself and list them in the report. This
skill never overrides repository rules or the operator-only list (rules core P6).

The landing order is `workflow.md` § Merge policy. The hand-off record, proof rules and the
gate are in [delivery](references/delivery.md).

Recipes run with the bound machinery runtime interpreter (`LU_PYTHON`), resolved once
([delivery](references/delivery.md#interpreter)):

```bash
if [[ "${LU_PYTHON:-}" != /* || ! -f "$LU_PYTHON" || ! -x "$LU_PYTHON" ]]; then
  printf '%s\n' 'Error: missing_interpreter_binding: LU_PYTHON must name an absolute executable.' >&2
  exit 1
fi
PY="$LU_PYTHON"
```

A dispatched worker runs under `--permission-mode dontAsk`, which denies any command its allowlist
cannot match (https://code.claude.com/docs/en/permissions, "Compound commands"). Write the command
word literally: the absolute interpreter path, no `PY=...; $PY` prefix and no `eval`. Use the
`lu_machinery.publish` verbs for GitHub writes. Substitute the resolved path for `"$PY"` when you
dispatch. After one denial, retry once in a literal form before you stop; a second denial is
`BLOCKED`.

## Step 0 — who may run this (fail closed)

- **The worker that receives a brief runs its chain to the end** (rules core P1): this skill;
  or `takeover` or `modernize`, then this skill; or `full-stop` when the brief says so. It lands
  only the change its brief names, within the brief's owned paths. The CTO sets the issue,
  limits and routing and handles exceptions; the worker does the rest, from review to closeout.
   An approved extra path uses the request-and-grant exchange below, in the same task and worktree.
- **Follow-up tasks stay inside the brief's cap.** A worker may dispatch follow-up tasks only up
  to the count and within the owned paths its brief sets. Anything outside the brief goes to the
  CTO as an issue proposal through Fleet Comms; the worker never opens issues (rules core P4).
- The accountable driver of the change's stream, the integration owner and the CTO may also run
  this skill.
- **A stream driver lands only its own stream** (`workflow.md` § Merge policy, stream-scoped
  sweeps). The PR's linked issue must resolve to exactly one stream epic, and it must be yours:
  `curl -s http://127.0.0.1:8765/api/issues/streams` (built by
  `lu_machinery.orchestration.issue_stream_audit`). No link, several links, or not yet indexed means
  out of stream: stop. Branch prefixes are author lanes, never streams. A worker's stream is
  its brief's stream; its brief may name an ordered brief id instead of an issue.
- **The integration owner and the CTO are not limited to one stream.** The integration owner
  holds cross-stream merge judgment (rules core P1; `workflow.md` § Merge policy, the
  integration-owner role), and the CTO is the cross-epic lead who lands what no brief owns (`cto` skill).
- If the next step is on the operator-only list (production or public cutover, host access,
  credentials, paid plans), stop and escalate.

## Steps

Check your Fleet Comms inbox for a `claude-cto` message starting `RELEASE-PAUSE` at every step
boundary — before and after each commit or push (steps 2 and 4), before each review round
(step 5), and while waiting on CI (step 6). Always authenticate it with `release_pause verify`
before acting; if verified, stop new edits/reviews immediately and follow the hand-off and draft-PR
procedure in [delivery](references/delivery.md#release-pause) to settle within 15 minutes as
`PAUSED_HANDOFF`.

1. **Take the hand-off record** from the entry skill or brief
   ([delivery](references/delivery.md#hand-off-record)). Fill a missing field from the task
   record, issue or PR, or send the work back to the entry stage. Never guess. A successor to
   an existing PR that will push to the same branch first accepts it with `pr_ownership accept`.
   A refusal means another task may still own it, so stop ([pr-watch](references/pr-watch.md#owner-changes)).
   For an authorized successor PR, reconcile inherited findings before opening the PR.
   Include their dispositions and evidence in round 1.
   For issue work, verify the [lifecycle hand-off](references/delivery.md#hand-off-record)
   before implementation. Dispatch v2 does not supply a lifecycle file.
2. **Make the smallest change that achieves the outcome**, in a dispatch worktree on a branch,
   never on `main`. Implementation and fixes go to the authoring lane: a worker makes them
   itself, a driver dispatches them (rules core P1). Fix the case that happened, not every case
   that could. Save command output (for example `dispatch.py wait` or `status`) only under
   `$LU_TASK_SCRATCH` when your task sets it (the dispatcher's per-task scratch; a seat outside a
   dispatched task uses its session scratch), never as `*.json` beside the task records, which every
   ledger scan reads as records. Disposable output (scratch, logs, saved command output) goes
   there; put a file in `batch_state/tasks/<task-id>.artifacts/` only when someone must read it
   after the task settles (settlement keeps that directory for good).

   **X-Verified commit line.** Every commit adds one declaration line in the same
   paragraph as `X-Agent`. It is not a Git trailer: `git log --format=%(trailers)`
   does not show it.

   ```text
   X-Verified: <commands or receipt ids>
   X-Verified: none (<reason>)
   ```

   Write the commands or receipt ids of the checks this commit ran. When there is
   no runtime to exercise, write `none` and the reason in parentheses, for example
   `X-Verified: none (docs only)`. Observe mode logs a missing line and does not
   fail the run. Enforce mode blocks it.
3. **Prove it** ([delivery](references/delivery.md#proof)): reproduce, fix, the same check
   passes; behaviour proof for a user-visible surface. Each new test names the defect class it can
   fail for, in its name or docstring. Before requesting review, execute every changed command, recipe or lab
   step on the pinned version, check each changed factual claim against its cited source, drive
   each new error branch once, run `lu_machinery/lint/mypy_ratchet.py` with Ruff,
   and record that evidence in the PR body. In the machinery worktree, commit the
   candidate and run `bash .github/workflows/semgrep-check.sh origin/main` before pushing.
   Use the intended comparison base if it differs from `origin/main`.
   Before pushing, the author may run the deterministic pre-PR checks that already exist: read
   the scoped diff (`git diff origin/main...HEAD`), run the affected tests, and run `blast-radius`
   for consumers. They are not a review of record and never satisfy or waive step 5.
4. **Open or update the PR after pushing the head** ([pr-body](references/pr-body.md)).
   Push the branch and open a non-draft PR so CI runs on the exact head. PR CI runs
   Frontend and the affected tests (changed tests, tests that import or read changed files,
   the guards and the repository invariants); the full pytest suite runs only in merge-group,
   nightly and manual runs, so in a merge-queue repository a failure in the merge group can still eject the PR. An open PR is not approval.

   ```bash
   "$PY" -m lu_machinery.publish pr-create --title "$TITLE" --body-file "$BODY" \
     --base main --head "$BRANCH"
   ```

   For a lifecycle ledger, [capture the worktree](references/delivery.md#capture-the-worktree)
   on this pushed head now, while the PR is open and before review, enqueue or hand-off.
   Repeat on every new head. The dispatcher removes the clean worktree at settlement.

   Do not wait for the `CI Gate`: start step 5 right away on that immutable head, and let CI
   run in parallel (`gh pr checks "$PR"`; see [pr-watch](references/pr-watch.md)). Pending CI is
   not successful CI. Fix a red gate through the authoring lane; every fix is a new head, and
   both the review and the CI start over on it.
   Before step 5, the author may optionally run the DeepSeek author pre-check
   ([below](#optional-deepseek-author-pre-check-ds-precheck-1101)) on the pinned pushed head.
5. **Review with `review-loop`**, which you run yourself, at that pushed head, in parallel with
   its PR CI; a Trivial-tier change has no review (review policy section 2), so go to step 6. It resolves the reviewer live (never from a family that authored the branch,
   except any qualified non-author reviewer at the review policy's Low tier), dispatches it at
   the exact pushed head, keeps the budget and the ledger, and records the verdict. A fix that
   moves the head returns to step 4: push, then run the next round on the new head while its
   CI runs. The reviewer withholds APPROVE when evidence it needs to resolve a material
   finding, such as CI results still pending, is not yet available; `review-loop` step 7 then
   leaves that reply unrecorded and reruns once the evidence exists.
   Include the author task's `owned_path_grants` and `owned_path_grants_used` entries in the
   review-of-record brief, reading the current task record even when the author is still
   running. The reviewer checks each grant's paths against its reason and approval reference;
   a running author has no settlement usage list yet, so include all grants.
6. **Watch it** ([pr-watch](references/pr-watch.md)): fix real findings and CI failures
   through the authoring lane, prove each fix, and run a `review-loop` delta for every new
   head. A failing test node is never rerun: fix it, or delete the test with the reason in the
   commit and a note on its issue. One evidenced rerun for an infrastructure failure (no test
   node failed), never more.
   When CI or a stage fails, ask telemetry before reading raw logs
   (`docs/runbooks/agent-telemetry.md`): `"$PY" -m lu_machinery.telemetry.query trace <task-id>`
   for the failed stage, `"$PY" -m lu_machinery.telemetry.query --scope all tests --repo <fleet key> --run-id <id>`
   for the exact failing tests, and
   `"$PY" -m lu_machinery.telemetry.query triggers --repo <fleet key> --pr "$PR"` to locate CI runs for the reviewed head (a claim that CI exercised a reviewer trigger needs that run's test evidence or logs).
   Telemetry comes first, never alone: when a
   query does not answer for the task, stage, head or attempt in question (a non-zero exit, a stage missing from the timeline
   or in `unknown_stages`, `log_complete: false`, `missing_coverage`, `missing_junit`,
   `unbound_attempt`, a `null` or `unknown` value, or an empty list), read the task record,
   failed-job logs or JUnit. An empty or unknown telemetry answer never shows that nothing failed.
   A `tests` answer with `test_counts.failed` or `test_counts.error` above zero is a failing test
   node even when `failing_tests` is empty.
7. **Check the gate on the live head** ([delivery](references/delivery.md#the-gate)). First
   read the base branch's landing kind (`data.repository.pullRequest.isMergeQueueEnabled`),
   queue membership (`isInMergeQueue` and `mergeQueueEntry`), and `headRefOid` from one
   `read queue-status` call (`$BASE` is the PR's `baseRefName`):

   ```bash
   gh pr view "$PR" --json state,isDraft,headRefOid,baseRefName,mergeable,mergeStateStatus,autoMergeRequest
   "$PY" -m lu_machinery.publish read queue-status --repo "$REPO" --number "$PR" --branch "$BASE"
   ```

   `true` for `isMergeQueueEnabled` means a merge queue and `false` none; keep it as `$QUEUE`
   for step 8. Any other reading (a failed read, a missing or non-boolean field) means stop;
   never guess. `headRefOid`
   must equal the head of the recorded APPROVE and of green PR CI, which is the same in both
   kinds (a Trivial-tier change has no recorded APPROVE to match: `headRefOid` must equal the
   green PR CI head, and a recorded rejection or unreadable review evidence still blocks): no blocking check on that head pending, red or cancelled, the `CI Gate` among them
   where the repository runs one. `pr-merge`'s merge guard refuses otherwise before it enqueues
   or merges. If CI evidence that arrived
   after the verdict materially undermines it (for example a failure in code the review relied
   on), get the reviewer's disposition before landing (step 8), through a round `budget-check`
   admits; a fix that moves the head returns to step 4.
   Send follow-ups to the CTO through Fleet Comms
   (`"$PY" -I -m lu_machinery.fleet_comms channel publish … --recipient claude-cto`; the CTO's one durable recipient, never a `claude-cto-<id>` name).
8. **Drain the inbox, then land** at the approved head (a Trivial-tier change: the green-CI head), once step 7 holds for the kind you read.
   Before you land, tick each acceptance-criterion box on the card your PR body closes, with
   its evidence, because the merge closes the card (`publish issue-edit --body-file`).

   - Merge queue: the merge-queue keeper may already have queued the PR, so check
     `data.repository.pullRequest.isInMergeQueue` (and `mergeQueueEntry`) from step 7's
     `read queue-status` output first (re-run
     `"$PY" -m lu_machinery.publish read queue-status --repo "$REPO" --number "$PR" --branch "$BASE"`
     if the reading may be stale). `pr-merge` enqueues, and landing also needs a green
     merge-group CI Gate on the real candidate. Queued is not merged. A PR the CTO labelled
     `merge-priority` after its exact-head approval enqueues at the front of the queue on its
     own (`workflow.md` § Merge policy, priority line); never apply that label yourself.
   - No merge queue: `pr-merge` squash-merges the PR directly, pinned to the approved head (Trivial tier: the green-CI head).
     Step 7 is the whole landing gate; no merge-group run exists to wait for, so its absence is
     no reason to stop.

   ```bash
   "$PY" -m lu_machinery.publish pr-merge --repo "$REPO" --number "$PR" --match-head "$HEAD_SHA" \
     --expect-queue "$QUEUE"
   ```

   `--expect-queue` is required here. `pr-merge` re-reads the flag before any write and refuses
   with `QUEUE_MODE_CHANGED` when it differs from `$QUEUE`, the way `--match-head` pins the head;
   then return to step 7 and check the gate for the kind it now reports. Never `--auto`,
   `--delete-branch` or `--admin`.
9. **Confirm `MERGED`** and the merge SHA: `gh pr view "$PR" --json state,mergeCommit`. If the
   queue ejects the PR, follow the kick recipe in [pr-watch](references/pr-watch.md). If
   waiting in the queue is the only step left and the integration owner has accepted queue
   custody, `pr_ownership queue-exit` may release you. Then report `QUEUED_UNDER_CUSTODY`, and
   the custodian does steps 9 to 11 ([pr-watch](references/pr-watch.md#queue-custody)).
10. **Close out.** A dispatched worker that confirms `MERGED` checks that
    `git status --porcelain` is empty, reports the verified merge SHA, and ends its run.
    Do not run `merge_closeout` from a dispatched worker: its own dispatch worktree stays
    registered until exit, so `merge_closeout` fails closed (`worktree still registered`),
    and the supervisor removes the worktree and runs `merge_closeout` at settlement. That
    settlement `closeout` receipt is the closeout proof. The driver reads the terminal result
    from `dispatch wait <task-id> --run-nonce <nonce>` and requires the expected
    `delivery_merge_sha`, `worktree_disposition: removed`, and a residue-free `closeout`
    receipt with `returncode: 0`. If the result lists multiple `closeouts`, check them all.
    That receipt completes cleanup.

    For a missing receipt, read `closeout_missing_reason`, `worktree_disposition_reason`
    or `merged_delivery_lookup`. For a failed receipt, read its `reason`, `stdout`
    and `stderr`. Record the evidence and owner and resolve the failure safely. Recover
    retained or errored worktrees through `workflow.md` § Post-merge cleanup, after
    confirming publication and process exit. Never force removal.

    **Manual driver/custodian closeout** — only when no dispatcher will settle the merged PR
    (for example a PR that merges after its delivering task settled, after a queue custody
    handoff, a full-stop handoff, or a timeout without a successor settling the merge). If a
    delivering task was involved, confirm it settled before the merge and has no closeout
    receipt for it. Wait for all worker and reviewer processes on the PR's worktrees to exit,
    then run from outside those worktrees:

    ```bash
    "$PY" -m lu_machinery.orchestration.merge_closeout "$PR" --repo <owner/name> --repo-root <checkout> --apply
    ```

    Require exit 0 and a residue-free receipt. `merge_closeout` checks worktree and branch
    residue and removes no worktree.

    **Leftovers read** — each pass of a driver, custodian or steward (never a dispatched worker),
    read the repository's leftovers report once:
    `curl -s "http://127.0.0.1:8765/api/git/cleanup?repo=<fleet repository key>"`. Act only on
    HTTP 200 with `availability: ok` and `public: true`. Anything else (a 504 on a cold first
    read, `partial`, `unavailable`, `public: false`) is unknown, never "nothing left over":
    report it to `claude-cto`. For each distinct PR number that is `merged` on a branch row, a
    driver or custodian runs `merge_closeout` (above) once. It removes only that PR's own head
    branch, so a review or rescue branch at the same tip stays; a read-only steward reports the
    PR numbers instead. Report every row that remains, every worktree row (`merge_closeout`
    removes none; see `workflow.md` § Post-merge cleanup), and every `closed`, `no-PR` or
    `unknown` row to `claude-cto`, with the `counts` above zero. Delete nothing by hand; the
    cleanup timer deletes.
11. **Dispose of the linked issues.** The worker reports the evidence it has on the merged
    SHA before it exits. The driver or custodian closes each named issue as completed once
    it has the step-10 receipt and the remaining acceptance evidence. For a bound ledger,
    reconcile again with `task_closeout reconcile` and check the step 4 receipt against the
    merged PR head. A clean settlement cannot supply a missing implementation observation.
    Test and CI evidence for merged closeout
    uses the exact merge-group job URL, the PR head, and successful criterion step names in
    `add-evidence --details '{"step_names":["<step name>"]}'`. Read `merge_closeout --json`
    for the criterion receipt and its next command. Use `task_closeout mutate sync-acs` for
    evidenced unchecked criteria, then `task_closeout mutate close-issue` once `closure_ready`
    is true. Set `CLOSEOUT_ACTOR` to your identity when running the printed command. If evidence
    is missing, record the remaining work, owner and dependency (rules core P4).

## Optional DeepSeek author pre-check (DS-PRECHECK-1101)

An optional, explicitly chosen, read-only DeepSeek pre-check may be run by the author before the
first review of record, at most **one per PR lineage**.

- **Scope:** only for low or medium risk **public** code. Never on private repositories, high or
  critical risk, security-class paths, or Ukrainian content. Everything sent to it must be public
  and free of secrets.
- **Trigger:** nothing invokes it automatically, it has no retries, and it does not repeat after
  the head changes. It runs on a pinned pushed head before the first review of record.
- **Credit check:** execution is skipped when remaining DeepSeek credit is unknown or exhausted.
  Query the Monitor routing-budget endpoint (`http://127.0.0.1:8765/api/state/routing-budget`,
  field `api_accounts.deepseek.total_balance`); skip when the field is missing or below the
  credit floor of $0.10.
- **Execution:** run with a hard timeout of 900 seconds:

  ```bash
  "$PY" -m lu_machinery.dispatch dispatch \
    --agent opencode --model deepseek-v4.1-flash --mode read-only \
    --hard-timeout 900 --worktree --task-id "$PRECHECK_TASK" \
    --prompt-file "$PRECHECK_PROMPT" --pinned-head "$HEAD_SHA"
  ```

- **Findings and status:** findings go only to the author. A failed run never blocks review. Any
  usable findings it returned need a disposition in the PR body (fixed, or rejected with a reason),
  and confirmed defects follow the existing review-loop severity policy.
- **Non-record status:** it is never a review of record and never satisfies or waives the
  cross-family gate. No change to reviewer choice, risk floors, or round budgets.

## Run the change

Before the commit, and again before landing (step 8), run `verify_run` for every area the diff touches. The map from area to command is `agents_extensions/shared/skills/verify/SKILL.md`. A non-zero exit blocks that commit or that landing. The JSON on stdout is the receipt; do not commit it. Skip the command only when the diff touches none of those areas.

## Stop and escalate

When `budget-check` refuses the next required round at the cap, send the refusal, PR, full
head SHA, rounds used, and each unresolved blocker and owner to the CTO. Use the exchange below.
The CTO may [record one additional round](../review-loop/references/policy.md#4-convergence)
on that PR. After the grant, rerun `budget-check` and continue on the current PR if admitted.
If the CTO declines or the PR has spent its extension, hand off as `BLOCKED review cap`.

Stop, and report `BLOCKED <reason>`, when: the proof cannot be obtained; the recorder's
`budget-check` still refuses the next review round after any CTO extension, or a dispute is
unresolved after two replies
(`review-loop`; a base merge, a CI fix or a conflict resolution after approval is not a stop
while `budget-check` admits it); a breaker trips; ownership
or stream membership is lost; the change's own checks fail a second time, or CI fails for an
unclear reason (a failing test node is fixed, never rerun; an evidenced infrastructure failure
with no failing test node uses the head's one rerun and then escalates,
[pr-watch](references/pr-watch.md#failing-ci)); another PR makes
this one obsolete; or the next step is outside your authority or your brief. Escalate to the
CTO and, for decisions in rules core P6, to the advisors. Reach the operator only for the
operator-only list and for a review dispute unresolved after two replies.

## Ask the CTO and wait for the answer

For an approved edit outside the original owned paths, send the exact repository-relative
paths, task id, run nonce, reason and approval reference to `claude-cto` through this exchange.
The coordinator records the grant, then replies to the task-ID recipient with the JSON receipt:

```bash
/abs/path/.venv/bin/python -m lu_machinery.dispatch grant-paths TASK --run-nonce NONCE \
  --owned-path tests/fixture.py --reason 'Approved fixture change' --approval-ref message-id
```

After claiming, reading and acknowledging the reply, confirm that its grant id, task id and
nonce match the durable task record, then retry the commit or push in the same session.
A Fleet reply alone grants no scope. Identical requests return the same grant id. Grants
are refused for self/descendant callers, sealed envelopes, read-only, terminal or settling
tasks, invalid paths and sparse-excluded trees. Request a successor from the coordinator
when a grant is refused; never widen the record yourself or bypass a hook.

A dispatched worker's Fleet recipient is its task id, `$LEARN_UKRAINIAN_DISPATCH_TASK_ID`; the
coordinator publishes the reply there, and claiming needs no registered seat. Use it as the
`--worker-id` too. Put the question and that recipient name in the message to `claude-cto`
(literal interpreter path, as above):

```bash
printf '%s\n' "question: <one decision, the options, your recommendation>; reply to: $LEARN_UKRAINIAN_DISPATCH_TASK_ID" |
  /abs/path/.venv/bin/python -I -m lu_machinery.fleet_comms channel publish cto - \
    --sender "$LEARN_UKRAINIAN_DISPATCH_TASK_ID" --source cto --recipient claude-cto \
    --idempotency-key "ask-$LEARN_UKRAINIAN_DISPATCH_TASK_ID-<n>"
```

Then wait for at most 30 minutes, one Bash call per minute (`sleep 60`, then receive).
Use `receive` for worker replies: it claims and reads the body in one call and recovers
your existing lease if an earlier call's output was lost. Keep the entire output and exit
code. Never pipe it through `tail`, `head`, `grep`, or a parser that drops fields; never
hide errors with `|| true`. Exit 0 with `"delivery": null` means no reply yet. Exit 3 is a typed error,
not an empty inbox: report it to `claude-cto` and stop dependent work. Exit 3 with
`recipient_not_registered` usually means a prefixed name such as `claude/<task-id>` was used
where the bare task id belongs.

```bash
/abs/path/.venv/bin/python -I -m lu_machinery.fleet_comms deliveries receive \
  --recipient "$LEARN_UKRAINIAN_DISPATCH_TASK_ID" --worker-id "$LEARN_UKRAINIAN_DISPATCH_TASK_ID"
```

A reply exits 0 and returns the delivery: `{"delivery": {"delivery_id": "...", "fence_token": 1,
"sender": "claude-cto", "body": "the reply", ...}, "content_included": true}`.
Read and apply `delivery.body`, then acknowledge
with **`delivery.delivery_id` and `delivery.fence_token` from that same output**:

```bash
/abs/path/.venv/bin/python -I -m lu_machinery.fleet_comms deliveries ack "<delivery.delivery_id>" \
  --worker-id "$LEARN_UKRAINIAN_DISPATCH_TASK_ID" --fence-token "<delivery.fence_token>"
```

Confirm the ack exits 0 and returns `state: acknowledged`. A received reply is not
acknowledged until this succeeds. If the lease expires before completion, receive again,
reconcile what you already applied, and ack the current fence without repeating side effects.
For a reply with `delivery.kind: delivery-error`, report the original delivery id and `reason_code` to `claude-cto`,
acknowledge the error notification, and stop dependent work. Unreadable and dead-lettered
coordinator replies produce these durable errors for both parties, without copying the reply.

The lower-level `claim` command returns **flat metadata** on success, and
`{"delivery": null, "content_included": false}` when empty. It does not read the body.
Testing `claim` success with `get("delivery")` loses a valid lease. Use `receive` above;
reclaiming repeatedly is not a read or an acknowledgment.

If nothing arrives in time, end with `BLOCKED waiting on <the open question>` and a hand-off
record ([delivery](references/delivery.md#hand-off-record)) that states the question, branch,
head and completed work so a successor can resume.

## Report

Lead with the outcome. Then: PR, merge SHA, the proof (commands and run ids), review rounds
used of the budget with reviewer model, family and harness, the decisions you made, follow-ups
with owners, how each linked issue was disposed of, the closeout proof (for a dispatched worker:
empty `git status --porcelain` and verified merge SHA, with supervisor settlement recording the
`closeout` receipt; for a driver or custodian: the `closeout` receipt), and the residual owner
or "none".

Learned from tstack's `full-send`, `babysit-pr` and `file-pr` skills (MIT, Theo Browne); the
text is our own.
