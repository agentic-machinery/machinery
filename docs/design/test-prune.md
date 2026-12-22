# Test prune: design and research

Why the [test-prune skill](../../agents_extensions/shared/skills/test-prune/SKILL.md) works as it does. Agents do not need this page to run it.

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
  rule, and zero unique kills, measured on CI ([evidence](../../agents_extensions/shared/skills/test-prune/references/evidence.md)).
- Unknown is never green: tests with an unmeasured child process (other than the system git), no
  measured code or no pass are never "redundant".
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
object per measuring process) give the starts and the measured children per test.

Attribution only (card #2282). Two review lineages (PRs #2258 and #2268, three rounds each) tried to
let a test whose every child was measured count as complete evidence. Each round found more code
that runs outside a coverage snapshot (exit-time and fork callbacks, audit hooks, signal handlers,
argument conversion in native exit and exec calls). The test suite itself installs audit hooks
in workers and many children. The sound rule left 27 of 34,134 child-starting tests complete
(run 47945704510), so the completeness claim and its machinery were removed: every child-starting
test is unknown evidence, and child arcs are attribution.

Git-only children (card #2289). The owner decided that a test whose only child is git runs none
of the project's code, so it is judged on its own measurements (21,594 of 34,135 child-starting
tests started only programs named `git` in run 47954848169). The simplest rule, the recorded
program name, is not enough: the repository's own git shim (`lu_machinery/agent_runtime/shims/git`)
is a shell script that runs the project's Python, and tests put stand-in `git` scripts on PATH. So
the recorder marks a start as git only when the executable it runs is the system git binary (same
device and inode as the `git` a pytest worker finds on its PATH before its first test), from the
paths the start itself tries, each absolute with no symbolic link on it so that the child resolves
it as the parent did (review of PR #2292 found a `/proc/self/fd` path that does not); anything
uncertain is not git. So git reached through a linked directory stays unknown: suites that run
`shutil.which("git", path=os.defpath)` get `/bin/git`, and `/bin` links to `/usr/bin` on the
runners. A child measured under the test (a
Python hook git runs) keeps the test unknown.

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
- Every test that starts a child process other than the system git is unknown evidence: pruning
  cannot reach those tests (34,134 child-starting tests of 54,667 in run 47945704510, before the
  git exception). Child arcs are attribution: they count for dominance, never as complete
  coverage of the test that started them.
- The git exception assumes git runs none of the project's code. Git can start programs (hooks,
  aliases, helpers, filters); a Python one from the test venv is measured and keeps its test
  unknown, but one that runs the project's code in another interpreter, or is ended by a signal
  or outlives its test before it saves, leaves the test judged as git-only. Owner: claude-cto
  (owner decision, card #2289).
- A test that starts the system git through a path with a symbolic link on it (`/bin/git` from
  `os.defpath`) stays unknown, although it runs git: following links soundly needs a resolver
  that refuses the proc file system's per-process links. Owner: claude-cto (follow-up to #2289).
- Attribution misses some child code. These children are not measured:
  - non-Python children (git, bash, node), other interpreters and sandboxes that hide the record
    directory;
  - processes ended by a signal, and processes that outlive their test;
  - a `subprocess` child that runs `preexec_fn`, and code after a child's exit-time save
    (finalizers, audit hooks and signal handlers that run then).

  This can only make a test's arcs smaller, never larger.
- A thread a test leaves running in the worker (pytest_xdist worker) that starts a child during a
  later test credits that start to the later test, as in-process dynamic contexts already do.
- The recorder's file events (the worker's current-test file, spawn records, a child's exit-time
  save) are visible to a program's audit hooks. The suite's own hooks (tests/conftest.py, the
  cursor exec tripwire) guard other paths; run 47945704510 had the same pytest outcomes per shard
  as run 47915492536. Owner: claude-cto.
- A test that uses a process another test started (a session-scoped server, a multiprocessing
  forkserver an earlier test started) is not seen to start a child: that process's work for it
  is attributed to neither test, as before child measurement. The starting test stays unknown
  (its process outlived it). Owner: claude-cto (follow-up to #2254).
- A child placed through a pid: a pid reused within one shard could place an unrelated process,
  which the spawner check (the record's spawner must be the process's parent) rejects in all
  but contrived cases.
- The fixed sample is 96 mutants over 12 modules: a drop is meaningful, an unchanged score is not
  proof that nothing was lost elsewhere.

## Research

What established practice says, and which rule of this skill each source supports.

### Mutation testing measures fault detection

- DeMillo, Lipton and Sayward, "Hints on Test Data Selection: Help for the Practicing
  Programmer", IEEE Computer 11(4), 1978: the mutation idea (competent programmer, coupling
  effect). Basis for "a test that kills no mutant of its target adds no fault detection".
- Jia and Harman, "An Analysis and Survey of the Development of Mutation Testing", IEEE TSE
  37(5), 2011; Papadakis et al., "Mutation Testing Advances: An Analysis and Survey", Advances
  in Computers 112, 2019: operator sets, equivalent mutants, cost reduction by sampling.
  Basis for the small operator set and the seeded sample.
- Just et al., "Are Mutants a Valid Substitute for Real Faults in Software Testing?", FSE 2014:
  mutant detection correlates with real-fault detection, independently of coverage. Basis for
  using kills, not coverage, as the deciding evidence.
- Ammann, Delamaro and Offutt, "Establishing Theoretical Minimal Sets of Mutants", ICST 2014:
  mutant subsumption. Basis for counting a deleted test's kill as lost only when no kept test
  kills the same mutant (unique kills).
- Petrović and Ivanković, "State of Mutation Testing at Google", ICSE-SEIP 2018; Petrović,
  Ivanković, Fraser and Just, "Practical Mutation Testing at Scale: A view from Google", IEEE
  TSE 48(10), 2022: mutation run per change on covered lines only, few mutants per line, results
  read by people in review. Basis for running only the tests that cover a mutant's line and for
  a per-PR focus sample.

### Coverage is not enough

- Inozemtseva and Holmes, "Coverage Is Not Strongly Correlated with Test Suite
  Effectiveness", ICSE 2014: once suite size is controlled, coverage predicts fault detection
  poorly. Coverage nominates; it never decides alone.
- Rothermel, Harrold, Ostrin and Hong, "An Empirical Study of the Effects of Minimization on the
  Fault Detection Capabilities of Test Suites", ICSM 1998: coverage-preserving minimization can
  lose much fault detection. Basis for the mutation gate on every coverage-based removal.
- Shi, Gyori, Gligoric, Zaytsev and Marinov, "Balancing Trade-Offs in Test-Suite Reduction",
  FSE 2014; Yoo and Harman, "Regression Testing Minimization, Selection and Prioritization: A
  Survey", STVR 22(2), 2012: reduction by one criterion loses detection that a second criterion
  (mutants) keeps. Basis for requiring both dominance and zero unique kills.
- Ivanković, Petrović, Just and Fraser, "Code Coverage at Google", ESEC/FSE 2019: per-change
  coverage is useful as a signal for reviewers, not as a target. Basis for reporting coverage
  without a coverage gate.
- coverage.py documentation, "Measurement contexts" (dynamic contexts per test, static contexts
  per process) and the `[run] core` setting: the recording method of `prune_pytest_plugin.py`.
- coverage.py documentation, "Measuring subprocesses" (a `.pth` file starts measurement in every
  Python process; `[run] patch = subprocess, fork, _exit, execv`): the start-up and exit points of
  the child hook. pytest-xdist runs each worker as its own process, so the worker that started a
  child is found through the child's parent chain.

### Test smells

- van Deursen, Moonen, van den Bergh and Kok, "Refactoring Test Code", XP 2001; Meszaros,
  "xUnit Test Patterns: Refactoring Test Code", Addison-Wesley 2007; Garousi and Küçük, "Smells in
  software test code: A survey of knowledge in industry and academia", JSS 138, 2018: the
  catalogue behind the categories (assertion roulette, eager and duplicated tests, fragile and
  over-specified tests, mystery guest).
- Google Testing Blog, "Change-Detector Tests Considered Harmful" (2015): tests that restate the
  implementation fail on every intended change and catch nothing. Basis for prose-pinning,
  config-echo and structure-pinning.
- Winters, Manshreck and Wright, "Software Engineering at Google", O'Reilly 2020, chapters 12
  ("Unit Testing": test behaviour through public APIs, avoid brittle tests) and 13 ("Test
  Doubles": prefer real implementations and state over interaction checks). Basis for
  mock-tautology and library-behaviour.

### Flaky tests

- Luo, Hariri, Eloussi and Marinov, "An Empirical Analysis of Flaky Tests", FSE 2014: async
  waits, concurrency and test order dominate root causes. Basis for the timing-flaky category
  and for fixing, not deleting, a flaky test that still has unique kills.
- Micco, "Flaky Tests at Google and How We Mitigate Them", Google Testing Blog, 2016: flaky
  results cost trust and engineer time. Basis for counting fail-then-pass runs as evidence.
