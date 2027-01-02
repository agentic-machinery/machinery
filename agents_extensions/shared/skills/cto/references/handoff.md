# Handoff

For a planned handover, write one short note and ask the service to restart. The note helps the next session recover
context; a crash before it is written never prevents startup, and workers continue in their own scopes.

Act on an authorized handover order or on the keeper's context request, which arrives as ordinary Fleet mail. Check that it
still applies to your session. Finish the current step and preserve active goals and holds. Leave the provider and account
alone unless the operator has selected a change.

1. Run a last [cycle](cycle.md) so every number is current. Check that the work queued in each pool
   outlasts the expected gap to the next session, and cover a shortfall with the cycle's queue step.
2. Update the [mistakes ledger](learning.md) and record the session scorecard there or on its tracker item: PRs merged, median
   approved-to-merged time, rework rounds per PR, disk cleaned, new mistakes and repeats.
3. Reconcile `lu-driver-state render --lane cto` and `lu-driver-state check --lane cto`. Every open order, goal, commitment, in-flight task,
   blocker, parked item and next action has an item; update existing ones and never replace unfinished items with a session
   summary. Reconcile the open owner waits as the
   [owner-promise recipe](recipes.md#journal-and-owner-promises) says.
4. **Give every unfinished item a home**: a live task, or an open issue that states its owner and next action. Write the
   missing issues now. An item that has neither does not go in the note.
5. [Render the note](recipes.md#render-a-cto-draft) from the template below. Add exactly one with
   `lu-driver-state add --lane cto --kind handoff_note`, the rendered body as the entire `--statement`, a unique request
   alias, an owner and a done condition. Read it back with `show`, and look up the alias before you retry an uncertain write.
6. Drain the inbox, and apply and acknowledge the request. Leave uncertain effects unacknowledged and record what needs
   reconciliation. Stop local waits as your harness guide says.
7. As your final action run the restart. The service ends the old session, starts the saved provider and checks for a new
   session with a live lease and model usage.

```bash
lu-start-cto --restart
```

For an approved change use `lu-start-cto claude a`, `lu-start-cto claude b`, `lu-start-cto codex` or `lu-start-cto grok`
instead. Success means that the manager accepted the job. Report a refusal with its reason. Never launch a second provider
or repeat an uncertain request.

## What the note contains

An index of at most 4,000 characters unless the host configures another limit. It links to issues and live tasks, and the
successor reads their current state there. Leave out PR heads, check results, history and handles that end with your
session. Write for a different model on a different harness.

```text
1. <next action> (<C-item>, <owner/repo#issue or live task ID>)
2. <next action> (<C-item>, <owner/repo#issue or live task ID>)
3. <next action> (<C-item>, <owner/repo#issue or live task ID>)

Live workers:
- <task ID> <full run nonce> <owner/repo#issue>: <deliverable>
Open PRs:
- <owner/repo#PR> for <owner/repo#issue>: <next step and its owner>
Mode:
- <CTO-only or lanes running, worker cap, reviewer defaults in force>
Parked:
- <owner/repo#issue> (<C-item>): <condition to resume>
```

- List every live task with its full run nonce, because the wait refuses a shortened one. Render each pair with the
  `task_id` and `task_nonce` slots.
- Every next action and `Parked:` line names an issue or a live task. An open owner wait goes under `Parked:` with its ask
  ID and issue.
- Write `none` under an empty label. A Codex successor builds its recall check from the four labels, so give them at least
  four distinct facts, with one about active work and one under `Mode:` or `Parked:`.
- Resolve a refused reading slot before you write the note. Private detail stays in the driver-state database or the private
  infra repository (core P8).

Keep `.claude/epics-epic/DRIVER-STATE.md` under 4 KB (`wc -c`): only the pinned provider facts needed in every model call and
the instruction to run `render` and `check` first, never tracker state.
