# Handoff

The keeper alone restarts the seat. Your harness file ([Claude](claude.md#hand-over),
[Codex](codex.md#hand-over)) says when to arrange the handoff, what to do with your waits and how to
finish. This page is the contract both share.

Act on a request authenticated for this session and generation, and respect its destination. If the
installed path cannot prove the request or the exit, record the hold and reconcile with the keeper.
A compaction count, a context warning or `HANDOFF-DONE` text alone supplies no transition authority.

Finish the current step and start nothing new. Keep the active goal and every hold through the
transfer. Workers keep running.

1. Run a last [cycle](cycle.md) so every number is current. Check that every pool has queued work
   that will outlast the expected gap to the next session. Apply the cycle's queue step to any shortfall.
2. Timestamp with `date -u +%Y-%m-%dT%H:%MZ`; never type a time.
3. Update the mistakes ledger ([learning](learning.md)): new entries, status changes and
   recurrence counts.
4. Reconcile `lu-driver-state render --lane cto` and `lu-driver-state check --lane cto`.
   Every open thing must have an item: orders, goals, commitments, in-flight work, blockers,
   parked work and next actions. Update existing items with `link`, `note`, `evidence` and
   `status`; never replace unfinished items with a new session summary.
   Reconcile the open owner waits against tracker history and the owner's replies as described
   in [startup](startup.md#2a-read-the-journal-firing-alerts-and-owner-promises). Record each
   answer on its original ask with `owner-wait answer`, then rerun the render and open list.
5. If the request names the Claude account the next seat must run on, set the CTO launcher's saved
   default Claude account to it (see the private operations doc) before the seat restarts. That
   setting is separate from the dispatch default account; both must name the same account when the
   handoff moves the seat.
6. Add exactly one fresh `handoff_note` after the request with
   `lu-driver-state add --lane cto --kind handoff_note`, a unique request alias, an owner and a done
   condition. Read back the full committed item with `show`. Look up the alias before retrying an
   uncertain write.
7. Prepare the directed rollover through
   [thread-rollover](../../thread-rollover/references/prepare.md#native-cto-transfer) with that exact
   note ID and only the arguments shown there. Verify the packet receipt and keep it outside the
   note: changing the note after this step invalidates the transfer.
8. [Drain](recipes.md#drain-ordinary-deliveries) the inbox a last time. Record late changes,
   unapplied delivery IDs with their owners and next actions, and confirmed relay message IDs on
   their durable items. Leave unapplied deliveries unacknowledged; the successor drains them with its
   own worker ID. Then finish the way your harness file says, and stop work.

The handoff is complete only when the successor has a verified start, its own lease, a confirmed
transfer, reconciled work and a first useful action.

## What the note contains

Write facts that a different model on a different harness can use. Leave out handles that end with
your session.

- The next three actions by item ID, first, as a numbered list.
- Timestamp, native SessionStart ID and context. These labels, each once on its own line, for the
  transfer check:
  - `Handoff token: <exact keeper token>`
  - `Predecessor thread: <native SessionStart ID>`
  - `Stream generation: <SESSION_STREAM_GENERATION>`
  - `Destination provider: <claude|codex>`
- `Open PRs:` every open PR touched, with repository, number, head SHA, verdict at that head, CI and
  queue state.
- `Live workers:` task ID, full run nonce, agent and deliverable for each. The wait compares the whole
  nonce, so a shortened one is refused.
- `Mode:` CTO-only or lanes running, worker cap and reviewer defaults in force.
- `Parked:` item IDs, locations, state and condition to resume, or none.
- Disk used and free, and what was cleaned this session.
- Scorecard: PRs merged, median approved-to-merged time, rework rounds per PR, new mistakes
  and repeats by ledger item ID. A repeat names its source fix.
- Owner answers from the last 24 hours, with the original ask IDs, and the IDs of still-open
  owner waits. Use the render's `Owner answers` section and the
  [owner-wait projection](recipes.md#journal-and-owner-promises).

Keep those four labels, with at least four distinct facts across them, at least one about active work
and one under `Mode:` or `Parked:`. A Codex successor builds its recall check from them.

Keep `.claude/epics-epic/DRIVER-STATE.md` under 4 KB (`wc -c`): only the pinned provider facts needed
in every model call and the instruction to run `render` and `check` first. Never put a handoff block
or tracker state there.

Every line is tool-backed or says NOT CHECKED with its command. Public text follows core.md P8;
private detail stays in the driver-state database or the private infra repository.
