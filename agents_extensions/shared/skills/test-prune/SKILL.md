---
name: test-prune
description: Remove or merge tests that carry no useful, clear signal, with measured evidence for every deletion. Use for the weekly test-prune run on one repository (the repository is the argument), or when asked to prune, slim or de-duplicate a test suite.
argument-hint: "<fleet repo key, e.g. machinery>"
---

# Test prune

Delete or merge tests that give no useful, clear signal, one category per pull request, and
prove for every removed test that the suite still catches what it caught before. Evidence
decides; models sort and explain. A model's opinion alone never deletes a test.

Design note, decisions and what was ruled out: [design](references/design.md). Sources for
each rule: [research](references/research.md).

## Inputs and limits

- **Argument:** one fleet repository key. The run covers every tracked test file on its
  default branch at the start (the denominator), minus the exclusions below, which are
  reported, never silently dropped.
- **Where measurements run:** CI runners only, through the repository's
  `test-prune-evidence.yml` workflow (machinery: `.github/workflows/test-prune-evidence.yml`).
  Never run the full suite, coverage of it or mutation testing on a shared host (rules core,
  unconditional invariants). A repository without that workflow first gets one, copied from
  machinery's and adapted to its test environment, in the run's first pull request.
- **Excluded from this skill entirely:** anything on the operator keep-list (OpenRouter,
  OpenCode, Gemma, DeepSeek, open-model-data). Their tests may leave a selection only with a
  reason, never be deleted here.
- **Protected** (never deleted unless the PR names a stronger test that replaces it and the
  evidence shows that test kills every mutant the protected one kills): security guards (hooks,
  admission, credentials, sandbox, launchers, write boundary, redaction), tests tied to a real
  bug (an issue, autopsy or fix commit that names the defect the test reproduces; a bare `#N`
  reference to a feature issue is not a bug link), data-integrity tests (stores, ledgers,
  migrations, atomic writes, locks), Ukrainian-correctness tests, and contract tests between
  systems (schemas, exit codes or file formats another component reads).
- **Swarm limits:** classification by `claude-haiku-5-5`, read-only, about 25 test files per
  task, at most 8 in parallel, through the dispatcher; Haiku never receives security-area files.
  Every proposed batch is checked by `gpt-6.2-sol` or `claude-opus-5-5` against the evidence
  before it enters a PR.
- **Pull requests:** one per category (merges included), each through `full-send`; the brief's
  follow-up cap bounds how many.

## Steps

1. **Orient and census.** Record the base SHA, the test-file and test-function counts (`git
   grep`), the latest merge-group pytest wall time (the CI Gate run ids) and the exclusions
   (keep-list files, security-area files kept for a frontier seat). Read last week's residuals.
2. **Measure before** ([evidence](references/evidence.md)). Start the evidence workflow on the
   base: `workflow_dispatch` where the publisher allows it, otherwise label your own pull request
   `test-prune-evidence` (it measures the PR's base; a PR that deletes nothing gives the
   discovery run). Download the `test-prune-evidence` artifact (`gh run download <id> -n
   test-prune-evidence`) and cite the run id. Read CI failure history with `prune_evidence.py
   history` over the staged JUnit (`<batch_state>/telemetry/junit/<repo>/`).
3. **Classify** ([categories](references/categories.md)). Dispatch the Haiku batches with the
   [classifier brief](references/classifier-brief.md). Add the measured candidates from step 2
   (`removable_by_coverage`, flaky, slowest) to the frontier check; the swarm is one input, not
   the gate.
4. **Check every proposal against evidence** (frontier seat, you or a dispatched Sol/Opus): a
   test goes into a PR only when it has a category, is not protected or excluded, and meets the
   evidence rule for its category in [evidence](references/evidence.md#decision-rules). Unknown
   evidence is never "redundant" and never "zero unique kills": a test with an unmeasured
   child process (`unknown_unmeasured_child`) or that did not pass stays; a test that runs no measured code can leave only on the
   prose, config, structure or lint rows.
5. **Open one PR per category**, largest measured category first. Delete or merge the tests,
   update the test manifest, and fill the [PR evidence table](references/pr-template.md). Add the
   `test-prune-evidence` label: the workflow measures base and the PR's merge commit, reruns the
   same mutants without the deleted tests, and reports unique kills per deleted test.
6. **Gate on the after-numbers.** The labelled run is a check on the PR head: while it runs
   or after it fails, GitHub reports the PR `UNSTABLE` and the publisher's merge guard refuses
   to land it, so wait for the run to finish green on the final head. The fixed-sample mutation
   score must not drop; every deleted test must have zero unique kills, or be kept, or be merged
   into a test that kills them, and its row must say `evidence: measured`. Put back every test
   with a unique kill or unknown evidence. A head that only restores deleted tests keeps the
   measured evidence valid for the remaining deletions (restoring a test can only add kills):
   remove the label before that push, so no new multi-hour run blocks landing, and say so in the
   PR. Any other change (a merged test, an edit) needs a new run on the final head.
7. **Land with `full-send`**: review-loop at the resolver's pick, green CI Gate, merge queue,
   `MERGED`, closeout. After merge, record the merge-group pytest wall time and test count from
   that merge-group run.
8. **Report and hand on.** Per category: tests deleted and merged, before/after numbers with run
   ids, PRs and merge SHAs. Residuals for next week: unknown-evidence tests, excluded areas,
   categories not reached, mutants not run within the budget, and proposals rejected with reason.

## Stop

Stop and report `BLOCKED <reason>` when the evidence run cannot complete (no report, a leg
failed, mutants not comparable), when the after-score drops and the cause is not one deleted
test, or when a step needs a path, workflow or permission outside the brief.

## Report

Lead with the outcome: tests removed and merged per category, the before/after merge-group
pytest time, test count, flaky reruns and fixed-sample mutation score, each with run ids; PRs and
merge SHAs; the residual list with its owner.
