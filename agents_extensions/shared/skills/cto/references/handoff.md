# Handoff

For a planned handover, write one short note and ask the service to restart.
The note helps the next session recover context. A crash before the write never
prevents startup. Workers continue in their own scopes.

Act on an authorized handover order or the keeper's context request in ordinary
Fleet mail. Check that the request still applies to your session. Finish the current
step and preserve active goals and holds. Leave the provider and account alone
unless the operator has selected a change.

1. Run a last [cycle](cycle.md) so every number is current. Check that every pool has queued work
   that will outlast the expected gap to the next session. Apply the cycle's queue step to any shortfall.
2. Update the mistakes ledger ([learning](learning.md)): new entries, status changes and
   recurrence counts. Put the session scorecard there or on its tracker item: PRs merged, median
   approved-to-merged time, rework rounds per PR, disk cleaned, new mistakes and repeats.
3. Reconcile `lu-driver-state render --lane cto` and `lu-driver-state check --lane cto`.
   Every open thing must have an item: orders, goals, commitments, in-flight work, blockers,
   parked work and next actions. Update existing items with `link`, `note`, `evidence` and
   `status`; never replace unfinished items with a new session summary.
   Reconcile the open owner waits against tracker history and the owner's replies as described
   in [startup](startup.md#2a-read-the-journal-firing-alerts-and-owner-promises). Record each
   answer on its original ask with `owner-wait answer`, then rerun the render and open list.
4. **Give every unfinished item a home.** It is either a live task or an open issue that states its
   owner and next action. Write the missing issues now, with private detail only in the private infra
   repository. An item that has neither does not go in the note.
5. [Render the note](recipes.md#render-a-cto-draft) from the template below and keep the evidence
   block in private scratch. Add exactly one fresh note with `lu-driver-state add --lane cto --kind
   handoff_note`, the rendered plain body as the entire `--statement`, a unique request alias, an
   owner and a done condition. Read back the full committed item with `show`. Look up the alias
   before retrying an uncertain write.
6. Drain the inbox. Apply and acknowledge the request as ordinary mail. Leave uncertain
   effects unacknowledged and record what needs reconciliation. Stop local waits as
   described in your harness guide.
7. Run the following as your final action. The service ends the old session, starts
   the saved provider and checks for a new session with a live lease and model usage.

```bash
lu-start-cto --restart
```

For an approved change use `lu-start-cto claude a`, `lu-start-cto claude b` or
`lu-start-cto codex` as the final command instead. A successful return means
the manager accepted the job. A refusal needs its reason reported. Never launch
a second provider or repeat an uncertain request.

## What the note contains

The note is an index, at most 4,000 characters unless the host configures another limit. It links to
issues and live tasks, and the successor reads their current state from GitHub, the tracker and the
task store. Leave out PR heads, check results, history and anything else the successor can look up.
Write for a different model on a different harness, and leave out handles that end with your session.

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

- List every live task under `Live workers:` with its full run nonce. The wait compares the whole
  nonce, so a shortened one is refused. Render each pair with the `task_id` and `task_nonce` slots,
  which check it against the dispatch status.
- Give every `Parked:` line and every next action an issue or a live task. An open owner wait goes
  under `Parked:` with its ask ID and issue.
- Write `none` under an empty label. Give the four labels at least four distinct facts between them,
  with at least one about active work and one under `Mode:` or `Parked:`. A Codex successor builds its
  recall check from them.

Keep `.claude/epics-epic/DRIVER-STATE.md` under 4 KB (`wc -c`): only the pinned provider facts needed
in every model call and the instruction to run `render` and `check` first. Never put a handoff block
or tracker state there.

Resolve a refused reading slot before writing the note. Public issues follow core.md P8. Keep
private detail in the driver-state database or the private infra repository.
