## Archive the confirmed predecessor

After `confirm-started` succeeds, read the exact `predecessor_thread_id` through
the native app. Archive only if authoritative app state proves that exact task
is idle and unpinned. Never infer pin state from its absence: use `unknown` and
preserve the predecessor when the app does not expose it.

```bash
.venv/bin/python -m lu_machinery.orchestration.thread_handoff native-action \
  --agent codex --lineage-id <lineage-id> --rollover-id <rollover-id> \
  --action archive --source-status idle --pin-state unpinned \
  --evidence "native read_thread/app state for exact predecessor UUID"
```

Only a response with `needs_native_action: true` authorizes native
`set_thread_archived` with the returned exact arguments. After a successful
native call, persist its result before readback, then reconcile the same action:

```bash
.venv/bin/python -m lu_machinery.orchestration.thread_handoff record-native-result \
  --agent codex --lineage-id <lineage-id> --rollover-id <rollover-id> \
  --action archive --succeeded --evidence "set_thread_archived acknowledged"
.venv/bin/python -m lu_machinery.orchestration.thread_handoff reconcile-native \
  --agent codex --lineage-id <lineage-id> --rollover-id <rollover-id> \
  --action archive
```

If the native action fails, record the failure and stop:

```bash
.venv/bin/python -m lu_machinery.orchestration.thread_handoff record-native-result \
  --agent codex --lineage-id <lineage-id> --rollover-id <rollover-id> \
  --action archive --failed --error "<actual native failure>" \
  --evidence "<tool-backed evidence of the attempted archive and its failure>"
```

On retry, begin with `native-action --action archive` and the same proof flags; never repeat an acknowledged change while its readback is pending. Any missing
proof, unconfirmed replacement, title mismatch, ambiguous identity, running status, pinned or unknown pin state, missing app or partial failure preserves the
predecessor and records a retryable blocker. Unrelated tasks are never archive candidates.

Delete or pause an old heartbeat only after `confirm-started` reports `old_automation_ready_to_delete: true`.

For stale or duplicate-looking packets, never delete the lease, and never act on age alone. Authorized registry maintenance uses `create_maintenance_plan`, then
`apply_maintenance_plan`, with `MaintenanceAction.FINISH_CLEANUP`, `SUPERSEDE` or `ABANDON` and immutable proof. The proof contract is
`agents_extensions/shared/contracts/rollover-registry.md`.
