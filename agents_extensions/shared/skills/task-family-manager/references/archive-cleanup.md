## Archive or finish and clean

- `preview-archive` is reversible and keeps transcripts, worktrees, branches and runtime resources.
- `preview-cleanup` archives tasks and may remove only exact, verified, family-owned resources. Purge is not implemented.

For non-trivial GitHub work, cleanup is only the last local part of the shared closeout contract. First load the `task-lifecycle.v1` ledger from its
`task-identity.v1` repository and issue:

```bash
.venv/bin/python -m lu_machinery.orchestration.task_closeout locate --identity-file /absolute/task-identity.json
.venv/bin/python -m lu_machinery.orchestration.task_closeout reconcile \
  --state-file /absolute/.agent/task-lifecycle/.../issue-N.json \
  --branch codex/N-topic --worktree /absolute/.worktrees/dispatch/codex/N-topic
```

Archived tasks, a finished worker, a merged PR or a `Fixes #N` keyword are not terminal proof. The receipt must verify the merge, deploy or certify goal, the
closed issue, and the exact branch and worktree cleanup. `BLOCKED_WITH_RECEIPT` stops `preview-cleanup` until its owner, reason, evidence and next action are
resolved.

`PLAN` and `VERIFY` are the [shared arguments](manifest.md#shared-arguments). Preview (use `preview-cleanup` for cleanup) and show the exact resource decisions
and blockers:

```bash
.venv/bin/python -m lu_machinery.orchestration.task_family preview-archive "${PLAN[@]}" --lineage-id <lineage-uuid> --db auto
```

Call `set_thread_archived` with `archived: true` once per selected task and reconcile at once with its current exact title:

```bash
.venv/bin/python -m lu_machinery.orchestration.task_family reconcile-archive "${VERIFY[@]}"
```

Only after every selected task verifies, run the stored cleanup plan:

```bash
.venv/bin/python -m lu_machinery.orchestration.task_family apply-cleanup --repo-root /absolute/project --family-id issue-5140-family \
  --operation-id <operation-uuid> --lineage-id <lineage-uuid> --plan-digest <64-lowercase-hex-digest> --json
```

Cleanup never calls `.git/hooks/post-merge`, `alias.cleanup-gone`, a broad gone-upstream pruner, remote branch deletion, forced worktree removal, auto-stash or
auto-commit, or lock deletion. A local branch is eligible only under the executor's exact PR, head, remote, worktree, snapshot and protected-base proof.
