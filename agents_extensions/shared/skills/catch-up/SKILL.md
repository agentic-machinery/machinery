---
name: catch-up
description: Find out whether old work is still needed, then propose dropping it with proof or say in four lines where it stands. Use for a pull request, branch, issue or task that nobody touched for three days, when you take over a stream, or when told to catch up.
argument-hint: "<pr <number> | branch <name> | issue <number> | task <id> | stream <epic>>"
---

# Catch up

Ask first whether anybody still needs this work, and only then how far it is. For a whole stream, take its open pull requests and tasks one by one, oldest first,
and skip any that a live worker holds.

## 1. Is it still needed?

Check the live state, not what the work says about itself. For a pull request, start with `/api/telemetry/v1/work-item?repo=<key>&pr=<N>`; a 404 means no recorded
events, not that nothing happened.

- **Finished already?** Look for a merged or closed pull request, or a newer one that does the same.
- **What became of its issue?** If it was closed as a duplicate, does this work serve the issue that took over?
- **A newer decision?** Read the latest comments, the reason for any hold and the tracker.
- **Does the problem still exist on today's main?** For a PR or branch, follow [modernize](../modernize/SKILL.md) through the verdict only. Otherwise reproduce the problem.
  Read-only workers skip the fetch and use current base and head SHAs supplied by the dispatcher or read with
  `git ls-remote origin "refs/heads/$BASE" "refs/pull/$PR/head"` (substitute `"refs/heads/$BRANCH"` for the PR ref on a branch).
  In either mode, take `OLD_HEAD` for a never-pushed branch from `git rev-parse --verify "refs/heads/$BRANCH"`.
  If either tip or its history is unavailable, report the gap as **CONTINUE** without rebasing or pushing.
- **Where does it come from?** Find the issue, order or task that started it.

## 2. Propose a drop, or continue?

Propose **DROP** only with proof that others can open: the merged change, the removed code, the closed issue or the newer decision. Age, a hold or a red check proves
nothing. In doubt, say **CONTINUE**.

A proposal says why nobody needs the work, gives the proof, names its origin and lists where you looked. It closes nothing. Send it to the coordinator of the stream, or to
the CTO if there is none. They decide after reading the issue and the orders in the tracker:

- **Agents started it, and no order covers it:** close it with one [comment](../pr-comments/SKILL.md) that gives the reason and the proof, and send the CTO one line for the
  morning report. An issue goes to the CTO to close.
- **The operator ordered it, or its origin is unknown:** nobody drops it. List it as an open question for the operator with your recommendation, and write the four lines
  below.

Whoever closes it cleans up by recorded handle, never by pattern. Use the task ID with its run nonce (`--run-nonce`), or the PID after reading its command line.
A worktree or local branch goes only as `workflow.md` § Post-merge cleanup allows, once its content is on GitHub. The unmerged branch there stays.
Leave shared data and other people's files alone.

## 3. Continue

If the branch is yours to push, finish [modernize](../modernize/SKILL.md). For a first push use `--force-with-lease="refs/heads/$BRANCH:"` so the branch must still be absent.
End with four plain lines, for example:

> **What it is:** Lesson writers are not told how many practice rows a lesson needs, so they guess, and our check rejects a wrong count.
> **Where it stands:** Pull request 13870 adds the number and still fits main. The one review finding is fixed, but nobody has reviewed the fix.
> **What is left:** A second review and the merge. New instructions would spoil two paid trial lessons.
> **Next step:** The lessons coordinator lifts the hold as soon as both trial lessons are saved.

[Credit](../pstack-provenance.md).
