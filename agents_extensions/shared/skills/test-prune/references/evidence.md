# Evidence

All measurements run on CI runners through `test-prune-evidence.yml`. The tools are `prune_pytest_plugin.py`, `prune_evidence.py` and `ci_test_env.sh` in
`agents_extensions/shared/skills/test-prune/scripts/`; `prune_evidence.py --help` documents every subcommand. Take each number from the artifact and cite the
run ID beside it.

## Coverage contexts (redundancy)

The plugin records branch arcs per test. Child processes are measured for attribution only: their arcs are added to the test that started them, but such a test
is never complete evidence. One exception: git runs none of the project's code, so a test whose every start is the **system git binary** is judged on its own
measurements (`git_only_child`). A stand-in script named `git`, or git reached through a symbolic link, does not count. `redundancy.json` gives per node ID:

| Field | Meaning |
| --- | --- |
| `arcs`, `unique_arcs` | branch arcs of measured code this test ran, and those no other test ran |
| `dominated_by` | one passing test whose arcs are a superset (same file preferred), or null |
| `child_processes`, `child_programs`, `measured_processes` | children the test started at any depth, their programs, and how many were measured |
| `git_only_child` | every child is the system git binary and none was measured under it |
| `removable_by_coverage` | dominated, and its dominator is not itself chosen for removal (slowest first) |
| `coverage_evidence` | `measured`, or why it is unknown: `unknown_spawned_child`, `unknown_no_measured_arc`, `unknown_not_passed` |
| `outcome`, `seconds` | from the same run's JUnit |

Coverage nominates and mutation confirms: a coverage-based cut alone loses fault detection.

## Sampled mutation (kills)

`prune_evidence.py mutate` changes one node of the installed package at a time, runs only the tests whose arcs touch the line and records which fail (kill it).
A test that also fails on the restored module is listed in `baseline_failing` and never used as evidence.

- **Fixed sample:** 12 modules x 8 mutants chosen by the seed, on lines that at most 300 tests run. The head reruns exactly the base's mutants, and the score must
  not drop. The set can shift from week to week.
- **Focus mutants:** one on each of the three lines of the deleted test that the fewest other tests cover. One killed only by deleted tests is a **unique
  kill**: that test, or a merged replacement, stays.

A labelled PR runs both sets on the base and on the merge commit, and writes `compare.json` (`sample_dropped`, `lost_kills`, `unique_kills` per deleted test). When
the code under test differs (`ci_test_env.sh` lists the files that may) or tests fail to collect, `meta.json` says `comparable: false` and no after-score is claimed.

## Failure history

`prune_evidence.py history --root <batch_state>/telemetry/junit/<repo>` counts a test that failed in one attempt of a run and passed in a later attempt of the same
run as flaky, and gives median seconds per test. An attempt without staged JUnit is unknown, not green.

## Decision rules

A test enters a PR only when its baseline `outcome` is `passed` (a failed, skipped or unknown one stays, in every category), every item of its category's row holds, it is not protected or excluded, and the PR's evidence run shows no unique kill.

**"Zero unique kills"** means that its row in `compare.json` `focus_tests` has `evidence: measured` and an empty `unique_kills`. Any other value is unknown, never
zero: `unknown_baseline_failing`, `unknown_not_run` (cut by the budget), `unknown_unattributed_kill` (a mutant timed out or left no full report) and
`unknown_no_focus_mutant` (no mutable line under its coverage). That last one is acceptable only for a test with `unknown_no_measured_arc`, under the
prose-pinning, config-echo, structure-pinning or lint-duplicate rows.

A test with `unknown_spawned_child` is never deleted on this evidence. Its children's arcs still count when it dominates another test.

| Category | Required evidence (all) |
| --- | --- |
| subsumed-by-coverage | `removable_by_coverage` true with `coverage_evidence: measured`; zero unique kills |
| duplicate-parametrization | as subsumed, with the dominator in the same file or parametrization; a merged test kills every focus mutant its inputs killed |
| slow-duplicate-integration | as subsumed, the dominator faster; name the unit test that keeps the assertion |
| prose-pinning, config-echo, structure-pinning | the assertion reads text or data, not behaviour (quote it); no code consumer of the pinned text (`git grep`); zero unique kills; the history shows the test edited in lockstep with that text, with no fix commit citing it |
| mock-tautology, library-behaviour | `unique_arcs` 0 in the repository's code, or the asserted value is the fake's own configured return (quote both lines); zero unique kills |
| lint-duplicate | name the CI check (Ruff rule, mypy, schema validation) that fails on the same defect, and show it runs in the gate |
| timing-flaky | at least one flaky run in history or a wall-clock sleep it depends on; zero unique kills. A flaky test with unique kills is fixed (wait on an observable condition), not deleted |
| dead-code | no production caller (`git grep` of the symbol); its owner removes the code in the same PR. Outside a tests-only scope it is a residual |

Never delete on unknown evidence alone, a model's proposal alone, a dominator that is itself being deleted, or a focus mutant that did not run (`not_run_budget`): rerun
with a larger budget or leave the test.

The numbers a PR reports, with their sources, are the table in the [PR template](pr-template.md).
