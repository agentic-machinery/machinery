## Build the manifest

Create a versioned manifest from tool-backed exact IDs: structured fork responses or persisted spawn edges first. Add reviewer, handoff, replacement and
rollover relations only on explicit evidence. `issue_or_pr_member` may be display-only (`family_defining: false`).

```json
{
  "schema_version": 1,
  "family_id": "issue-5140-family",
  "seed_task_id": "<lead-uuid>",
  "nodes": [
    {"task_id": "<lead-uuid>", "title": "Plan lifecycle", "project_root": "/absolute/project",
     "worktree": null, "branch": null, "pr_id": null,
     "metadata": {"cwd": "/absolute/project", "status": "completed"}},
    {"task_id": "<worker-uuid>", "title": "Implement lifecycle", "project_root": "/absolute/project",
     "worktree": "/absolute/project/.worktrees/dispatch/codex/example", "branch": "codex/example", "pr_id": "123",
     "metadata": {"cwd": "/absolute/project", "status": "completed"}}
  ],
  "relations": [
    {"source_id": "<worker-uuid>", "target_id": "<lead-uuid>", "relation_type": "subagent_of",
     "evidence": "codex_app fork response sourceThreadId", "family_defining": true}
  ]
}
```

Relation types: `root`, `subagent_of`, `reviewer_for`, `handoff_of`, `replacement_of`, `rollover_generation_of`, `issue_or_pr_member`.

## Inspect before any change

```bash
.venv/bin/python -m lu_machinery.orchestration.task_family inspect --manifest /absolute/manifest.json --json
```

Show the included and excluded task IDs, roles, relation count, resources and blockers. Stop on unknown endpoints, conflicting parents, cycles, incompatible
project roots, or anything other than one root.

Read the native pinned inventory first and keep the evidence. The planner does not take it in: each affected task still needs its own
`--select-task <TASK_UUID>` and `--confirm-pin-unknown <TASK_UUID>`. Never pass a Boolean, and never skip this because the inventory was readable.

## Shared arguments

The operation files write `$PLAN` and `$VERIFY` for these. Use a fresh UUID for each
preview, and repeat the two selection arguments for every task. Fill `VERIFY` from the stored plan before any native action: that plan's operation ID, one task
it selected, and that task's exact expected title. Never use a fresh ID to reconcile.

```bash
PLAN=(--repo-root /absolute/project --manifest /absolute/manifest.json --operation-id <operation-uuid>
  --base-title "Lifecycle complete" --select-task <task-uuid> --confirm-pin-unknown <task-uuid>
  --actor codex/operator --json)
VERIFY=(--repo-root /absolute/project --family-id issue-5140-family --operation-id <operation-uuid> --db auto
  --task-id <task-uuid> --cwd /absolute/project --expected-title "<exact title of this task>")
```
