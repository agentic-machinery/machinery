# Machinery test baseline for #3659

The starting point is [e4384349](https://github.com/agentic-machinery/machinery/commit/e4384349d32f7844f5d1d56d4f518ba011ed29ff).
The history window covers the 30 days ending immediately before 2026-12-26 02:50:14 UTC.

## What counts as a test

The checkout has 824 tracked Python files named `test_*.py` under `tests/`.
The [manifest](../../../tests/machinery_tests.txt) runs 821 directly. It lists
three more as support files that other tests import.

- `tests/orchestration/test_task_lifecycle.py`
- `tests/review/test_model_catalog.py`
- `tests/test_sibling_git.py`

These files contain 15,123 lines matching a Python test definition, including
182 in the three support files. Count executed cases by their collected pytest
node IDs. Parametrization and imports can change that count.

## What the runs measure

[Coverage run 51886530288](https://github.com/agentic-machinery/machinery/actions/runs/51886530288)
instruments the base suite to find overlapping paths and measure which faults
the tests detect. Its timings cannot stand in for ordinary full-suite runs.

For a recent reference, the last three successful merge groups that finished
before the cutoff took [358](https://github.com/agentic-machinery/machinery/actions/runs/51884037255),
[371](https://github.com/agentic-machinery/machinery/actions/runs/51883657747)
and [326](https://github.com/agentic-machinery/machinery/actions/runs/51883437623)
seconds from workflow creation to the last update. The median was 358 seconds.
This measures the entire CI Gate workflow, including waiting and setup.
Sum JUnit case durations separately because parallel cases overlap.

Keep pull requests and merge groups separate. Pull requests select affected
tests while merge groups run the full manifest. A failed workflow alone
cannot identify a flaky test. Missing reports leave the cause unknown.
