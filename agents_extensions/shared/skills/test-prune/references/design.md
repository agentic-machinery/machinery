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
- Unknown is never green: tests that start children, cover no measured code or did not pass are
  never "redundant".
- Measure the base and the PR's merge commit with the same mutants; refuse an after-score when
  anything outside the tests and this skill differs.
- One PR per category so a reviewer checks one kind of argument at a time.
- The swarm is input, not gate: on the first machinery run the Haiku batches proposed very
  little (most tests cite an issue, which the protected rule then covered). Measured candidates
  go to the frontier check directly.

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
- Child-process code is not attributed to tests; those tests stay out of coverage evidence.
- The fixed sample is 96 mutants over 12 modules: a drop is meaningful, an unchanged score is not
  proof that nothing was lost elsewhere.
