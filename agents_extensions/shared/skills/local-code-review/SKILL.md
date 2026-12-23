---
name: local-code-review
description: Review an exact local, commit, branch, or PR code/infra target with independent review and behavior proof; excludes learner semantics.
argument-hint: "[local | commit <sha> | branch <branch> <base> | pr <number>]"
---

# Closeout review: $ARGUMENTS

Take the target from `$ARGUMENTS`. A clean working tree never stands in for a commit or PR that was asked for.
Only the `code` and `infra` profiles are reviewed here. Learner content goes to `$curriculum-lifecycle`, or
`$track-completion` for one module, whose `$post-build-review` is the one semantic gate; its Ukrainian reviewers come
from the [`ukrainian` profile](../review-loop/references/ukrainian.md#seats). `freeze` may store `ukrainian` only to
carry behavior proof.

- **The author or coordinator** follows the [checklist](local-code-review-checklist.md): target, frozen scope,
  static checks, independent reviewer, findings and behavior proof.
- **The reviewer** uses the brief, [policy §3](../review-loop/references/policy.md#3-findings) from the trusted
  base and the reply schema.
- **Rounds, dispatch and the recorded verdict** belong to [review-loop](../review-loop/SKILL.md).

The verdict of record is a PR comment bound to the exact head, posted by
`"$PY" -I -m lu_machinery.review.record_cf_verdict` after the toolful review settles. Never use
`gh pr review --approve`: GitHub rejects it when the shared bot identity also authored the PR. That shared
identity proves no independence. The reviewer must be cross-family, or any qualified non-author at the
[Low tier](../review-loop/references/policy.md#2-risk-tier-is-set-by-the-change).

## Red-team exception

For code review only, and only when no eligible outside-family reviewer exists (`workflow.md` § Merge policy):

1. Resolve as in [review-loop step 2](../review-loop/SKILL.md#steps), `--claude-account` included, and add
   `--review-mode red_team`.
2. Dispatch a separate, fresh-session review task with `--review-mode red_team --prompt-file <file>`. The
   prompt text must name a red team and stay unchanged after admission.
3. Add `--review-mode red_team --red-team-prompt <file>` to the recorder command.

The tools refuse the author's task, every concrete model that authored a commit on the branch (on any harness),
a review with no validated author model, seats whose own code is under review, and any red team while an
eligible outside-family reviewer exists. They also refuse when a normal review of the same head is in flight or
recorded `CHANGES_REQUESTED` or `BLOCKED`. `--review-author-model` only adds a model to compare; it never
overwrites task evidence, a conflict with validated evidence is refused, and unknown historical authors stay
`UNKNOWN`. Another model of the same family may
serve, within qualification and the risk floor, as same-family dissent and never as cross-family independence.
The verdict is labelled `review_mode=red_team`.

## Output

Print the checklist's Step 8 report in the conversation, with the verdict and its evidence. Write no file unless
asked. Dispatch v2 does not keep a worktree's artifacts: retrieve and verify any you need before cleanup, and
cite where they now are.
