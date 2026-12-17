---
name: catch-up
description: Find out whether old work is still needed, then propose dropping it with proof or say in four lines where it stands. Use for a pull request, branch, issue or task that nobody touched for three days, when you take over a stream, or when told to catch up.
argument-hint: "<pr <number> | branch <name> | issue <number> | task <id> | stream <epic>>"
---

# Catch up

Ask first whether anybody still needs this work. Only then ask how far it is. For a whole stream, take its
open pull requests and tasks one by one, oldest first, and skip any that a live worker holds.

## 1. Is it still needed?

Check the live state, not what the work says about itself.

- **Is it finished already?** Look for a merged or closed pull request, or a newer one that does the same.
- **What became of its issue?** If it was closed as a duplicate, does this work serve the issue that took over?
- **Is there a newer decision?** Read the latest comments, the reason for any hold and the tracker.
- **Does the problem still exist on today's main?** For a pull request or branch, follow
  [modernize](../modernize/SKILL.md) up to its verdict, without rebasing yet. Otherwise reproduce the problem.

## 2. Drop it, or continue?

Say **DROP** only with proof that others can open: the merged change, the removed code, the closed issue or the
newer decision. Age, a hold or a red check proves nothing. If you doubt, say **CONTINUE**.

Before a DROP, find out whether an order covers the work. An order can adopt work that agents started, and only a
link may show it. So search the whole tracker except dropped and finished loose items, in a new private folder:

```bash
lu-driver-state list --all --json > '<folder>/all.json' && jq -r '.[] | select(.status != "dropped" and
  (.status != "done" or .parent_id or (.kind | test("order|goal")))) | .id' '<folder>/all.json' |
  xargs -P 4 -I{} sh -c "lu-driver-state show {} > '<folder>/{}.json' && jq -r '.. | strings' '<folder>/{}.json' > '<folder>/{}.item'" &&
  grep -liF -e '<pr>' -e '<issue>' -e '<branch>' -e '<task>' -e '<subject>' '<folder>'/*.item
```

Open each hit and follow `parent_id` up to the order. Exit 1 means no hit. Any other failure proves nothing.

- **Agents started it and no order covers it:** the CTO or the stream's coordinator closes it with one
  [comment](../pr-comments/SKILL.md) that gives the reason and the proof, and sends the CTO one line for the
  morning report. An issue goes to the CTO to close. A worker writes the verdict and closes nothing.
- **An order covers it, or you cannot tell** because the search failed or a search word is unknown: nobody drops
  it. List it as an open question for the operator, with your recommendation, and write the four lines below.

Whoever closes it also cleans up by recorded handle, never by pattern: the task ID, or the PID after reading its
command line. A worktree or local branch goes only as `workflow.md` § Post-merge cleanup allows, once its content
is on GitHub; the unmerged branch there stays. Leave shared data and other people's files alone.

## 3. Continue

If the branch is yours to push, finish [modernize](../modernize/SKILL.md). End with four plain lines. A real case:

> **What it is:** Lesson writers are not told how many practice rows a lesson needs, so they guess, and our
> check rejects a wrong count. New lessons are still written this way.
> **Where it stands:** Pull request 13870 adds the number to the instructions. It still fits main and its
> checks pass. The one review finding is fixed, but nobody has reviewed the fix.
> **What is left:** A second review and the merge. New instructions would spoil two paid trial lessons.
> **Next step:** The lessons coordinator lifts the hold as soon as both trial lessons are saved.

[Credit](../pstack-provenance.md).
