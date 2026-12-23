## Rename

The preview stores an immutable rename map and its digest. Titles keep role and generation suffixes within 60 characters. A family rename selects every included
task. `PLAN` and `VERIFY` are the [shared arguments](manifest.md#shared-arguments).

```bash
.venv/bin/python -m lu_machinery.orchestration.task_family preview-rename "${PLAN[@]}"
```

After the user has seen the preview, call `set_thread_title` once per task with that task's exact `new_title`, and reconcile each result before the next, with
that `new_title` as the expected title:

```bash
.venv/bin/python -m lu_machinery.orchestration.task_family reconcile-title "${VERIFY[@]}" --plan-digest <64-lowercase-hex-digest>
```

Stop on the first mismatch. A retry only reads back when that exact action already succeeded.
