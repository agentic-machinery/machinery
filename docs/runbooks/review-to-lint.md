# Review-to-lint feedback loop

Turns recurring confirmed review defects into shrink-only static checks (`#3135`, `AC-03`).

## Measured 30-day baseline

From [`docs/research/2026-12-21-lint-plan.md`](../research/2026-12-21-lint-plan.md) (`2026-11-21` to `2026-12-21` UTC):

- **3,819 verdicts across 1,993 PRs** on `machinery` and `learn-ukrainian.github.io`; **1,071 / 1,993 (53.7%)** required two or more review rounds.
- **2,438 extracted public findings**; **6 of 13 defect classes** contain statically catchable patterns.
- Wave 1 targets an estimated **~7–11% of all findings (~10–15% of non-docs, non-UI findings)**. Because ~72–78% are semantic, this loop captures new mechanical classes as soon as they recur.

## Compatibility note

- Existing `batch_state/model-stats/finding-outcomes.jsonl` rows without `finding_class` remain 100% valid and load with `finding_class = None`.
- Releases predating Slice 3 enforce a closed key set on `kind == "label"` rows and reject lines containing `finding_class` as malformed. Pass `--finding-class` only after Slice 3 is live in the active host release.
- Placed workers need the release that adds `finding_class` to `review-finding` on both the worker and the authority.
  An older worker refuses the flag locally. An older authority returns `relay_request_invalid` before recording anything.
  After both upgrades, repeat the original command with its class. The first label fixes the class permanently.
  Calls without the option keep the old request format. Placed coordinator turns (`turn-review-finding`) still refuse the flag.

## Procedure

### Step 1 — Author at fix time

When recording a confirmed finding (`--label fixed`), include an optional canonical defect-class slug matching `^[a-z0-9][a-z0-9_-]{1,63}$`:

```bash
"$LU_PYTHON" -I -m lu_machinery.review.record_cf_verdict finding-outcome \
  --task-id <review-task-id> --pr <N> --finding <F> \
  --label fixed --finding-class <slug>
```

The slug is omitted from the ledger row when `--finding-class` is not supplied. Do not tag verdict-level labels (no `--finding`). A finding keeps its first recorded `finding_class`; repeating the same label with a different or newly added `--finding-class` is refused (`OutcomeConflict`, exit `1`) instead of silently dropping the slug.

### Step 2 — Weekly CTO sweep

Run the read-only recurring-class query over the trailing 30-day window (default `--min-prs 2`):

```bash
"$LU_PYTHON" -m lu_machinery.review.first_pass_report --days 30 --recurring-classes
"$LU_PYTHON" -m lu_machinery.review.first_pass_report --days 30 --recurring-classes --json
```

Only `kind == "label"` rows with `label == "fixed"` and a non-empty `finding_class` count (including contested `fixed` labels, since the CTO reviews each candidate before filing; contested counts are reported separately in `findings_by_disposition`). Multiple findings on the same PR (or across a renamed repository slug with the same identity) count as **1 PR**. Refuted and dismissed labels (`wrong`, `invented`, `no_live_trigger`, `out_of_scope`, `duplicate`) never trigger lint filings.

### Step 3 — 2-PR trigger

When a `finding_class` reaches **`>= 2` distinct PRs**, the CTO does one of:

1. **File a lint issue** (Ruff rule, Semgrep rule, or custom AST lint in `lu_machinery/lint/`), always entering through a shrink-only ratchet against `HEAD`, `HEAD^`, and `origin/main` (never weakening existing rules or mass-reformatting).
2. **Record a non-lintable disposition** in the table below with the reason.

## Canonical slug list and Wave 2 candidates

New slugs must match `^[a-z0-9][a-z0-9_-]{1,63}$`.

| Slug | Pattern / scope | Status |
| --- | --- | --- |
| `naive-datetime` | Naive `datetime.now()`/`fromtimestamp()`/`strptime()` or `date.today()` (Ruff `DTZ`) | Wave 1 (`ruff_ratchet.py`) |
| `blind-except` | `except Exception:` / silent `pass` or `continue` (Ruff `BLE001`, `S110`, `S112`) | Wave 1 (`ruff_ratchet.py`) |
| `unchecked-subprocess` | `subprocess.run()` without `check=` or shell invocation (Ruff `PLW1510`, `S602`, `S604`, `S605`) | Wave 1 (`ruff_ratchet.py`) |
| `prod-assert` | Production `assert` stripped under `-O` (Ruff `S101`) | Wave 1 (`ruff_ratchet.py`) |
| `blocking-async-io` | Blocking I/O or sleep-poll loop inside `async def` (Ruff `ASYNC`) | Wave 1 (`ruff_ratchet.py`) |
| `test-date-bomb` | Hardcoded absolute ISO/calendar date in sliding-window test params (`#3134`) | Wave 1 (`lint_test_dates.py`) |
| `broad-pytest-raises` | Bare `pytest.raises(...)` without `match=` or multi-statement block (`PT011`/`PT012`) | Wave 1 (`ruff_ratchet.py`) |
| `unhashable-membership` | `data.get("k")` tested against a set or dict before its type is checked; a JSON list raises `TypeError` (10 findings in 30 days) | `LU001` (`local_rules.py`, run by `ruff_ratchet.py`) |
| `bool-is-int-isinstance` | `isinstance(x, int)` without excluding `bool` (8 findings / 7 PRs in 30d audit) | Wave 2 candidate |
| `env-leak-in-test` | Transitive `os.environ` mutation leaking across tests (11 PRs + `#3134`) | Wave 2 candidate (runtime pytest autouse guard, not AST) |

### Choosing the next rule

Before building a rule, run it on the file versions the reviewers read and count the hits on the lines they named. Compare that with the hits expected by chance, and with the sites that the last 30 days of new code would have added. Results of 2026-12-23, over 1,334 findings:

| Candidate | Real findings it catches | New sites in 30 days | Decision |
| --- | ---: | ---: | --- |
| `LU001`, `.get("k")` in a set or dict | 7 | 132 | built |
| the same for `data["k"]` | 3 | about 110 more | not built: too many reports per finding |
| JSON depth error (`RecursionError`) not handled beside `ValueError` | 3 | 58 | not built: some callers let it pass on purpose |
| undecodable text not handled beside `OSError` | 1 | 11 | not built: too rare |
| `astimezone` overflow not handled beside `ValueError` | 0 of 4 | 9 | not built: in the real cases the conversion was after the `try` or in a helper function |

The Ruff ratchet runs `lu_machinery/lint/local_rules.py` checks only on production code (`lu_machinery/`). Register each new rule in `LOCAL_RULES` and call its checker explicitly from `_local_rows` in `ruff_ratchet.py`. It then shares the ratchet's baseline, CI step and commit hook.

## Non-lintable dispositions

| Slug | Reason | Reference |
| --- | --- | --- |
| `domain-state-machine` | Requires task-specific invariants and cross-module policy semantics | `2026-12-21-lint-plan.md` §1.2 rank 1 |
| `prose-doc-drift` | Free-text claims drifting from code; use narrow contract tests where feasible | `2026-12-21-lint-plan.md` §1.2 rank 2 |
| `api-contract-mismatch` | Status-code, pagination, and response-shape contracts belong in endpoint tests | `2026-12-21-lint-plan.md` §1.2 rank 11 |
| `path-trust-boundary` | `O_NOFOLLOW` / containment depends on data flow and trust boundaries | `2026-12-21-lint-plan.md` §1.2 rank 13 |
