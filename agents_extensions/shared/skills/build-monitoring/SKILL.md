---
name: build-monitoring
description: Launch or watch an isolated V7 curriculum build and interpret its Monitor events and state.
---

# Build monitoring

Never poll a build with `ScheduleWakeup` or a loop. Start it from the product checkout through the `Monitor` tool, always with `--worktree`, so that it runs in
`.worktrees/builds/{level}-{slug}-{stamp}/` and main stays clean:

```
Monitor(
    command=".venv/bin/python -u scripts/build/v7_build.py {level} {slug} --worktree 2>&1 | grep --line-buffered '^{\"event\"'",
    description="V7 build events for {level}/{slug}",
    persistent=True,
    timeout_ms=3600000
)
```

Each JSONL line becomes one notification: lifecycle (`phase_done`, `review_score`, `module_done`), writer and reviewer telemetry
(`writer_*`, `reviewer_*`, `phase_*_summary`) and correction problems (`*_unparseable`, `reviewer_fixes_anchor_unmatched`).
