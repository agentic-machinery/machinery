---
name: local-code-review
description: Review an exact local, commit, branch, or PR code/infra target with independent review and behavior proof; excludes learner semantics.
argument-hint: "[local | commit <sha> | branch <branch> <base> | pr <number>]"
---

# Closeout review: $ARGUMENTS

Take the target from `$ARGUMENTS`.
Only the `code` and `infra` profiles are reviewed here. Learner content goes to `$curriculum-lifecycle`, or
`$track-completion` for one module, whose `$post-build-review` is the one semantic gate; its Ukrainian reviewers come
from the [`ukrainian` profile](../review-loop/references/ukrainian.md#seats). `freeze` may store `ukrainian` only to
carry behavior proof.

- **The author or coordinator** follows the [checklist](local-code-review-checklist.md): target, frozen scope,
  static checks, independent reviewer, findings and behavior proof.
- **The reviewer** uses the brief, [policy §3](../review-loop/references/policy.md#3-findings) from the trusted
  base and the reply schema.
- **Rounds, dispatch and the recorded verdict** belong to [review-loop](../review-loop/SKILL.md).

The verdict of record is the PR comment that review-loop step 7 posts for the exact head, never
`gh pr review --approve` (`workflow.md` § Merge policy).

## Red-team exception

For code review only, and only when no eligible outside-family reviewer exists. `workflow.md` § Merge policy, Red-team
exception, sets every limit and the `review_mode=red_team` label; it is never cross-family independence.

1. Resolve as in [review-loop step 2](../review-loop/SKILL.md#steps), `--claude-account` included, and add
   `--review-mode red_team`.
2. Dispatch a separate, fresh-session review task with `--review-mode red_team --prompt-file <file>`. The
   prompt text must name a red team and stay unchanged after admission.
3. Add `--review-mode red_team --red-team-prompt <file>` to the recorder command.

## Output

Print the checklist's Step 8 report in the conversation, with the verdict and its evidence. Write no file unless
asked. Dispatch v2 does not keep a worktree's artifacts: retrieve and verify any you need before cleanup, and
cite where they now are.
