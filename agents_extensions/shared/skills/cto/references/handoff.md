# Handoff

The keeper alone owns CTO restarts. Check remaining context against the current
native compaction boundary early. In Claude, use the live context readout and
the keeper's current policy. In Codex, use the [effective window and live usage](recipes.md#check-the-native-codex-cto-window)
for this native thread. Leave automatic compaction enabled as a fallback. When
the margin is thinning, reconcile the tracker and arrange an early handoff through
the existing keeper path while there is room to verify it. Use a request authenticated
for this session and generation. If the installed path cannot prove that request or
the exit transition, record the hold and reconcile with the keeper. A compaction count
or `HANDOFF-DONE` text alone supplies no transition authority.

On the keeper's verified request, finish the current step and prepare its destination.
Keep inbox and worker watchers armed through exit. Before ending a turn that started
a host unit, verify its wake. Preserve the active goal and every hold through the transfer.

1. Run a last [cycle](cycle.md) so every number is current. Check that every pool has queued work
   that will outlast the expected gap to the next session. Apply the cycle's queue step to any shortfall.
2. Put `{{utc}}` and the other live readings in the handoff template.
3. Update the mistakes ledger ([learning](learning.md)): new entries, status changes and
   recurrence counts.
4. Reconcile `lu-driver-state render --lane cto` and `lu-driver-state check --lane cto`.
   Every open thing must have an item: orders, goals, commitments, in-flight work, blockers,
   parked work and next actions. Update existing items with `link`, `note`, `evidence` and
   `status`; never replace unfinished items with a new session summary.
   Reconcile the open owner waits against tracker history and the owner's replies as described
   in [startup](startup.md#2a-read-the-journal-firing-alerts-and-owner-promises). Record each
   answer on its original ask with `owner-wait answer`, then rerun the render and open list.
5. After the keeper's request, [render the handoff](recipes.md#render-a-cto-draft)
   from the template with the details below. Use the rendered plain body as
   the entire `--statement` for `lu-driver-state add --lane cto --kind handoff_note`.
   Require a successful render and body extraction before calling the writer.
   Keep the evidence block in private scratch. Supply a unique request alias,
   an owner and a done condition. Read back the full committed item with
   `show`. Look up the alias before retrying an
   uncertain write. Prepare the directed rollover through
   [thread-rollover](../../thread-rollover/references/prepare.md#native-cto-transfer)
   using that exact note ID. Keep the resulting packet receipt outside the note.
   If the handoff names the Claude account the next seat must run on, set the CTO launcher's saved
   default Claude account to it (see the private operations doc) before the seat restarts, so a
   relaunch with no account argument starts on it. That setting is separate from the dispatch
   default account; both must name the same account when the handoff moves the seat.
6. List every background task and Monitor stream you started. In Claude, use
   `TaskStop` for background tasks other than the retained inbox and worker
   watchers. The keeper answers Claude's exit dialogue. In Codex, the
   supervisor shuts down its watchers and the native process. The successor
   [drains durable deliveries](recipes.md#drain-ordinary-deliveries) with its own
   worker ID and restarts [deliveries wait](cycle.md) to catch mail queued during
   transfer. Delegate workers keep running.
7. Write the durable brief (core.md P7), run the same final drain and reconcile
   late changes. Record unapplied IDs, their owners and next actions, plus confirmed
   relay message IDs. Leave unapplied deliveries unacknowledged. Then emit
   `HANDOFF-DONE <exact keeper token>` and stop work. The keeper checks the
   committed note's freshness, token, native thread and generation before exit.
   Completion needs the successor's verified startup, lease and reconciled work.
   In Claude check SessionStart hydration. In Codex check the native successor ID
   and directed resume confirmation, then mint the
   [recall canary](../../thread-rollover/references/health.md#codex-cto-recall).
   If automatic compaction runs, follow Claude's PostCompact gate or Codex's recall
   scoring procedure before resuming. On canary failure, signal handback and hold
   for the keeper's request.

The `handoff_note` contains:

- The next three actions by item ID, first as a numbered list.
- Timestamp, native SessionStart ID and context. Put these exact field labels on
  separate lines for the keeper's transfer check.
  - `Handoff token: <exact keeper token>`
  - `Predecessor thread: <native SessionStart ID>`
  - `Stream generation: <SESSION_STREAM_GENERATION>`
  - `Destination provider: <claude|codex>`
- Mode: CTO-only or lanes running, worker cap and reviewer defaults in force.
- Disk used and free, and what was cleaned this session.
- Every open PR touched: repository, number, head SHA, verdict at that head, CI and queue state.
- Every live worker: task ID, FULL run nonce, agent, deliverable and whether its wait is armed.
- Scorecard: PRs merged, median approved-to-merged time, rework rounds per PR, new mistakes
  and repeats by ledger item ID. A repeat names its source fix.
- Parked item IDs, locations, state and condition to resume, or none.
- Owner answers from the last 24 hours, with the original ask IDs, and the IDs of still-open
  owner waits. Use the render's `Owner answers` section and the
  [owner-wait projection](recipes.md#journal-and-owner-promises). Use `show <ID>` for history.
- Startup: record the keeper's launcher intent and scratch helper path.
- Watcher IDs and what each watched, so the next session can re-arm them.

Use a task ID and its exact nonce as the selectors for the `task_id`,
`task_nonce` and `task_status` slots. The renderer verifies both against the
dispatch status before writing the full nonce for the successor.

Keep `.claude/epics-epic/DRIVER-STATE.md` under 4 KB (`wc -c`). Its only content is pinned
provider facts needed in every model call and instructions to run
`lu-driver-state render --lane cto` and `lu-driver-state check --lane cto` first.
Do not write a markdown handoff block or duplicate tracker state there.

The keeper's verified request supplies its token, generation and destination
provider for the required envelope lines. Render state, time, context, PR heads
and dispatch identities through the reading slots. If a slot is refused, resolve
the reading before writing the note. Public briefs follow core.md P8. Keep
private detail in the driver-state database or the private infra repository.
