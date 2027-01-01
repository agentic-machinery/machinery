---
name: review-loop
description: Run the bounded independent review of one pushed change to a recorded exact-head verdict, inside full-send or full-stop. Use for the review of record of a code, infra or Ukrainian change.
argument-hint: "<branch> [pr <number>]"
---

# Review loop

The [policy](references/policy.md) is the single source for tiers, findings, rounds and recording: read it before every
round. `"$PY"` is the [bound interpreter](../full-send/references/delivery.md#interpreter); run every recorder command
with `-I`, which loads the installed recorder instead of the worktree's. The owner of the brief, the driver, the
integration owner or the CTO runs this as soon as the head is pushed and the PR is open, in parallel with CI. ACP
discussion is never review.

**Read the tier first:**

```bash
"$PY" -m lu_machinery.review.tiers --repository "$REPOSITORY" --pr "$PR"
```

`trivial` needs no review: stop here and land on green CI. The others set `$RISK`.

## Steps

Before each round and after each wait, drain the inbox for a
[release pause](../full-send/references/delivery.md#release-pause).

0. **Bring the head up to date before every round.** Answer open review comments with evidence, fix every
   accepted `in_scope_blocker` and run the checks: a round is never spent on a defect you already know. Skip
   repairs to code a new approach replaces.
1. **Freeze the [brief](references/brief.md)** in round 1. Later rounds reuse its scope unchanged; new code
   goes in a new PR.
2. **Let the resolver pick the reviewer.** Never pick one yourself, and never review your own work. The profile
   is `infra` for the build pipeline, gates, CI, deploy, agent runtime, dispatch, review or routing, and the
   rules and config that govern them; `code` for other code; `ukrainian` for learner-facing Ukrainian, with
   its own [seats](references/ukrainian.md). A mix of code and infra is `infra`.

   ```bash
   REVIEW_PROFILE=infra
   REVIEW_CAPABILITY_FLAGS=()   # (--required-capability browser) when the brief has a browser step
   "$PY" -m lu_machinery.review.closeout_cli --state-file "$STATE" \
     target --mode branch --branch "$BRANCH" --base "origin/$BASE"
   "$PY" -m lu_machinery.review.closeout_cli --state-file "$STATE" \
     resolve-reviewer --author-model "$AUTHOR_MODEL" --review-profile "$REVIEW_PROFILE" \
     --domain "$REVIEW_PROFILE" --risk "$RISK" \
     "${REVIEW_CAPABILITY_FLAGS[@]}" \
     ${CLAUDE_ACCOUNT:+--claude-account "$CLAUDE_ACCOUNT"}
   ```

   `AUTHOR_MODEL` is the model of an author of the PR's commits, not yours if you committed nothing. A change by two
   families can return two seats in `quorum`: dispatch both, each with the `AUTHOR_MODEL` of an author outside that
   seat's family.

   Set `CLAUDE_ACCOUNT` only if the dispatch will pass the same `--claude-account`. Add `--owned-path`,
   `--subject-seat` or `--subject-family` when the change governs a seat's adapter or reviewer hooks. Keep the
   returned model, every account flag in `invocation` (`REVIEW_ACCOUNT_FLAGS`) and
   `requires_silence_timeout`; if true, pass `--silence-timeout 3600`. Exit 1 means no eligible reviewer,
   `REVIEW_BROWSER_UNAVAILABLE` included: send the CTO the trace, or use the red-team exception exactly as
   `workflow.md` § Merge policy states it.
3. **Ask for admission, then dispatch** read-only at the exact pushed head:

   ```bash
   "$PY" -I -m lu_machinery.review.record_cf_verdict budget-check --repository "$REPOSITORY" --pr "$PR" \
     --review-profile "$REVIEW_PROFILE"
   # FLEET_REPO_KEY is the target's key in fleet_repos.yaml.
   "$PY" -m lu_machinery.dispatch dispatch \
     --agent "$REVIEW_AGENT" --model "$REVIEW_MODEL" --effort high "${REVIEW_ACCOUNT_FLAGS[@]}" \
     --mode read-only --worktree --repo "$FLEET_REPO_KEY" --task-id "$REVIEW_TASK" \
     --prompt-file "$REVIEW_BRIEF" --branch "$BRANCH" --pinned-head "$HEAD_SHA" --pr "$PR" \
     --review-profile "$REVIEW_PROFILE" --review-author-model "$AUTHOR_MODEL" --risk "$RISK" \
     --review-mode cross_family --require-review-verdict
   ```

   Use the same profile for the query and dispatch. Stop as soon as the required approvals converge.
   Exit 0 admits the round. On `REVIEW_OUTCOME_REQUIRED`, record the missing outcomes (step 5) and ask again; any
   other refusal stops the loop. Dispatch refuses a head with a failed required check,
   unless you posted its [infrastructure evidence](../../../../docs/runbooks/ci-gate.md) first. It prints the
   task ID, then the run nonce: keep both. Bound attempts (`--review-id`, `--attempt-id`, `--review-attempt`)
   follow [their runbook](../../../../docs/runbooks/formal-review-attempt-isolation.md#running-a-bound-attempt)
   and never take `--require-review-verdict`.

   **Supplemental review** is off, unless the brief has the complete line `MEASURE: <model id> until <n>
   samples`; its writer removes it after `n`. Then dispatch exactly that model, read-only, on the first review
   head, with `--research-role advisory`, `--pinned-head` and the PR number in the prompt, but no `--pr` or
   review flags. Check its findings and put model, effort, verdict,
   [score](../drive-epic/references/decision-report.md#council-optional-independent-panel) and dispositions in
   the PR body. It has no landing authority. Start it with the reviewer of record and show neither the other's
   findings. Grok 5 has [its own command and count](../../../../docs/runbooks/grok-5.md#second-reviews).
4. **Wait with one `pr_wait` command**, and never dispatch again:

   ```bash
   "$PY" -I -m lu_machinery.orchestration.pr_wait \
     --pr "$PR" --repo "$REPO" --head "$HEAD_SHA" \
     --review-task "$REVIEW_TASK" --review-nonce "$REVIEW_NONCE" \
     --until ready
   ```

   `pr_wait` watches the review task, recorded GitHub verdict, PR checks and worker mail together, prints
   nothing in between, and exits `0` on an actionable event (`ready`, `verdict_rejected` with open findings,
   `ci_red` with failed log lines, `review_failed`, `review_done_unrecorded`, `merged`, `closed`, `head_moved`
   or `mail`), `124` (`still_waiting` at the harness ceiling — 900 s AGY, 540 s Claude/Codex; start again,
   never more often than every 8 minutes), or `3` (`unknown`: report it). When waiting on a standalone review
   task without a PR, run `"$PY" -m lu_machinery.dispatch wait "$REVIEW_TASK" --run-nonce "$REVIEW_NONCE" --timeout 540`
   (exit `0` done, `124` still running, `1` failure, `2` refused).
5. **Settle.** The record must show `done`, the attested model and family, and a head equal to the pushed tip.
   Verify each finding against the code, not only the verdict line, and give it a disposition. Fix through the
   authoring lane with the smallest change that resolves it. Compare `git diff --shortstat` with round 1: if
   the fixes clearly grow the change, [stop and ask](references/policy.md#4-convergence). A decline needs
   file:line or test evidence and never clears a blocking verdict.

   Once step 7 records a blocking verdict, label each blocking finding ID before the next round.
   If there are no blocking IDs, skip this command:

   ```bash
   "$PY" -I -m lu_machinery.review.record_cf_verdict finding-outcome --task-id "$REVIEW_TASK" --pr "$PR" \
     --finding F2 --label wrong --evidence '<one line that shows it>'
   ```

   With `--label fixed`, add `--finding-class <slug>` only with `--finding`. Placed workers need
   [support on both sides](../../../../docs/runbooks/review-to-lint.md#compatibility-note).
   Placed coordinator turns still omit the flag. Choose a
   [listed class](../../../../docs/runbooks/review-to-lint.md#canonical-slug-list-and-wave-2-candidates) or a new slug.
   A class seen in two PRs becomes a lint rule.

   Labels: `fixed`, `wrong` (the code was right), `invented` (it cites what does not exist),
   `no_live_trigger` (a named guard, caller or setting prevents it), `out_of_scope`, `duplicate`. All but
   `fixed` need evidence, which also goes in the next brief.
6. **Run another round only** for an open blocker, a `not_applicable` claim to confirm, changed behaviour or a
   moved head that cannot [carry its approval](references/policy.md#carry-an-approval-over-a-clean-update).
   Start at step 0 and put `budget-check`'s `rounds_used`, `final_round` and any extension or
   `repair_round` receipt in the [delta brief](references/brief.md#delta-rounds-round-2-and-later).
7. **The dispatcher records the verdict** when the review ends and
   [sends you one line](../../../../docs/runbooks/review-verdicts.md#recorded-by-the-dispatcher). Record by hand only
   when it says it could not, or to carry an approval, and never when
   [pending CI](references/policy.md#recording-the-verdict) is the verdict's only reason:

   ```bash
   "$PY" -I -m lu_machinery.review.record_cf_verdict --task-id "$REVIEW_TASK" --pr "$PR"
   ```

   If `publication_marker` starts with `failed:` for a review of record, run its import command first. Mark
   [carried findings](references/policy.md#recording-the-verdict) in the ledger. An accepted P0 or P1 on an
   approved PR means [hold it](../full-send/references/delivery.md#hold-a-pr) at once.

## Stop and report

Stop at a recorded APPROVE on the current head, or when `budget-check` refuses, the fixes grow the change, a
`local-code-review` Step 6 breaker trips (CTO), or a dispute is open after two replies (operator). Only an
APPROVE is approval: `SECURITY_VERDICT FAIL` blocks, and INCONCLUSIVE, `BLOCKED`, a timeout, an error or
silence approves nothing.

Report the SHA, the reviewer's model, family and harness, verdict, rounds, ledger, diff size before and after,
owners of open items, and tokens, tier and task family.

[Credit](../pstack-provenance.md).
