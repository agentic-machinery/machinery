# Review verdicts: effort, per-finding outcomes, and first-pass report

Every review verdict published by `lu_machinery/review/record_cf_verdict.py` records reviewer effort alongside reviewer identity and binds per-finding outcomes so reviewer routing can be evaluated on data (`#1704`).

Set `LU_PYTHON` to the absolute path of the installed machinery interpreter. Use `-I`
for recorder commands to keep the worktree off Python's import path.

## Verdict header and publication ledger

- **Readable header:** `Reviewer effort: <effort>` appears directly beneath `Reviewer model: <model>`, where `<effort>` is the canonical catalog effort level (`low`, `medium`, `high`, `xhigh`, `max`, `minimal`, `thinking`, `thinking-<level>`) or `unknown` when unattested/absent (`model_stats_rows.comparison_effort(model_stats_rows.effective_effort(task))`).
- **Terminal marker:** `<!-- cf-verdict v1 ... effort=<effort> -->`. `lu_machinery.orchestration.integration_sweep.parse_marker()` requires the readable `Reviewer effort:` line to match the marker's `effort=` token.
- **Carried approval:** `Carried from: <sha>` in the header and `carried_from=<sha>` in the marker name the head the reviewer read, when the recorder repeats an approval after one clean update from the default branch. It is no review: it charges no round and stays out of `publications.jsonl`; `verdict-receipts.jsonl` holds its readback receipt.
- **Backward compatibility:** Old verdict comments and legacy `publications.jsonl` lines without `effort` remain fully valid and readable.
- **Publication ledger (`batch_state/model-stats/publications.jsonl`):** `review-publication.v1` stores the optional `effort` field extracted from the verdict marker for reviews of record. Binding second reviews and voided chunks stay out of `publications.jsonl` (so they never enter first-pass statistics) and record a separate local readback receipt in `batch_state/model-stats/verdict-receipts.jsonl` (`review-verdict-receipt.v1`).

## Recorded by the dispatcher

When a review ordered with `--require-review-verdict` for a pull request ends `done`, the dispatcher runs
`record_cf_verdict` for it at once (`lu_machinery/dispatcher/verdict_record.py`), with every check of the command run
by hand. The task that owns the pull request at that moment, else whoever ordered the review, gets one line through
Fleet Comms. The review's task record keeps the outcome as `verdict_record`; `told` is the ID of that message. While it
is empty, the hourly cleanup sends the line again.

| `state` | Meaning | What to do |
| --- | --- | --- |
| `recorded` | The verdict is on the pull request. `text` is the recorder's receipt. | After a rejection, label its findings (below). |
| `refused` | The recorder refused. `text` holds its own words. Nothing was changed, unless `text` is a receipt whose `status` failed: then the verdict is on the pull request without its commit status. | Remove the cause, then record by hand. |
| `left_to_author` | The reply is `BLOCKED` without a counted finding. The cause may be pending CI or a missing capability, which is no verdict. | Follow the review policy, "Recording the verdict". |
| `pending` | GitHub's limit stopped the recorder, or the supervisor ended first. | Nothing: the hourly cleanup tries again. After a dead supervisor, `dispatch wait` on the review already does. |

Recording by hand stays safe at any time. The recorder finds the verdict that is already there and answers
`"comment": "existing"`. It is still needed to carry an approval to a new head.

## Record outcomes for a blocking verdict

After you record `CHANGES_REQUESTED` or `BLOCKED`, label each blocking finding before the
next review round. Use the existing IDs from the sealed review. If the verdict has no blocking
finding IDs, omit `--finding` and supply `--evidence` to label the verdict itself. An author
label describes what happened. It does not clear a recorded rejection.

The recorder saves the required IDs when it publishes a new blocking verdict. Both review
admission and publication on a later head refuse with `REVIEW_OUTCOME_REQUIRED` until the
author labels those IDs or labels a verdict with no IDs. Verdicts recorded before the
requirement was introduced keep their earlier behavior.

Outcome records live in the append-only `batch_state/model-stats/finding-outcomes.jsonl`
ledger (`review-finding-outcome.v1`).

1. **Author labels (`kind="label"`):** Record with the command below.

   ```bash
   "$LU_PYTHON" -I -m lu_machinery.review.record_cf_verdict finding-outcome \
     --task-id <id> --pr <N> --finding <F> --label <label> [--evidence <line>] [--finding-class <slug>]
   ```

   See [`review-to-lint.md`](review-to-lint.md) for the optional `--finding-class` defect-class slug table, compatibility note, and 2-PR lint-filing procedure.

   - `fixed` → `confirmed`
   - `wrong`, `invented`, `no_live_trigger` → `refuted`
   - `out_of_scope`, `duplicate` → `dismissed`
   - Any label contested by a later review (`CONTEST <id>: <reason>`, `kind="contest"`) → `contested`
2. **Later-approval diff resolutions (`kind="resolution"`):** When `record_cf_verdict` publishes an `APPROVED` verdict on a new head, it compares each earlier blocking (`CHANGES_REQUESTED`) review's blocking findings (P0–P2 and security findings at any priority) against the local Git diff (`prev_head..approved_head`). A finding whose cited file changed resolves `confirmed`; one whose file remained unchanged resolves `refuted`. The first recorded resolution for a finding is retained across later approvals; these lines never conflict with or overwrite explicit author labels (`kind="label"`) and never enter `real_precision` in `/api/fleet/model-stats`.
3. **Verdict requirements and labels.** A `verdict_requirement` row carries the blocking
   finding IDs. A `verdict_label` row carries the author's outcome for a verdict with no
   blocking IDs. It has no reviewer model or finding ID. The finding accuracy work in #1667
   uses `kind="label"` for findings and `kind="contest"` for reviewer disputes.

### Read back a verdict

```bash
"$LU_PYTHON" -I -m lu_machinery.review.record_cf_verdict show-verdict --task-id <review-task-id> [--pr <N>]
```

Read-only; returns JSON containing verdict metadata, `effort`, `effort_source` (`verdict_marker` or `task_record`), `second_review`, and per-finding `outcome` (`confirmed`, `refuted`, `dismissed`, `contested`, or `pending`) with provenance (`author_label`, `contested_label`, `later_approval_diff`, or `none`). A finding carries `follow_up: true` when review policy §3 makes it a follow-up: a P0–P2 finding outside the security and `tests` categories that lacks one of the four `trigger` fields or its `origin`, or whose `origin` is `pre_existing` with `outside_obligation` evidence (#2316). For code and infra reviews, a non-security, non-`tests` P2 finding outside `security_paths.py` carries `carried: true` in every round (#2540). Neither a follow-up nor a carried P2 blocks approval: a complete code or infra rejection whose findings are all carried P2s, follow-ups, or non-security P3s is published as an approval with them as residuals, and the outcome requirement of a rejection lists only the findings that block. `record` returns the follow-up ids as `follow_ups` and the residual ids as `residuals`.

## First-pass approval report

```bash
"$LU_PYTHON" -m lu_machinery.review.first_pass_report --days 30
"$LU_PYTHON" -m lu_machinery.review.first_pass_report --days 30 --by-reviewer --include-write-family
"$LU_PYTHON" -m lu_machinery.review.first_pass_report --days 30 --json
```

Read-only over `batch_state/model-stats/` (`rows.jsonl`, `publications.jsonl`, `finding-outcomes.jsonl`); makes no GitHub calls. Reports overall first-pass approval, per-(task family, risk tier) approval rates with 95% Wilson confidence intervals, blocking-verdict outcome coverage, and ledger coverage (including unjoined publications and unknown-effort PRs).

Use the `capture_required` section in JSON to measure coverage for blocking verdicts
recorded under the new requirement. Its denominator includes both `CHANGES_REQUESTED`
and `BLOCKED` verdicts published in the report window. A verdict counts as explained
once every required finding has an author label or the verdict has its own label. The
no-outcome share includes incomplete sets of labels and verdicts still waiting for the
author's next round. It is unavailable when the denominator is zero.

## Model-stats feed access

`GET /api/fleet/model-stats` (`view=full|page|samples|tokens`) and `/api/fleet/model-stats/planning` answer `200` for headerless local callers and same-origin loopback browser requests. `MonitorBrowserRequestMiddleware` (`lu_machinery/api/main.py` → `lu_machinery.api.runtime_router.browser_request_access_refusal`) intentionally returns `403` when browser headers (`Origin` or `Sec-Fetch-*`) name a cross-site fetch site, mismatched origin, or an unlisted `Host` outside loopback and `LU_MONITOR_ALLOWED_HOSTS`.
