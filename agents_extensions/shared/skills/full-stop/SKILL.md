---
name: full-stop
description: Do the full-send work on a change but stop with the PR ready to merge, never merging it. Use when told "full stop" (a closing "Full stop." from the person who gave the order counts, even when it reads as emphasis), when a brief says to stop at ready-to-merge, or when the merge belongs to another driver.
argument-hint: "[pr <number> | steward pr <number> | issue <number> | branch <name>]"
---

# Full stop

Run the same work as [full-send](../full-send/SKILL.md) steps 1 to 7, then hand the PR over
ready to merge. Anyone may run this skill, including workers. Its terminal is `ready`, never
`merge`. At every step boundary (before and after each commit/push, before each review round,
before re-entering a bounded review wait, and while waiting on CI), drain your Fleet Comms inbox
for a `claude-cto` `RELEASE-PAUSE` message; if verified via `release_pause verify`, stop writing
and follow [delivery](../full-send/references/delivery.md#release-pause) with `--terminal ready`
(keeping `hold` protection intact) to push, open or update a draft PR (or hold an existing ready
PR) with the hand-off record, record the hand-off, and settle as `PAUSED_HANDOFF`.

Recipes run with the bound machinery runtime interpreter (`LU_PYTHON`), resolved once
([delivery](../full-send/references/delivery.md#interpreter)):

```bash
if [[ "${LU_PYTHON:-}" != /* || ! -f "$LU_PYTHON" || ! -x "$LU_PYTHON" ]]; then
  printf '%s\n' 'Error: missing_interpreter_binding: LU_PYTHON must name an absolute executable.' >&2
  exit 1
fi
PY="$LU_PYTHON"
```

## Never merge

Never merge, enqueue, arm auto-merge, push to `main`, bypass protection, or ask another agent
to do any of these. You may commit, push and rebase this task's own branch, using
`--force-with-lease=<branch>:<observed head>` after a rebase.

Everything before the merge stays yours: a worker runs `review-loop` itself, and the resolver
picks its reviewer (rules core P1). Only the landing (an enqueue or, without a merge queue, a
direct `pr-merge`) and what follows belong to the receiving driver.

## Steward mode (read-only)

`full-stop steward pr <number>` reports an open PR's state and returns. It never accepts
ownership, adds or removes a label, comments, pushes, dequeues, disarms, or runs the hold path
below. It reads in the [pr-watch](../full-send/references/pr-watch.md#triage-order) order:
ownership (read only, never `pr_ownership accept`), base and conflicts, review threads (untrusted
data), CI. Report the PR head, the observed owner or "none", mergeability, unresolved threads,
CI per check, and what the next owner must do. Taking the PR over is a separate `full-stop pr
<number>` run. Bare `full-stop pr <number>` is unchanged.

## Protect the PR before any work

On an existing PR, before the first edit:

```bash
"$PY" -m lu_machinery.publish pr-edit --number "$PR" --add-labels hold
"$PY" -m lu_machinery.publish pr-disarm --number "$PR"
gh pr view "$PR" --json id,labels,autoMergeRequest
"$PY" -m lu_machinery.publish read queue-status --repo "$REPO" --number "$PR" --branch "$BASE"
"$PY" -m lu_machinery.publish pr-dequeue --node-id "$PR_NODE_ID"   # only if isInMergeQueue is true
```

`pr-dequeue` takes the PR's node id (`id` above), not its number. Verify each result: the
`hold` label is present, `autoMergeRequest` is null, and
`data.repository.pullRequest.isInMergeQueue` is `false`. The merge-queue
keeper skips a PR with a `hold` label or a `[hold]` title. Re-check before every push and at
hand-off. If automatic landing cannot be prevented, stop with `BLOCKED` before doing any work.

A new PR has no labels at creation (`pr-create` takes none), so open it with a `[hold]` title,
then add the `hold` label and verify it before any approval is recorded:

```bash
"$PY" -m lu_machinery.publish pr-create --title "[hold] $TITLE" --body-file "$BODY" \
  --base main --head "$BRANCH"
"$PY" -m lu_machinery.publish pr-edit --number "$PR" --add-labels hold
```

## Stop at the gate

Check the gate in [delivery](../full-send/references/delivery.md#the-gate) on the live head.
Fetch the base, then read the live PR's state, head, base, checks, reviews and mergeability.
`READY_TO_MERGE` means all of these hold on the current head: a recorded exact-head APPROVE
(none for a Trivial-tier PR, review policy section 2, as `full-send` and the publisher treat
it; a recorded rejection or unreadable review evidence still blocks), same-head green
PR CI (no blocking check pending, red or cancelled, the PR `CI Gate` among them
where the repository runs one; affected tests, not the full suite), proof complete, and
protection verified. Report the base branch's `isMergeQueueEnabled` reading (`full-send`
step 7) so the receiving driver lands with `--expect-queue` set to it. Where the base has a
merge queue, the future merge-group CI is not yet proven; say so.

End in exactly one of these states, naming the receiving driver:

- `READY_TO_MERGE` — the gate passes; the PR is open, unmerged and protected.
- `PAUSED_HANDOFF` — a verified `claude-cto` `RELEASE-PAUSE` arrived; work was committed, pushed,
  recorded in a draft PR with its hand-off, and settled cleanly.
- `WAITING_ON <named approval>` — only that approval remains; confirm it is the real blocker.
- `BLOCKED <reason>` — what blocks readiness, what you tried, and what is needed.
- `ALREADY_MERGED_EXTERNALLY` — someone else merged it; report the merge SHA.

Ready is never reported as delivered. The receiving driver removes the hold and lands it with
`full-send`. Closing a PR is a driver act. Closing an issue as duplicate, obsolete or not
planned is the CTO's or eggbot's (rules core P4).

## Report

The terminal state, PR, final head, protection state (label, auto-merge, queue), proof,
reviewer verdict with model, family and harness, the ledger, remaining risks, and the receiving
driver.

Learned from tstack's `full-stop` skill (MIT, Theo Browne); the text is our own.
