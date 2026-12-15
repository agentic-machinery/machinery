# Handoff

Your harness file ([Claude](claude.md#hand-over), [Codex](codex.md#hand-over)) says when to arrange
the handoff and what to do with your waits. This page is the contract both share.

A handoff ends with one command, `ready-cto`. It writes a durable ready record, and only that record
lets the supervisor stop this session and start the successor. The supervisor first proves that the
successor can start. No step waits for an idle period, a quiet screen or an empty input box, so finish
everything else before you run it.

If the seat is waiting for a native approval, the request stays queued. Leave the approval to the
operator. Unattended restart is verified for seats that can receive the request.

Start on a `cto-handoff-request` delivery in the `claude-cto` inbox that names this thread and
generation, and respect its destination. Record its message ID and destination on a tracker item and
[acknowledge it](recipes.md#drain-ordinary-deliveries) before step 1: while you hold its lease,
`receive` returns it again and hides the mail behind it. `prepare` checks the request against the Fleet
record and accepts an acknowledged one.

A compaction count, a context warning or a message that only mentions a handoff is no request. If a
request names another thread or generation, or `prepare` refuses it, record the reason on the tracker
item, report it to the infra lane once and keep working. Acknowledge that request too. Recording the
refusal is its outcome.

Finish the current step and start nothing new. Keep the active goal and every hold through the
transfer. Workers keep running.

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
5. If the request names the Claude account the next seat must run on, set the CTO launcher's saved
   default Claude account to it (see the private operations doc). That setting is separate from the
   dispatch default account; both must name the same account when the handoff moves the seat.
6. [Render the note](recipes.md#render-a-cto-draft) from the template below and keep the evidence
   block in private scratch. Add exactly one fresh note with `lu-driver-state add --lane cto --kind
   handoff_note`, the rendered plain body as the entire `--statement`, a unique request alias, an
   owner and a done condition. Read back the full committed item with `show`. Look up the alias
   before retrying an uncertain write.
7. [Prepare the transfer](../../thread-rollover/references/prepare.md#native-cto-transfer) with that
   exact note ID, and keep the JSON it prints in private scratch. If `prepare` refuses the note for its
   size, move the part it names to an issue, add a shorter note and prepare again. Once `prepare`
   succeeds, leave the note alone: changing it invalidates the transfer.
8. [Drain](recipes.md#drain-ordinary-deliveries) the inbox a last time. The note is closed, so record
   each late change on its issue and on an open tracker item that links the issue, of a
   [kind `render` lists](recipes.md#drain-ordinary-deliveries). Leave a delivery you could not read or
   apply unacknowledged. The ready record returns it to the queue for the successor.
9. Deal with your waits the way your harness file says. Then, as your last action, run
   [`ready-cto`](../../thread-rollover/references/prepare.md#commit-the-transfer).

The handoff is complete only when the successor has a verified start, its own lease, a confirmed
transfer, reconciled work and a first useful action.

## What the note contains

The note is an index, at most 4,000 characters unless the host configures another limit. It links to
issues and live tasks, and the successor reads their current state from GitHub, the tracker and the
task store. Leave out PR heads, check results, history and anything else the successor can look up.
Write for a different model on a different harness, and leave out handles that end with your session.

```text
1. <next action> (<C-item>, <owner/repo#issue or live task ID>)
2. <next action> (<C-item>, <owner/repo#issue or live task ID>)
3. <next action> (<C-item>, <owner/repo#issue or live task ID>)

Request id: <message_id of the request delivery>
Predecessor thread: <native SessionStart ID>
Stream generation: <SESSION_STREAM_GENERATION>
Destination provider: <claude|codex>

Live workers:
- <task ID> <full run nonce> <owner/repo#issue>: <deliverable>
Open PRs:
- <owner/repo#PR> for <owner/repo#issue>: <next step and its owner>
Mode:
- <CTO-only or lanes running, worker cap, reviewer defaults in force>; task prefix <session prefix of your dispatched tasks>
Parked:
- <owner/repo#issue> (<C-item>): <condition to resume>
```

- Write the four transfer lines exactly once, at the start of a line, with no bullet. `prepare`
  compares them with the request and your leases.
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

## If you get another turn

Once `ready-cto` has printed `status: ready`, your work is over and your inbox identity is retired. If
a turn starts anyway, read the transfer and change nothing else:

```bash
"$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.fleet_comms deliveries cto-transfer --cto-receipt "$cto_receipt"
```

- An entry in `holds`, whether `consumed` is true or false: a named check failed and this session keeps
  running. The supervisor tries again by itself. Report the hold to the infra lane once, with the
  delivery ID and the stages in `holds`. For a `preflight` or `shutdown` stage, the host journal has the
  typed refusal code (`journalctl -t lu-driver`). Then go on to the line below that fits.
- `consumed: true`: the supervisor has accepted the record and it cannot be withdrawn. End the turn.
- `consumed: false`: end the turn, unless the next line applies.
- If this session must go back to work before the record is consumed, for example on an owner order,
  [cancel the transfer](../../thread-rollover/references/prepare.md#cancel-the-transfer). Claim mail
  again only after the cancellation succeeds.

Each failed stage also sends one durable `cto-handoff-hold` delivery from `cto-supervisor` to
`claude-cto`, with the transfer's delivery ID, receipt and stage. That is the alert to expect. Whoever
drains the inbox next, this session after a cancellation or the successor, reads it there. Report a
refusal from `holds` and that delivery. Text left on the old screen is no evidence: it can be a launcher
message, so never report it as something a person typed.
