# Page truth test set (card #14750 AC-07)

Self-contained truth set with independently worked-out answers for the three parts
that govern page versions, page history, and the check before publication:

1. **Versions**: `lu_machinery.api.page_life._page_versions` and `_release`, plus
   `scripts/review/page_versions.py` in the lesson repository when a product checkout
   is supplied via `PAGE_TRUTH_PRODUCT_ROOT`.
2. **Page history**: `lu_machinery.api.page_life.collect_page_life_snapshot` and
   `lu_machinery.api.page_history`.
3. **Check before publication**: `lu_machinery.ops.page_proof.prove` and
   `publication`.

## Files

- `public_pages.json`: All 57 public pages (41 lives, 15 history lessons, 1 new A1
  lesson) audited directly from raw records in `learn-ukrainian/learn-ukrainian.github.io`
  (commit recorded in `source_commit`), not copied from `page_life`, `page_proof`, or
  `page_versions`. All 56 public lives and history lessons lack `teacher_read`,
  `teacher_repairs`, `teacher_reread`, and `final_read` (plus `source_check` on 19
  pages). `a1/lesson-01` has `sources` through `teacher_read` (including `sound`) and
  an `owner_read` receipt in the repo, but lacks proven `ukrainian_check`,
  `teacher_repairs`, `teacher_reread`, `final_read`, and `publish` (with `owner_read`
  blocked by missing `final_read`). Every one of the 57 pages therefore has true
  version `0.9`, `release_ready: false`, and new/changed publication refused until
  all steps are proven.
- `good_synthetic.json`: 9 clean synthetic cases covering fully-proven `1.0` releases
  (A1, bio with and without optional `live_check`, hist with and without optional
  `live_check`), a `1.1` correction, a `2.0` new text, a valid switch-back to a
  formerly public `1.0` edition, and a valid pre-cutoff `0.9` page.
- `broken_cases.json`: 62 broken cases across all 14 fault categories required by AC-02:
  missing step, proof of another page, text changed after reading, invented reviewer,
  impossible time, reading of 0 sentences, wrong version, 1.0 without proof, hidden
  page brought back with old approval, damaged or cut record, unknown field, record
  from the future, two faults at once, and switch back to a version that was never
  public.

## Running

CI (on changes to `page_life.py`, `page_history.py`, or `page_proof.py`):

```bash
.venv/bin/python -m pytest tests/ops/test_page_truth.py -v
```

Nightly strict check (ignores `xfail` pins and fails if any case is answered wrongly
by any of the three parts, including `scripts/review/page_versions.py`):

```bash
PAGE_TRUTH_PRODUCT_ROOT=../learn-ukrainian .venv/bin/python -m pytest tests/ops/test_page_truth.py --runxfail -v
```
