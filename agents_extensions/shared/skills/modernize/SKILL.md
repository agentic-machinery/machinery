---
name: modernize
description: Decide whether an old PR or branch still belongs on today's base and bring it up to date, or scope one bounded modernization. Use when asked to modernize, refresh or rebase old work, before full-send or full-stop.
argument-hint: "<pr <number> | branch <name> | area <paths> <outcome>> [then full-send|full-stop]"
---

# Modernize

Modernize the idea, not only the branch. A clean rebase does not prove that the change still belongs.

For a driver, or a worker whose brief names the target. It authorizes rebasing and updating this task's
branch, not closing a PR, changing its base or widening scope. `modernize <target> then full-send` (or
`full-stop`) continues into delivery; without a chain, stop after the hand-off record. Work in a dispatch
worktree, and leave another worktree's changes to their owner.

## An old PR or branch

1. **Record the starting point.** Use these SHAs from here on, not `origin/$BASE`, which can move:

   ```bash
   git fetch origin
   BASE_SHA="$(git rev-parse "origin/$BASE")"
   OLD_HEAD="$(git rev-parse "origin/$BRANCH")"
   MERGE_BASE="$(git merge-base "$BASE_SHA" "$OLD_HEAD")"
   ```
2. **State the original goal in one sentence**, from the PR, issue, reviews and full diff.
3. **Read what the base did since**, beyond overlapping lines:

   ```bash
   git log --oneline "$MERGE_BASE..$BASE_SHA" -- $(git diff --name-only "$MERGE_BASE" "$OLD_HEAD")
   gh pr list --state all --search "<symptom or path>"
   ```

   Was it solved elsewhere? Did APIs, schemas or ownership move? Was the code deleted or simplified on
   purpose? Would landing this restore old behaviour or add a second way to do one thing?
4. **Choose one verdict before you push:**
   - **MODERNIZE**: goal and shape still fit. Rebase onto `$BASE_SHA`, keeping the intent and the base's newer
     invariants. If a conflict exposes a design disagreement, reconsider.
   - **REWORK**: the goal holds, the shape does not. Write the smallest credible plan. A new design or
     contract needs designated approval first (rules core P6).
   - **SUPERSEDED**: solved, obsolete or not worth its cost. Cite the evidence and recommend closing; the
     driver or CTO decides. Do not rebase it.
5. **For MODERNIZE, show that no intent was lost**, run the focused checks, separate new failures from old
   ones, then push against the recorded head:

   ```bash
   git range-diff "$MERGE_BASE..$OLD_HEAD" "$BASE_SHA..HEAD"
   git push --force-with-lease="refs/heads/$BRANCH:$OLD_HEAD" origin "HEAD:refs/heads/$BRANCH"
   ```

   If the lease fails, someone pushed: fetch and reassess, never overwrite.

## A bounded area

Owned paths and one outcome, never an open-ended cleanup. Check the paths' callers and rules on the fetched
base, name the non-goals and write the hand-off record.

## Hand-off and report

On MODERNIZE or REWORK, write the [hand-off record](../full-send/references/delivery.md#hand-off-record).
Report the verdict and reason first, then base changes that matter, conceptual conflicts or "none found", checks
and the open decision.

[Credit](../pstack-provenance.md).
