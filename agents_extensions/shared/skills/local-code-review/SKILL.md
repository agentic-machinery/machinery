---
name: local-code-review
description: Review an exact local, commit, branch, or PR code/infra target with independent review and behavior proof; excludes learner semantics.
argument-hint: "[local | commit <sha> | branch <branch> <base> | pr <number>]"
---

# Closeout Review: $ARGUMENTS

This skill supports only `code` and `infra` review profiles. `freeze` may
store `ukrainian` as a behavior-proof carrier and still selects no reviewer
here. A normal BIO
learner-content request routes to `$curriculum-lifecycle` (or directly to
`$track-completion` for one module), which owns the single bounded
`$post-build-review` gate. `resolve-reviewer` fails before route selection for
any learner-content semantic profile or domain. Do not duplicate post-build
semantic review here.

Use the explicit target in `$ARGUMENTS`: `local`, `commit <sha>`,
`branch <branch> <base>`, or `pr <number>`. The checklist below owns target
semantics, scope freezing, non-mutating checks, cross-family reviewer
resolution, finding adjudication, and separate behavior proof. A clean
working tree never substitutes for reviewing a requested commit or PR.

For the review of record, use `"$PY" -I -m lu_machinery.review.record_cf_verdict` after the
toolful review settles. It posts a PR comment bound to the exact head, with
model/family/harness provenance. GitHub rejects an API approval review when the
shared bot identity also authored the PR (`gh pr review --approve` uses that API).
Post the verdict as a PR comment bound to the reviewed head SHA, not as an
approval review. The comment must still come from an independent cross-family
reviewer (any qualified non-author reviewer at the review policy's Low tier); a shared posting identity does not establish independence. See
`workflow.md` § Merge policy.
Resolve `PY` with the [review-loop setup](../review-loop/SKILL.md#review-loop).
The `-I` flag keeps the worktree off Python's import path so the command loads
the installed recorder.

Red-team exception (`workflow.md` § Merge policy), for code review only:
only when no eligible outside-family reviewer exists, resolve with
`closeout_cli resolve-reviewer --review-mode red_team` (with the checklist Step 4's
`--claude-account`), dispatch a
separate review task with `dispatch.py dispatch --review-mode red_team
--prompt-file <file>` whose prompt text names a red team, then add
`--review-mode red_team --red-team-prompt <file>` to the recorder command above.
The author's task stays refused, and so does every canonical
concrete model that authored a commit on the branch, on any harness; a
review is refused with a typed error only when no validated author model
exists; unknown historical authors stay recorded as UNKNOWN, and
`--review-author-model` only adds a model to compare against: it never
overwrites recorded task evidence, and a conflict with validated
evidence is refused; seats whose own code is under review stay excluded
as usual; the reviewer always runs as a separate fresh-session review
task, and a different model of the same family may serve, subject to
qualification and the risk floor, only as same-family dissent, never as
cross-family independence. A red-team publication or dispatch is also
refused when a recorded verdict from a non-red-team review for the same
exact head is CHANGES_REQUESTED or BLOCKED, or when such a review of
that head is still in flight. The tools refuse a missing or non-red-team
prompt, a prompt changed after admission, a non-review dispatch, and a
red-team dispatch while an eligible outside-family reviewer exists (the
resolver then selects that reviewer instead). The verdict is labelled
`review_mode=red_team`; it never replaces cross-family clearance when an
outside-family reviewer is available.

## Coordinate the review

The author or review coordinator uses the [checklist](local-code-review-checklist.md)
to resolve the target, freeze scope, seat the independent reviewer, adjudicate
findings and record behavior proof. The reviewer uses the completed brief, trusted
[policy §3](../review-loop/references/policy.md#3-findings) and the reply schema.
The [review-loop brief](../review-loop/references/brief.md) supplies the round and
reply instructions.

## Output

Print a structured report to the conversation (the checklist's Step 8 gives
the exact shape). Do NOT write a file unless specifically asked.

## Durable evidence (#11342)

Put the verdict and supporting evidence in the result text. Workers write
additional artifacts under their own worktrees. Dispatch v2 does not preserve
these artifacts automatically. Explicitly retrieve and verify any required
artifacts before cleanup or reuse, and cite their verified durable locations
in the result.
