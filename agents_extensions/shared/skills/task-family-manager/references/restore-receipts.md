## Restore and receipts

To restore, call `set_thread_archived` with `archived: false`, then reconcile the same task. `VERIFY` ([shared arguments](manifest.md#shared-arguments))
keeps the operation ID of the archive preview and a task it selected; a fresh ID has no stored plan:

```bash
.venv/bin/python -m lu_machinery.orchestration.task_family reconcile-restore "${VERIFY[@]}"
```

Print the durable receipt at any point:

```bash
.venv/bin/python -m lu_machinery.orchestration.task_family receipt --repo-root /absolute/project --family-id issue-5140-family \
  --operation-id <operation-uuid> --json
```

Report planned and actual actions, skipped resources with reasons, failures with recovery steps, how to restore, what is kept, and the receipt path under
`.agent/task-families/<family>/operations/<operation>/`.
