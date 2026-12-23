---
name: test-prune
description: Remove or merge tests that carry no useful, clear signal, with measured evidence for every deletion. Use for the weekly test-prune run on one repository (the repository is the argument), or when asked to prune, slim or de-duplicate a test suite.
argument-hint: "<fleet repo key, e.g. machinery>"
---

# Test prune

Delete or merge tests that give no useful, clear signal, one category per pull request, and prove for every removed test that the suite still
catches what it caught before. Evidence decides; a model's opinion alone never deletes a test. The design history is in `docs/design/test-prune.md` of
machinery; you do not need it for a run.

## Inputs and limits

- **Argument:** one fleet repository key. The denominator is every tracked test file on its default branch at the start, minus the exclusions
  below. Report the total and the exclusions; never drop them silently.
- **Measurements run on CI runners only**, through the repository's `.github/workflows/test-prune-evidence.yml`. Never run the full suite, its
  coverage or mutation testing on a shared host. A repository without that workflow first gets one, adapted from machinery's, in the run's first PR.
- **Excluded:** everything on the operator keep-list (OpenRouter, OpenCode, Gemma, DeepSeek, open-model-data). Never delete those tests here.
- **[Protected](references/categories.md#protected)** tests stay, unless the PR names a stronger test that kills every mutant the protected one kills.
- **Swarm:** `claude-haiku-5-5`, read-only, about 25 test files per task, at most 8 in parallel, through the dispatcher, never on security-area
  files. `gpt-6.2-sol` or `claude-opus-5-6` checks every proposed batch against the evidence before it enters a PR.
- **Pull requests:** one per category, merges included, each through `full-send`, within the brief's follow-up cap.

## Steps

1. **Census.** Record the base SHA, the test-file and test-function counts (`git grep`), the latest merge-group pytest wall time (CI Gate run IDs) and
   the exclusions. Read last week's residuals.
2. **Measure before** ([evidence](references/evidence.md)). Start the workflow on the base with `workflow_dispatch` where the publisher allows it.
   Otherwise label your own PR `test-prune-evidence`: it measures the PR's base, so a PR that deletes nothing is the discovery run. Download the artifact
   (`gh run download <id> -n test-prune-evidence`) and cite the run ID. Read CI failure history with `prune_evidence.py history` over the staged JUnit
   (`<batch_state>/telemetry/junit/<repo>/`).
3. **Classify** ([categories](references/categories.md)) with the [classifier brief](references/classifier-brief.md). Add the measured candidates of
   step 2 (`removable_by_coverage`, flaky, slowest) to the frontier check. The swarm is one input, not the gate.
4. **Check every proposal against the evidence** (you, or a dispatched Sol or Opus). A test enters a PR only when it has a category, passed the
   baseline run, is neither protected nor excluded, and meets its [decision rule](references/evidence.md#decision-rules). Unknown evidence is never "redundant".
5. **Open one PR per category**, largest measured category first: delete or merge the tests, update the test manifest, fill the
   [PR evidence table](references/pr-template.md) and add the label `test-prune-evidence`. The workflow measures the base and the merge commit, reruns the
   same mutants without the deleted tests and reports unique kills per deleted test.
6. **Gate on the after-numbers.** While the labelled run runs or after it fails, the PR is `UNSTABLE` and the merge guard refuses it, so wait for green on
   the final head. The fixed-sample score must not drop. Every deleted test's row must say `evidence: measured` with zero unique kills; put back or merge
   any other. A head that only restores tests keeps the evidence valid (restoring can only add kills): remove the label before that push and say so in the
   PR. Any other change needs a new run on the final head.
7. **Land with `full-send`.** After the merge, record pytest wall time and test count from its merge-group run.
8. **Report.** Per category: tests deleted and merged, and before and after numbers for merge-group pytest time, test count, flaky reruns and
   fixed-sample mutation score, each with run IDs, PRs and merge SHAs. Residuals for next week, with an owner: unknown-evidence tests, excluded areas,
   categories not reached, mutants not run and proposals rejected, with the reason.

## Stop

Report `BLOCKED <reason>` when the evidence run cannot complete (no report, a failed leg, mutants not comparable), when the after-score drops and the cause
is not one deleted test, or when a step needs a path, workflow or permission outside the brief.
