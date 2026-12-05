# Grok code and infra review routing

Grok 4.7 runs through xAI's Grok CLI (operator decision 2026-12-05, #2133).
For coding, run `dispatch --agent grok --model grok-4.7 --effort high`. Formal Grok
review stays off while `review_scheduler.endpoints.grok.formal_review_eligible` is false. Use the
reviewer resolver's eligible pick for a review of record.

## Native dispatch

A read-only Grok task uses this command. Replace the bracketed values with
the task ID and path to the brief.

```bash
.venv/bin/python -m lu_machinery.dispatch dispatch --agent grok --model grok-4.7 --effort high \
  --mode read-only --worktree --task-id <task-id> --prompt-file <brief>
```

A read-only dispatch can inspect a diff and run commands within its sandbox.
Formal Grok review is unavailable until the catalog switch is enabled.

## Formal review requirements after enablement

- Use the resolver-selected invocation at the requested risk. Native Grok can
  join the rotation at every risk, including critical and security paths.
  The resolver excludes xAI-authored work and the reviewer's own subject seat.
- The CLI reports `grok-4.7-build` as the executed model. The receipt binds
  the requested high effort to the CLI binary's SHA-256 and banner.
- Provide the exact head, diff and required checks in the brief. Record the
  reviewed head, model, family and transport. Follow `review-loop` and the
  same-head CI gate before landing.

See [model assignment](../../agents_extensions/shared/rules/model-assignment.md)
for eligibility and the approval required to enable the switch.

Parent: #5557 · stream #4707 · product #5512.
