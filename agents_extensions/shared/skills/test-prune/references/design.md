# Design note

Card agentic-machinery/machinery#2240; operator order 2026-12-07 (weekly, every repository,
machinery first; merging allowed; no deletion without evidence).

## Simplest solution first

The simplest design is existing tools only: pytest-cov with `--cov-context=test` for coverage
contexts and mutmut for mutants, read by hand. What was kept and what was ruled out:

- **Coverage contexts: kept, without pytest-cov.** coverage.py records per-test contexts; a
  pytest plugin of about 100 lines switches the context per test and also records which tests
  start child processes, which pytest-cov does not. No tool computes per-test unique arcs or a
  dominating test, so `prune_evidence.py redundancy` reads coverage's documented SQLite schema.
- **Mutation tool: mutmut and cosmic-ray ruled out.** machinery's CI
  tests the installed wheel: `tests.yml` deletes the checkout's `lu_machinery` before pytest and
  test children run `python -I`. mutmut 3 instruments a `mutants/` copy and only reaches code
  imported from it; cosmic-ray reports one verdict per mutant, not which test killed it, and
  neither is in `uv.lock` (adding one widens the change beyond the card). The replacement is a
  standard-library AST mutator that rewrites one span of the installed module, runs the covering
  tests, and restores the bytes, checked by SHA-256.
- **Trigger: label as well as workflow_dispatch.** The publisher's `workflow-run` verb starts
  only workflows on its allowlist (`lu_machinery/publish/github.py` `WORKFLOWS`), so an agent
  cannot dispatch a new workflow. The workflow keeps `workflow_dispatch` and also runs on a pull
  request labelled `test-prune-evidence`. It is never a required check (ci-gate.yml is
  machinery's only gate) and adds 15 jobs to the runner-slot inventory only while labelled.
  Owner follow-up: add the workflow to the publisher allowlist.

## Decisions

- Evidence decides, models sort and explain: a deletion needs coverage dominance or a category
  rule, and zero unique kills, measured on CI (`evidence.md`).
- Unknown is never green: tests with an unmeasured child process, no measured code or no pass are
  never "redundant".
- Measure the base and the PR's merge commit with the same mutants; refuse an after-score when
  anything outside the tests and this skill differs.
- One PR per category so a reviewer checks one kind of argument at a time.
- The swarm is input, not gate: on the first machinery run the Haiku batches proposed very
  little (most tests cite an issue, which the protected rule then covered). Measured candidates
  go to the frontier check directly.

## Child-process coverage (card #2254)

The simplest option is coverage.py's own subprocess support (`[run] patch = subprocess`, which
passes its configuration to children in `COVERAGE_PROCESS_CONFIG` and starts them from its
`.pth` file), with the worker updating that variable per test. It fails here: the tests and the
code they run start children with `env -i` or an explicit `env=` (231 test files pass `env=`),
so the variable never reaches most children, and it gives no way to tell a measured child from
a missed one. The design keeps coverage.py's `.pth` start-up and static contexts, and replaces
only the environment hand-off: spawn records and the worker's current node id in a directory
named in the `.pth` line, found through the process's parent chain. One file
(`prune_pytest_plugin.py`) holds the plugin and the child hook; the process records (one JSON
object per measuring process) let `redundancy` check every child start against a measurement.

## Charter rules touched

1 settings not constants (seed, sample size, budgets are flags with documented defaults);
2 tests own their data (the evidence run uses tests.yml's isolated environment);
4 runs on a clean machine (CI runners only, dependencies from `uv.lock`);
5 a failing test is blocking evidence (failed tests are excluded from attribution, never
counted as kills or as covered);
6 delete before adding (no new dependency; the skill exists to delete);
7 fail closed and say why (every refusal is a typed `error:` with the reason).

## Known limits

- Mutants per deleted test are sampled (three by default, on its least-covered lines): a unique
  kill on an unsampled line is possible. Dominance by a kept test bounds the risk for coverage candidates; category deletions
  without dominance carry it and say so in the PR.
- Child processes are attributed only when every one is a measured Python process of the test
  venv, matched by pid, program image and argv, and every image placed under the test finished.
  Non-Python children (git, bash, node), other interpreters, `#!/usr/bin/env` scripts, sandboxes
  that hide the record directory, processes ended by a signal and processes that outlive their
  test keep their tests unknown; the report names the programs.
- An image the hook never runs in cannot leave a started record. A Python image outside the test
  venv that shares its binary (the base interpreter the venv links to) is unmeasured, and if it
  re-executes the venv interpreter with the very same argv under a changed `PATH` or working
  directory (so the new image finds the venv), the new image answers the start. Telling the two
  apart would need the kernel's exec path of each image (`AT_EXECFN`); no test in the denominator
  is known to do this. Owner: claude-cto.
- The records are the evidence: a started record that cannot be written (a full disk) leaves the
  image unmeasured and unrecorded, and only a following same-identity image whose own data and
  records were then written could answer for it.
- A thread a test leaves running in the worker (pytest_xdist worker) that starts a child during a
  later test credits that start to the later test, as in-process dynamic contexts already do.
- As with coverage.py itself, some code is not measured. Owner: claude-cto.
  - Code that runs after the at-exit save while the interpreter finalizes, such as object
    finalizers (`readonly_sqlite`'s `__del__`) and module teardown.
  - A Python signal handler that runs between the save and the exit or exec.
  - Code in threads started with `_thread` directly, which are never traced.
  - Code run while a program has replaced the trace function (`sys.settrace`), or in a
    subinterpreter.
- A start made through a primitive the hook does not wrap (a `ctypes` call into libc) is not
  recorded; a Python child it starts is still measured.
- The pytest workers' audit hooks (tests/conftest.py installs them in every worker) see the
  worker's recorder file events: its current-test file and spawn records. These are evidence-run
  files outside the paths those hooks guard; run 47915492536 had no test fail that passed in the
  first run. A worker with such a hook does not restart its fork children (they stay unknown).
  Owner: claude-cto.
- A test that uses a process another test started (a session-scoped server, a multiprocessing
  forkserver an earlier test started) is not seen to start a child: that process's work for it
  is attributed to neither test, as before child measurement. The starting test stays unknown
  (its process outlived it). Owner: claude-cto (follow-up to #2254).
- A child placed through a pid: a pid reused within one shard could place an unrelated process,
  which the spawner check (the record's spawner must be the process's parent) rejects in all
  but contrived cases.
- The fixed sample is 96 mutants over 12 modules: a drop is meaningful, an unchanged score is not
  proof that nothing was lost elsewhere.
