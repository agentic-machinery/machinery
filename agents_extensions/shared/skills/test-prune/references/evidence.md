# Evidence

All measurements run on CI runners through `test-prune-evidence.yml`. The tools are in
`agents_extensions/shared/skills/test-prune/scripts/` (in a machinery checkout, and packaged
with lu_machinery): `prune_pytest_plugin.py`, `prune_evidence.py` and `ci_test_env.sh`.
`prune_evidence.py --help` documents every subcommand. Read a report's numbers from the
artifact, never from memory, and cite the workflow run id beside each.

## The three measurements

### Coverage contexts (redundancy)

The plugin starts coverage.py in every pytest process with branch measurement and the C
tracer, and switches the dynamic context to each test's node id (coverage.py "measurement
contexts"). The sys.monitoring core cannot be used: it disables each event after its first
hit, so a later test that runs the same line records nothing.

Child processes are measured too, for attribution only. The coverage shards write a `.pth` file
into the test venv (coverage.py's documented way to start measurement in subprocesses), so every
Python process of that venv calls the plugin's `child_startup` at start, `python -I` and `env -i`
included. Tests scrub their children's environment, so the test is found without one: the worker
writes its current node id and, per child it starts, a spawn record keyed by the child's pid; the
new process walks its pid and ancestors through `/proc` to the first spawn record (whose spawner
must be that process's parent) or worker file. It records under that node id as a static context,
and saves at `atexit` (registered before the program's code, so the program's handlers run
first), `os._exit` and before an `exec`, only while its worker still runs that test (a process
that outlives its test, such as a multiprocessing forkserver or a server, would credit it with
later tests' work). A process made by `os.fork` starts its own measurement in an
`os.register_at_fork` callback, as coverage's `patch = fork` does; a `subprocess` child that runs
`preexec_fn` is left alone. The hook changes nothing the program can observe beyond the
measurement itself: it installs no signal handler (code under test checks its signal
dispositions), never writes to the child's output, and leaves alone a process that measures
itself with coverage.py.

Every measuring process (worker or child) also records the children it started
(`_posixsubprocess.fork_exec`, `os.fork`/`forkpty`, `posix_spawn`, `os.system`, `os.execv`/`execve`)
with the program's name, read only from exact `str`, `bytes` or standard `pathlib` values. A child's
arcs are added to the test that started it, but the test is not complete evidence: code can run
outside any coverage snapshot (a non-Python program, exit-time handlers, audit hooks, signal
handlers, a process ended before it saved), and review found no closed list of such cases (card
#2254, PRs #2258 and #2268). Every test that starts a child, or has a child's arcs, is
`unknown_spawned_child`, with one exception (owner decision, card #2289): git runs none of the
project's code. Each start also records whether the executable it runs is the system git binary:
the `git` a pytest worker finds on the run's PATH before its first test, matched by device and
inode, so a stand-in script named `git` (the repository's own git shim, a test's fake) never
counts. The path must resolve the same way in the child: absolute, with no symbolic link on it (a
link can lead through `/proc/self` or `/dev/fd`), and the start must not run `preexec_fn` or
change its user or groups. A test whose every start is the system git, with no child process measured under it (a
Python hook git runs would be one), is judged on its own measurements like a test that starts no
child (`git_only_child`).

`redundancy.json` gives, per node id:

| Field | Meaning |
| --- | --- |
| `arcs` | branch arcs of measured code this test ran |
| `unique_arcs` | arcs no other test ran |
| `dominated_by` | one passing test whose arcs are a superset (same file preferred), or null |
| `child_processes`, `child_programs` | children the test started (any depth) and their programs |
| `measured_processes` | child processes measured under the test (descendants of unmeasured programs included) |
| `git_only_child` | every child the test started is the system git binary and none was measured under it: judged on its own measurements |
| `removable_by_coverage` | dominated, and its dominator is not itself chosen for removal (slowest first) |
| `coverage_evidence` | `measured`, or why it is unknown: `unknown_spawned_child`, `unknown_no_measured_arc`, `unknown_not_passed` |
| `outcome`, `seconds` | from the same run's JUnit |

The summary gives the child-process denominator, the git-only share and the attributed share:
`child_starting` (tests that started a child), `child_git_only` (whose only children are the
system git; every other child-starting test is unknown evidence), `child_attributed` (with at
least one measured child process) and the programs children run, by start count
(`child_programs`; a stand-in named `git` counts under `git` there too).

Coverage alone never justifies a deletion: coverage-based minimization loses fault-detection
power ([research](research.md#coverage-is-not-enough)). It nominates; mutation confirms.

### Sampled mutation (kills)

`prune_evidence.py mutate` makes single-node mutants (comparison and boolean operator swaps,
removed `not`, arithmetic swaps, constant changes, negated conditions, `return None`) of the
installed package, one at a time, runs only the tests whose arcs touch the mutated line, and
records which tests fail (kill it). The original bytes are written back after each mutant and
checked by SHA-256; bytecode for the module is removed both ways. Every test that fails a
mutant is rerun on the restored module; one that fails there too is not a killer and is listed in
`baseline_failing` (never used as evidence afterwards). A confirmation run that does not report is
an unattributed kill.

Two mutant sets:

- **Fixed sample**: 12 modules x 8 mutants. Modules are ranked by the seed (`test-prune-v1`);
  within a module the seed picks among mutants on lines that at most `--max-coverers` (300) tests
  run at the base, uncovered lines included. The head reruns exactly the base's mutants
  (`mutate --reuse`), so a pull request is measured on one fixed set; across weekly runs the set
  can shift when tests move a line across the threshold. Its score must not drop.
- **Focus mutants**: one mutant on each of the three lines the deleted test covers that the
  fewest other tests cover (ties broken by the seed). A unique kill can only happen where few
  other tests run, and those mutants are cheap to run; a line run by thousands of tests would
  time out unattributed. A focus mutant killed only by deleted tests is a **unique kill**: that
  test (or a merged replacement) stays.

On a labelled pull request the workflow runs both sets on the base, then the same mutants
against the merge commit's tests (`mutate --reuse`, deleted tests excluded, new tests in the
same files added) and writes `compare.json` (`sample_dropped`, `lost_kills`, per deleted test
`unique_kills`). If anything outside `tests/` and the skill's own files differs between base
and merge commit, `meta.json` says `comparable: false` and no after-score is claimed.

mutmut and cosmic-ray were not used: see [design](design.md#simplest-solution-first).

### Failure history (flakiness and duration)

`prune_evidence.py history --root <batch_state>/telemetry/junit/<repo>` reads the JUnit the
telemetry stages per CI run attempt (`<run_id>/<run_attempt>/*.xml`). A test that failed in one
attempt of a run and passed in a later attempt of the same run counts as a flaky run. It also
gives median seconds per test. An attempt without staged JUnit is unknown, not green.

## Decision rules

A test enters a pull request only when every line of its category's row holds, it is not
protected or excluded, and the PR's evidence run shows it has no unique kill.

"Zero unique kills" means the test's row in `compare.json` `focus_tests` has `evidence:
measured` and an empty `unique_kills`. Any other `evidence` value is unknown, never zero:
`unknown_baseline_failing` (it also failed on the restored module), `unknown_not_run` (a focus mutant
was cut by the budget), `unknown_unattributed_kill` (a focus mutant timed out, left no report or
a partial one, so the killer is not known) and `unknown_no_focus_mutant` (no mutable line under its coverage).
`unknown_no_focus_mutant` is acceptable only for a test whose redundancy row says
`unknown_no_measured_arc` (it runs no measured code and starts no child, or only the system
git: `git_only_child`) under the prose-pinning, config-echo, structure-pinning or lint-duplicate
rows. A test that starts a child process other than the system git (`unknown_spawned_child`) is
never deleted on this evidence: coverage cannot see everything it checks. Its children's arcs still count for dominance (a test they make a superset of another
really runs those arcs), and the mutant run reaches the children because they import the mutated
installed package.

| Category | Required evidence (all) |
| --- | --- |
| subsumed-by-coverage | `removable_by_coverage` true with `coverage_evidence: measured`; zero unique kills |
| duplicate-parametrization | as subsumed, with the dominator in the same file or parametrization; for a merge, the merged test kills every focus mutant the inputs killed |
| slow-duplicate-integration | as subsumed, the dominator faster; name the unit test that keeps the assertion |
| prose-pinning, config-echo, structure-pinning | the assertion reads text or data, not behaviour (quote it); no code consumer of the pinned text (`git grep`); zero unique kills; the change history shows the test edited in lockstep with the text it pins, with no fix commit citing it |
| mock-tautology, library-behaviour | `unique_arcs` 0 in the repository's code, or the asserted value is the fake's own configured return (quote both lines); zero unique kills |
| lint-duplicate | name the CI check (Ruff rule, mypy, schema validation) that fails on the same defect, and show it runs in the gate |
| timing-flaky | at least one flaky run in history or a wall-clock sleep it depends on; zero unique kills. A flaky test with unique kills is fixed (synchronize on an observable condition), not deleted |
| dead-code | no production caller (`git grep` of the symbol); the code is removed in the same PR by its owner. Out of a tests-only scope it is a residual |

Never delete on: unknown evidence alone, a model's proposal alone, a coverage dominator that is
itself being deleted, or a focus mutant not run within the budget (`not_run_budget`): rerun
with a larger budget or leave the test.

## Numbers each PR reports

- test count before/after (collected node ids, `meta.json` `base_tests` and the deletion count);
- merge-group pytest wall time: before, the median of the last three merge-group CI Gate runs on
  the base branch; after, the PR's own merge-group run;
- flaky reruns: `history` flaky count over the same window before; after, the next week's run;
- fixed-sample mutation score before/after from `compare.json`, which must not drop.
