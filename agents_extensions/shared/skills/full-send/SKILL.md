---
name: full-send
description: Deliver one approved change end to end, through PR, review, merge and closeout, with no human stops. Use when a worker has a brief, or a driver, the integration owner or the CTO must land a change or is told "full send". Use full-stop when the brief says so.
argument-hint: "[pr <number> | issue <number> | branch <name>]"
---

# Full send

Own one change from its current state to `MERGED` with a clean closeout receipt. Nobody is watching:
decide reversible in-scope questions yourself and report them. The rules core and `workflow.md` § Merge
policy bind. `"$PY"` is the [bound interpreter](references/delivery.md#interpreter).

## Step 0 — who may run this (fail closed)

- **The worker whose brief names the change**, within its owned paths and follow-up cap. Anything else goes
  to the CTO as a proposal; a worker never opens issues.
- **The accountable driver, for its own stream only.** The PR's linked issue must resolve to exactly
  one stream epic, yours, in `curl -s http://127.0.0.1:8765/api/issues/streams`. No link, several or
  not indexed means stop; a branch prefix proves nothing. A worker's stream is its brief's.
- **The integration owner and the CTO**, for any stream.

## Steps

At every step boundary, and while you wait, drain your inbox for a
[release pause](references/delivery.md#release-pause). Push-back on an open PR means
[hold it](references/delivery.md#hold-a-pr) before anything else.

1. **Take the [hand-off record](references/delivery.md#hand-off-record)**, and verify its ledger if
   it names one. Before you push to another task's PR branch,
   [accept ownership](references/pr-watch.md#owner-changes).
2. **Make the smallest change that achieves the outcome**, in a dispatch worktree on a branch. Fix the
   case that happened, not every case that could. Scratch goes under `$LU_TASK_SCRATCH`, never as `*.json`
   beside the task records; `<task-id>.artifacts/` is kept for good. Beside `X-Agent`, every commit
   carries:

   ```text
   X-Verified: <commands or receipt ids>
   X-Verified: none (<reason>)
   ```
3. **[Prove it](references/delivery.md#proof)** before you push:
   - run every changed command, recipe or lab step on the pinned version, drive each new error branch
     once, and check each changed claim against its source;
   - run Ruff, `lu_machinery/lint/mypy_ratchet.py`, the affected tests and, in machinery,
     `bash .github/workflows/semgrep-check.sh "origin/$BASE"` on the committed candidate;
   - run [verify](../verify/SKILL.md) for each area the diff touches, before the commit and again
     before landing. A non-zero exit blocks both;
   - read the whole diff, and run [blast-radius](../blast-radius/SKILL.md) when consumers are at risk.
4. **Push, then open or update the [PR](references/pr-body.md)**, ready for review, so CI runs on the
   exact head. With a ledger, [capture the worktree](references/delivery.md#capture-the-worktree) now
   and after every later push.
5. **Run [review-loop](../review-loop/SKILL.md) at once** on that head, in parallel with CI. Pending CI
   is not green CI. Put the author task's `owned_path_grants` and `owned_path_grants_used` in the
   brief: the reviewer checks each grant's paths against its reason and approval. A fix that moves the
   head returns to step 4.
6. **[Watch it](references/pr-watch.md)** with one `pr_wait --until ready` command (passing `--review-task`
   and `--review-nonce` when a review is running): sleep silently until CI is green and the verdict is
   recorded, or wake at once on a red check, rejection, or mail. Fix real findings and CI failures, and
   never rerun a failing test.
7. **Check [the gate](references/delivery.md#the-gate) on the live head**:

   ```bash
   gh pr view "$PR" --json state,isDraft,headRefOid,baseRefName,mergeable,mergeStateStatus,autoMergeRequest
   "$PY" -m lu_machinery.publish read queue-status --repo "$REPO" --number "$PR" --branch "$BASE"
   ```

   `headRefOid` must equal the head of the APPROVE and of the green CI. Keep `isMergeQueueEnabled` as
   `$QUEUE`; anything but `true` or `false` means stop.
8. **Drain the inbox, then land** that head. First tick each acceptance criterion, with its evidence, on
   the card the PR closes (`publish issue-edit --body-file`): the merge closes it. Skip `pr-merge` if
   `isInMergeQueue` shows that the keeper already queued the PR.

   ```bash
   "$PY" -m lu_machinery.publish pr-merge --repo "$REPO" --number "$PR" --match-head "$HEAD_SHA" \
     --expect-queue "$QUEUE"
   ```

   Without a merge queue it squash-merges. On `QUEUE_MODE_CHANGED`, return to step 7. Never use `--auto`, `--delete-branch` or `--admin`, and never apply `merge-priority`.
9. **Wait for `MERGED`** with one `pr_wait --until merged` command
   ([pr-watch](references/pr-watch.md#waiting)) and confirm the returned `merge_sha`. Queued is not
   merged: it wakes on `merged`, `ejected` ([queue kick](references/pr-watch.md#merge-queue-kicks)),
   `ci_red`, `closed` or mail; or hand the wait over under
   [custody](references/pr-watch.md#queue-custody).
10. **Close out.**
    - *A dispatched worker* checks that `git status --porcelain` is empty, reports the merge SHA and
      ends. The dispatcher runs `merge_closeout` at settlement; it fails while your worktree exists.
    - *The driver* requires, from `dispatch wait`, the expected `delivery_merge_sha`,
      `worktree_disposition: removed` and every `closeout` receipt residue-free with `returncode: 0`.
      For anything else, read the recorded reason, name an owner and follow `workflow.md` §
      Post-merge cleanup. Never force a removal.
    - *When no dispatcher settles the merge* (custody, a `full-stop` hand-off, a timeout), the driver or
      custodian runs `merge_closeout` as that section says, from outside the PR's worktrees.
    - *Each driver, custodian or steward pass* reads
      `curl -s "http://127.0.0.1:8765/api/git/cleanup?repo=<fleet repository key>"` once. Without HTTP 200,
      `availability: ok` and `public: true` the answer is unknown, not empty. Except as a steward, run
      `merge_closeout` once per `merged` branch row. Report other rows and non-zero counts to
      `claude-cto`; delete nothing by hand.
11. **Dispose of the linked issues.** The worker reports its evidence on the merged SHA. The driver or
    custodian closes an issue as completed only with the step 10 receipt and evidence for every
    criterion; otherwise it records the work left, its owner and dependency. With a ledger, follow
    [verify execution after merge](../../../../docs/runbooks/task-closeout.md#verify-execution-after-merge),
    then run the printed `sync-acs` and, once `closure_ready` is true, `close-issue`, with `CLOSEOUT_ACTOR`
    set to your identity.

## Optional DeepSeek author pre-check (DS-PRECHECK-1101)

The author may run one read-only DeepSeek pass per PR lineage, on the pushed head, before the first review. It is
never a review of record and changes no gate, reviewer choice, risk floor or budget; a failed run blocks nothing and
is not repeated. Only for low- or medium-risk **public** code: never secrets, a private repository, a security path or
Ukrainian content. Skip it when `api_accounts.deepseek.total_balance` in
`http://127.0.0.1:8765/api/state/routing-budget` is missing or below $0.10. Findings and dispositions go in the PR body
and, as author context, in the review brief.

```bash
"$PY" -m lu_machinery.dispatch dispatch \
  --agent opencode --model deepseek-v4.1-flash --mode read-only \
  --hard-timeout 900 --worktree --task-id "$PRECHECK_TASK" \
  --prompt-file "$PRECHECK_PROMPT" --pinned-head "$HEAD_SHA"
```

## Stop and escalate

Report `BLOCKED <reason>` to the CTO when:

- proof cannot be obtained, a breaker trips, or [failing CI](references/pr-watch.md#failing-ci) says stop;
- the [review cap](../review-loop/references/policy.md#4-convergence) is reached and not extended;
- ownership or stream membership is lost, or another PR makes this one obsolete;
- the next step is outside your brief or authority. Decisions under rules core P6 also go to the advisors.

**Push before you end blocked.** Commit and push your branch, a fix without a review included: a push charges no
review round. Work left only in the worktree settles as `work_not_pushed_or_unknown`, and the next task starts
without it. Never move an approved or queued head for this, and never push a fix that grew the change: the
[review policy](../review-loop/references/policy.md#4-convergence) holds that one back until the CTO answers.

Only the operator-only list and a review dispute still open after two replies go to the operator.

## Ask the CTO and wait for the answer

For an edit outside your owned paths, first try
[`dispatch request-paths`](../../rules/dispatch-must-use-worktree.md#paths-you-get-without-the-coordinator).
If it refuses, send the exact paths, task ID, run nonce, reason and approval reference.

```bash
printf '%s\n' "question: <one decision, the options, your recommendation>; reply to: $LEARN_UKRAINIAN_DISPATCH_TASK_ID" |
  "$PY" -I -m lu_machinery.fleet_comms channel publish cto - \
    --sender "$LEARN_UKRAINIAN_DISPATCH_TASK_ID" --source cto --recipient claude-cto --kind question \
    --idempotency-key "ask-$LEARN_UKRAINIAN_DISPATCH_TASK_ID-<n>"
```

`--kind question` puts it before all other mail of the CTO; never set it on a report. Go on with independent
work. When none remains, wait for the answer with one silent command (works on both local Fleet authority
and relayed or brokered routes):

```bash
"$PY" -I -m lu_machinery.orchestration.pr_wait \
  --task-id "$LEARN_UKRAINIAN_DISPATCH_TASK_ID"
```

Never sleep in 60-second loops or poll `deliveries wait` repeatedly. `pr_wait` sleeps up to the active
harness's command limit (900 s on AGY, 540 s on Claude and Codex — never re-arming more often than every
8 minutes), prints nothing in between, and exits with one JSON object:

- Exit `0` with `event: "mail"`: the reply is already claimed in `mail` (`sender`, `kind`, `delivery_id`,
  `fence_token`, `body`). Apply `mail.body`, then acknowledge it with `deliveries ack` below — no second
  `deliveries receive` turn is needed.
- Exit `124` with `event: "still_waiting"`: no reply yet at the harness command limit; start the same
  command again, up to 30 minutes total.
- Exit `3` with `event: "unknown"` (or `mail.kind: "delivery-error"`): mail could not be read or returned a
  delivery error. Keep the whole output and exit code, acknowledge a delivered error if present, report the
  reason, and stop dependent work.

For an explicit step-boundary inbox drain (before commit, push, review or enqueue, and for
[release pauses](references/delivery.md#release-pause)) and for acknowledging any claimed delivery, use
your bare task ID:

```bash
"$PY" -I -m lu_machinery.fleet_comms deliveries receive \
  --recipient "$LEARN_UKRAINIAN_DISPATCH_TASK_ID" --worker-id "$LEARN_UKRAINIAN_DISPATCH_TASK_ID"
"$PY" -I -m lu_machinery.fleet_comms deliveries ack "<delivery.delivery_id>" \
  --worker-id "$LEARN_UKRAINIAN_DISPATCH_TASK_ID" --fence-token "<delivery.fence_token>"
```

- Exit 0 with `"delivery": null` means no reply yet. Exit 3, or `delivery.kind: delivery-error`, is an error:
  report its ID and `reason_code`, acknowledge a delivered one, and stop dependent work. Keep the whole
  output, unfiltered, and the exit code.
- Apply `delivery.body` (or `mail.body` from `pr_wait`), then acknowledge with the ID and fence of that same
  output and confirm `state: acknowledged`. After an expired lease, receive again and acknowledge the new
  fence without applying it twice. `claim` returns no body.
- **A path grant** is a record, not a reply: the coordinator runs `dispatch grant-paths`. Check that the grant ID,
  task ID and nonce are in your task record before you commit the path. If it is refused, ask for a successor;
  never widen the record or bypass a hook.

With no answer, end as `BLOCKED waiting on <the question>` with a hand-off record.

## Report

Outcome first, then PR, merge SHA, proof with run IDs, review rounds with the reviewer's model, family and
harness, your decisions, follow-ups, issues, closeout proof, and the residual's owner or "none".

[Credit](../pstack-provenance.md).
