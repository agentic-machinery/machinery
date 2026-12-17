---
name: catch-up
description: Find out whether old work is still needed, then propose dropping it with proof or say in four lines where it stands. Use for a pull request, branch, issue or task that nobody touched for three days, when you take over a stream, or when told to catch up.
argument-hint: "<pr <number> | branch <name> | issue <number> | task <id> | stream <epic>>"
---

# Catch up

Ask first whether anybody still needs this work. Only then ask how far it is. For a whole stream, take its
open pull requests and tasks one by one, oldest first, and skip any that a live worker holds.

## 1. Is it still needed?

Check the live state, not what the work says about itself. Stop when one answer proves it is not needed, but
always answer the last question.

- **Is it finished already?** Look for a merged or closed pull request, or a newer one that does the same.
- **What became of its issue?** If it was closed as a duplicate, open the issue that took over and ask whether
  this work serves that one.
- **Is there a newer decision?** Read the latest comments, the reason for any hold and the tracker.
- **Does the problem still exist on today's main?** For a pull request or branch, follow
  [modernize](../modernize/SKILL.md) up to its verdict, without rebasing yet. Otherwise reproduce the problem.
- **Who ordered it?** Search the orders and goals by subject, because they rarely name a pull request. Open each
  hit and its parent with `lu-driver-state show <id>`. An empty or failed search does not prove that nobody did.

  ```bash
  lu-driver-state list --all --json > '<private scratch path>/tracker.json' &&
    jq -r --arg topic '<subject>' '.[] | select((.kind | test("order|goal")) and (.statement | test($topic; "i")))
      | "\(.id) \(.kind) \(.status) parent=\(.parent_id)"' '<private scratch path>/tracker.json'
  ```

## 2. Drop it, or continue?

Say **DROP** only with proof that others can open: the merged change, the removed code, the closed issue or the
newer decision. Age, a hold or a red check proves nothing. If you doubt, say **CONTINUE**.

- **Agents started it themselves**, and its issue or task shows that: the CTO or the stream's coordinator closes
  it with one [comment](../pr-comments/SKILL.md) that gives the reason and the proof, and sends the CTO one line
  for the morning report. An issue goes to the CTO to close. A worker writes the verdict and closes nothing.
- **The operator ordered it, or you cannot tell:** nobody drops it. List it as an open question for the
  operator, with your recommendation, and write the four lines below.

Whoever closes it also cleans up, one recorded handle at a time and never by pattern: the task ID, the PID after
reading its command line, the worktree, the local branch. An unmerged branch stays on GitHub, and a worktree stays
until `workflow.md` § Post-merge cleanup allows its removal. Leave shared data and other people's files alone.

## 3. Continue

If the branch is yours to push, finish [modernize](../modernize/SKILL.md). Then end with four lines that a
newcomer understands. A real example:

> **What it is:** Lesson writers are not told how many practice rows a lesson needs, so they guess, and our
> check rejects a wrong count. New lessons are still written this way.
> **Where it stands:** Pull request 13870 adds the number to the instructions. It still fits main and its
> checks pass. The one review finding is fixed, but nobody has reviewed the fix.
> **What is left:** A second review and the merge. It is on hold because new instructions would make two paid
> trial lessons out of date.
> **Next step:** The lessons coordinator lifts the hold as soon as both trial lessons are saved.

[Credit](../pstack-provenance.md).
