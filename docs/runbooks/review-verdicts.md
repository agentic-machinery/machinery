# Review verdicts: effort, per-finding outcomes, and first-pass report

Every review verdict published by `lu_machinery/review/record_cf_verdict.py` records reviewer effort alongside reviewer identity and binds per-finding outcomes so reviewer routing can be evaluated on data (`#1704`).

Set `LU_PYTHON` to the absolute path of the installed machinery interpreter. Use `-I`
for recorder commands to keep the worktree off Python's import path.

## Verdict header and publication ledger

- **Readable header:** `Reviewer effort: <effort>` appears directly beneath `Reviewer model: <model>`, where `<effort>` is the canonical catalog effort level (`low`, `medium`, `high`, `xhigh`, `max`, `minimal`, `thinking`, `thinking-<level>`) or `unknown` when unattested/absent (`model_stats_rows.comparison_effort(model_stats_rows.effective_effort(task))`).
- **Terminal marker:** `<!-- cf-verdict v1 ... effort=<effort> -->`. `lu_machinery.orchestration.integration_sweep.parse_marker()` requires the readable `Reviewer effort:` line to match the marker's `effort=` token.
- **Backward compatibility:** Old verdict comments and legacy `publications.jsonl` lines without `effort` remain fully valid and readable.
- **Publication ledger (`batch_state/model-stats/publications.jsonl`):** `review-publication.v1` stores the optional `effort` field extracted from the verdict marker for reviews of record. Binding second reviews and voided chunks stay out of `publications.jsonl` (so they never enter first-pass statistics) and record a separate local readback receipt in `batch_state/model-stats/verdict-receipts.jsonl` (`review-verdict-receipt.v1`).

## Per-finding outcomes

Per-finding outcomes live in the single append-only ledger `batch_state/model-stats/finding-outcomes.jsonl` (`review-finding-outcome.v1`):

1. **Author labels (`kind="label"`):** Record with the command below.

   ```bash
   "$LU_PYTHON" -I -m lu_machinery.review.record_cf_verdict finding-outcome \
     --task-id <id> --pr <N> --finding <F> --label <label> [--evidence <line>]
   ```

   - `fixed` → `confirmed`
   - `wrong`, `invented`, `no_live_trigger` → `refuted`
   - `out_of_scope`, `duplicate` → `dismissed`
   - Any label contested by a later review (`CONTEST <id>: <reason>`, `kind="contest"`) → `contested`
2. **Later-approval diff resolutions (`kind="resolution"`):** When `record_cf_verdict` publishes an `APPROVED` verdict on a new head, it compares each earlier blocking (`CHANGES_REQUESTED`) review's blocking findings (P0–P2 and security findings at any priority) against the local Git diff (`prev_head..approved_head`). A finding whose cited file changed resolves `confirmed`; one whose file remained unchanged resolves `refuted`. The first recorded resolution for a finding is retained across later approvals; these lines never conflict with or overwrite explicit author labels (`kind="label"`) and never enter `real_precision` in `/api/fleet/model-stats`.

### Read back a verdict

```bash
"$LU_PYTHON" -I -m lu_machinery.review.record_cf_verdict show-verdict --task-id <review-task-id> [--pr <N>]
```

Read-only; returns JSON containing verdict metadata, `effort`, `effort_source` (`verdict_marker` or `task_record`), `second_review`, and per-finding `outcome` (`confirmed`, `refuted`, `dismissed`, `contested`, or `pending`) with provenance (`author_label`, `contested_label`, `later_approval_diff`, or `none`). On a `CHANGES_REQUESTED` verdict, a finding carries `would_downgrade: true` when it is a non-security P0–P2 finding whose `origin` is `pre_existing` with `outside_obligation` evidence and which names its `trigger`: review policy §3 rule 3 would make it a follow-up. This is a shadow record for audit (#1942); it does not change which findings block. `record` returns the same ids as `would_downgrade`.

## First-pass approval report

```bash
"$LU_PYTHON" -m lu_machinery.review.first_pass_report --days 30
"$LU_PYTHON" -m lu_machinery.review.first_pass_report --days 30 --by-reviewer --include-write-family
"$LU_PYTHON" -m lu_machinery.review.first_pass_report --days 30 --json
```

Read-only over `batch_state/model-stats/` (`rows.jsonl`, `publications.jsonl`, `finding-outcomes.jsonl`); makes no GitHub calls. Reports overall first-pass approval, per-(task family, risk tier) approval rates with 95% Wilson confidence intervals, blocking-verdict outcome coverage, and ledger coverage (including unjoined publications and unknown-effort PRs).

## Model-stats feed access

`GET /api/fleet/model-stats` (`view=full|page|samples|tokens`) and `/api/fleet/model-stats/planning` answer `200` for headerless local callers and same-origin loopback browser requests. `MonitorBrowserRequestMiddleware` (`lu_machinery/api/main.py` → `lu_machinery.api.runtime_router.browser_request_access_refusal`) intentionally returns `403` when browser headers (`Origin` or `Sec-Fetch-*`) name a cross-site fetch site, mismatched origin, or an unlisted `Host` outside loopback and `LU_MONITOR_ALLOWED_HOSTS`.
