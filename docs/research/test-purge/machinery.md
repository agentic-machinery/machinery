# Machinery test baseline

The [CI Gate run on the starting revision](https://github.com/agentic-machinery/machinery/actions/runs/51901847239)
took **355 seconds**. Its 24 parallel pytest steps spanned **257 seconds** from
the first start to the last finish. Together they used 3,920 runner-seconds.
Shard 15 finished last, spending 219 seconds in pytest. The difference between
runner time and elapsed time matters when choosing which tests to speed up.

## CI Gate history

The window covers 30 days starting at 05:25:05 UTC on 26 November 2026.
The table counts workflow runs by creation time. Each run contributes its
latest observed conclusion. Durations use successful runs only and include
queue time, measured from creation to the last update.

| Event | Runs | Successful | Failed | Cancelled | In progress | Median | 90th percentile |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Pull request | 3,361 | 2,715 | 420 | 223 | 3 | 292 s | 488 s |
| Merge group | 1,430 | 1,285 | 133 | 12 | 0 | 831 s | 1,015 s |

To reproduce the count, use `gh run list --workflow ci-gate.yml` for each event
with `--created` in consecutive UTC windows, `--limit 1000` and
`--json databaseId,attempt,createdAt,updatedAt,conclusion`. Split any window
that reaches the limit. Check IDs for duplicates and use inclusive percentiles
rounded to seconds. Conclusions can change after the snapshot. Five successful
pull request runs had a second attempt. A failed gate or a successful retry
alone cannot establish that a test was flaky.

## What the suite covers

At [the starting revision](https://github.com/agentic-machinery/machinery/tree/e550773dd5ed5d97d34be0f944c51e6608a0fc9c),
826 tracked Python files under `tests/` match `test_*.py` or `*_test.py`.
The [manifest](../../../tests/machinery_tests.txt) runs 823 and lists three
as support files. Four additional entries in the held section describe
unported files. The run files contain 14,994 lines matching
`^[[:space:]]*(async )?def test_[a-zA-Z0-9_]+\(` with `git grep -E`.
Parametrization and generated tests make the collected case count different.

A conservative first pass reserves all 116 run files mentioning OpenRouter,
OpenCode, Gemma, DeepSeek or open-model-data, including spelling variants
with underscores. This leaves 707 files for further review. Protected
behaviour and confirmed regression tests still take precedence in those files.

## Earlier measurements

[Evidence run 51886530288](https://github.com/agentic-machinery/machinery/actions/runs/51886530288)
reported 62,874 cases and 63 of 96 sampled mutations caught. The coverage
screen nominated 20,406 cases accounting for 1,910.6 of 19,858.9 instrumented
seconds. That run used a different revision. A comparison with the starting
revision shows 26 changed paths under `tests/`. These figures guide the
investigation only. No deletion or projected saving follows from them.
