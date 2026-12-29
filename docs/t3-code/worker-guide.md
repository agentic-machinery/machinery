# Working or reviewing behind T3 Code

**Today nothing changes.** Even after your coordinator moves, dispatch still starts you. Your work appears on our status page and in the coordinator’s report. A worker trial on the second server must pass before any switch.

**Later, dispatch alone** would give each run its own top-level thread. No `delegate_task`. Stop on a parent ends delegated children (`subagents.md`). Dispatch records the order before launch, binds your thread to the exact run nonce and reconciles lost replies. Never restart yourself or move an uncertain job to another machine.

The proposed launch belongs to dispatch alone (`t3 thread start --help`).

```bash
t3 thread start "$PROJECT" - --worktree "$BASE" --branch "$BRANCH" --title "$TASK" \
  --provider "$PROVIDER" --model "$MODEL" --option "$OPTION" --json < "$BRIEF"
```

Keep your assigned checkout, paths, account, model and limits. Read Fleet stops before acting. Ask the coordinator there. A thread message may answer a pending question (`t3 thread send --help`). Treat ambiguous answers as unresolved.

Return results, tests, risks and changed paths through the existing contract. Reviewers still verify the exact head independently and record the verdict through the approved route. A discussion or workflow approval cannot land a change.

Dispatch copies the result to the task record. Only after collection and any required merge and closeout may its adapter call `t3 thread settle "$THREAD"`. A message wakes settled work. Archive blocks mail (`thread-sidebar.md`). Never archive a seat. [CLI tried offline](README.md), **not tried** with live workers because the adapter is proposed.
