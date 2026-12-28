---
name: full-stop
description: Do the full-send work but stop with the PR ready to merge, never merging it. Use when told "full stop" (a closing "Full stop." from the person who gave the order counts, even as emphasis), when a brief says to stop at ready, or when the merge belongs to another driver.
argument-hint: "[pr <number> | steward pr <number> | issue <number> | branch <name>]"
---

# Full stop

Run [full-send](../full-send/SKILL.md) steps 1 to 7 (using one `pr_wait --until ready` wait instead of
polling GitHub or mail), then hand the PR over ready to merge. Anyone may
run this, workers included. Record a [release pause](../full-send/references/delivery.md#release-pause)
with `--terminal ready`.

## Never merge

Never merge, enqueue, arm auto-merge, push to `main` or bypass protection, and never ask another agent to. You may
commit, push and rebase this task's own branch. Everything before the landing is yours, review included; the
rest belongs to the receiving driver.

## Protect the PR before any work

- **An existing PR:** [hold it](../full-send/references/delivery.md#hold-a-pr) before your first edit.
- **A new PR:** open it with a `[hold]` title, because `pr-create` takes no labels, then hold it before
  any approval is recorded.

Check the hold again before every push and at hand-off. If you cannot prevent automatic landing, stop
as `BLOCKED` before doing any work.

## Steward mode (read-only)

`full-stop steward pr <number>` reads an open PR in
[triage order](../full-send/references/pr-watch.md#triage-order) and reports its head, owner or "none",
mergeability, open threads, CI per check and the next owner's work. It writes nothing, ownership and
labels included.

## Stop at the gate

Fetch the base and check [the gate](../full-send/references/delivery.md#the-gate) on the live head. End
in exactly one state, naming the receiving driver:

- `READY_TO_MERGE`: the gate passes, and the PR is open, unmerged and held. Report `$QUEUE` from
  `full-send` step 7 for the driver's `--expect-queue`. If it is `true`, say that merge-group CI is
  not yet proven.
- `WAITING_ON <named approval>`: only that approval is missing, and you confirmed it is the blocker.
- `PAUSED_HANDOFF`: a verified release pause was settled.
- `BLOCKED <reason>`: what blocks, what you tried and what is needed.
- `ALREADY_MERGED_EXTERNALLY`: with the merge SHA.

Ready is not delivered: the receiving driver removes the hold and lands it with `full-send`.

## Report

State, PR, final head, protection (label, auto-merge, queue), proof, the verdict with the reviewer's model,
family and harness, the ledger, open risks and the receiving driver.

[Credit](../pstack-provenance.md).
