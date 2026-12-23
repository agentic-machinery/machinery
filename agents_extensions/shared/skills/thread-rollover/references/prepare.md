## Rollover

The CTO uses the [service handoff procedure](../../cto/references/handoff.md) instead.

Prepare only from the active task. This reserves every packet path and keeps cleanup false. Legacy epic, goal and phase flags are migration inputs only.

```bash
.venv/bin/python -m lu_machinery.orchestration.thread_handoff prepare \
  --agent <agent> --harness <harness> \
  --active-thread-id "<exact-active-task-id>" \
  --stream-epic <epic-number> \
  --issue-number <issue-number> \
  --semantic-title "<specific semantic task title>" \
  --task-family <task-family> \
  --role "<role>" \
  --terminal-goal <merge|deploy|certify>
```

It returns the identity envelope, the title transition, the receipt path and the next adapter action. The visible title is `#<issue> — <semantic title>`, or
`<task family> — <semantic title>` without an issue, and never shows runtime IDs. A blank, generic or identifier-only title fails. Only a legacy packet without
identity gets the fallback title and `terminal_goal: unknown`; you cannot pass that value.

In an app-capable task, set `ROLLOVER=(--agent codex --lineage-id <lineage-id> --rollover-id <rollover-id>)` and go in order:

1. Ask whether native creation is authorized:

   ```bash
   .venv/bin/python -m lu_machinery.orchestration.thread_handoff native-action "${ROLLOVER[@]}" --action create
   ```

2. Only on `needs_native_action: true`, call native `create_thread` once with the returned bootstrap prompt and the local project environment. A queued
   `clientThreadId` is not a task identity: wait for a real `threadId`, or record a failure and stop. Record the success before you bind, so a crash cannot
   authorize a duplicate:

   ```bash
   .venv/bin/python -m lu_machinery.orchestration.thread_handoff record-native-result "${ROLLOVER[@]}" \
     --action create --succeeded --evidence "create_thread returned threadId <exact-thread-id>"
   ```

3. Bind the replacement to the predecessor:

   ```bash
   .venv/bin/python -m lu_machinery.orchestration.thread_handoff register-created "${ROLLOVER[@]}" \
     --replacement-thread-id <exact-thread-id> --evidence "native create_thread result <exact-thread-id>"
   ```

4. Ask for the title change with `native-action "${ROLLOVER[@]}" --action title`. Only on `needs_native_action: true`, call native `set_thread_title` with its
   exact `arguments`, record the result, then read it back:

   ```bash
   .venv/bin/python -m lu_machinery.orchestration.thread_handoff record-native-result "${ROLLOVER[@]}" \
     --action title --succeeded --evidence "set_thread_title acknowledged"
   .venv/bin/python -m lu_machinery.orchestration.thread_handoff reconcile-native "${ROLLOVER[@]}" --action title
   ```

If a supported adapter is absent or fails, run `record-native-result --failed --error "..."` for that action and stop. On retry, run `native-action` first: it
reconciles the native state and never repeats an acknowledged action whose readback is pending. Readback compares raw strings. An acknowledgement without exact
task-ID and title readback never unlocks resume or confirmation, and a late failed retry cannot undo a recorded success.

**A harness without native title support** creates or binds its exact replacement itself, then records the fallback before resume:

```bash
.venv/bin/python -m lu_machinery.orchestration.thread_handoff bind-replacement \
  --agent <agent> --lineage-id <lineage-id> --rollover-id <rollover-id> \
  --replacement-task-id <exact-task-id> \
  --evidence "<exact dispatch/harness binding receipt>"
```

The receipt must say that mutation support is false and `attempted: false`. Carry the visible title in the dispatch record, brief, ledger, inbox, Monitor API and
final receipt. Do not call `register-created`, `native-action --action title` or `reconcile-native`, and never record a success for a missing adapter.

**Forced preparation** (`prepare --force-new-replacement`) may supersede only an untouched intent: no binding, create
authorization, acknowledgement, action or failure. Never edit, delete or reuse an immutable receipt
to resolve a collision.

**A legacy lease whose packet references a pristine plan for another rollover ID** needs a repair, not a new or forked task. With app or operator evidence that
`create_thread` was never called:

```bash
.venv/bin/python -m lu_machinery.orchestration.thread_handoff repair-native-intent \
  --agent codex --lineage-id <lineage-id> --rollover-id <current-rollover-id> \
  --evidence "App stopped before create_thread; exact receipt and binding are pristine."
```

It is idempotent for the same successor, refuses ambiguous, partial or already authorized state, and changes nothing natively. After success, start again at step 1.
