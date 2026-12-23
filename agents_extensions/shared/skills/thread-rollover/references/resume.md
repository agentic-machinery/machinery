## Resume and confirm

The CTO uses the [service startup procedure](../../cto/references/startup.md) instead.

In the fresh task, use the exact IDs and handoff path that `detect` returned, and read that handoff first. For a launcher-bound lane the content is its DB note:
the newest driver-state `handoff_note` that is not done or dropped (`lu-driver-state render --lane <lane>`, then `lu-driver-state show <ID>`); the packet carries
only identity and lifecycle. Finish the native title reconciliation or the recorded fallback from [preparation](prepare.md).

A pending packet: bind and resume the exact replacement.

```bash
.venv/bin/python -m lu_machinery.orchestration.thread_handoff bootstrap-replacement --agent <agent> --lineage-id <lineage-id> --rollover-id <rollover-id> --replacement-thread-id <exact-replacement-task-id> --evidence "exact replacement binding"
```

An already resumed packet: confirm it.

```bash
.venv/bin/python -m lu_machinery.orchestration.thread_handoff confirm-replacement --agent <agent> --lineage-id <lineage-id> --rollover-id <rollover-id> --replacement-thread-id <exact-replacement-task-id>
```

A native adapter that already registered the replacement can use the lower-level commands:

```bash
.venv/bin/python -m lu_machinery.orchestration.thread_handoff resume --agent <agent> --lineage-id <lineage-id> --rollover-id <rollover-id> --replacement-thread-id <exact-replacement-task-id>
.venv/bin/python -m lu_machinery.orchestration.thread_handoff confirm-started --agent <agent> --lineage-id <lineage-id> --rollover-id <rollover-id> --new-thread-id <exact-replacement-task-id>
```

Confirmation checks the stored binding and lease, without a quiz or canary, and uploads nothing. An exact retry needs the same clean, continuous checkout, is
idempotent and repairs the registry projection after a partial write; another replacement ID fails closed. Before you archive the predecessor, follow
[archive proof](archive.md): the app must show it idle and unpinned, and missing or ambiguous evidence preserves it.
