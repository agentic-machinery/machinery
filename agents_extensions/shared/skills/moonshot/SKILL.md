---
name: moonshot
description: Pursue a bold, measurable goal for code (delete unused code, make a workload ten times faster), an IT lesson or a Ukrainian lesson. Use when a coordinator asks for a moonshot with a bounded target and evidence.
argument-hint: "<code|it-lesson|uk-lesson> <goal> <target> <success number> <must-not-touch> <budget>"
---

# Moonshot

## First launch: return the needs list and stop

Inspect the target read-only and return this list on every first launch, even if the brief already answers it. The coordinator resolves it and
relaunches; only then start baselines, experiments, edits or dispatches.

| Input | What the coordinator resolves |
| --- | --- |
| Goal | the observable change users or learners should notice |
| Target | repository or module, baseline revision, owned paths, accountable owner |
| Success number | metric, unit, threshold, denominator, protected outcomes and independent held-out proof; which samples count, and how failures, ties and missing results count. Held-out cases stay with the evaluator |
| Must-not-touch | protected paths, behaviour, data and gates, plus the domain safeguards below |
| Budget | caps on wall time, paid or model use, compute, review rounds and PRs; stop conditions, access, eligible seats and evidence tools |

## After the relaunch

1. **Freeze** the resolved brief and its SHA-256, with non-goals, roles, stop and residual policy and completion terms. Measure the baseline on the
   pinned revision and keep commands, inputs and raw evidence. No valid baseline or no eligible reviewer: stop and name what is missing.
2. **Rank ideas** by expected gain, evidence, cost and risk, the simplest credible one included. For each, write the hypothesis, the first test that
   could disprove it and how to undo it. New designs need the normal approval.
3. **One idea at a time, one idea per PR**, with before and after results and exact revisions. An idea that needs several ordered PRs has a verifiable
   outcome for each. Use dispatch worktrees, [review-loop](../review-loop/SKILL.md), and [full-send](../full-send/SKILL.md) or
   [full-stop](../full-stop/SKILL.md) as briefed. Measure again when an input changes. Stop on a breached safeguard or a spent budget. A
   candidate with a failed or missing gate is unverified and does not land.
4. **Report** met, missed or not measurable: baseline, candidate, delta and denominator, the held-out result, revisions, evidence links, budget
   spent, ideas rejected or untried, and each gap with its owner and next dependency. Keep landed work, verified improvement and an unmet goal apart.

Authors and judges follow rules core P2 and the live catalog. A judge or reviewer is outside the families that wrote the compared versions; record model, family
and harness. No qualified independent route is an evidence gap to report.

## Code

- **Delete unused code:** count net maintained source lines against the frozen target, with generated and vendored exclusions set before measuring.
  Moving code across a path or generating the same code earns nothing.
- **Ten times faster:** name the user-visible operation, workload and statistic. Report baseline time divided by candidate time with the raw values, spread,
  error counts and proof of equal output.
- **Protect** the operator's keep-list, public contracts, supported callers, stored data, security controls, required tests and gates. A change to one needs its
  owner's approval before the run.
- **Proof of a deletion:** a census of callers and entry points in source, configuration, docs, tests, dynamic loading, external consumers and old data, with
  usage records or a bounded probe and its coverage. An empty search or unknown telemetry leaves usage unresolved. Show the surviving behaviour through its normal
  entry point with held-out inputs.
- **Proof of speed:** the [benchmark checklist](../benchmark-checklist/SKILL.md) on one permitted machine, plus a held-out workload. No comparable machine or
  workload: inconclusive.
- **Tests** are deleted or merged only under the [test-prune evidence rules](../test-prune/references/evidence.md). The full suite runs in CI. Resolve
  the reviewer at the `code` or `infra` profile and the target's risk.

## IT lesson

- **Goal:** freeze audience, outcomes, comparison pairs, rubric and threshold, such as four wins in five held-out pairs on "the page teaches a learner to
  diagnose an unfamiliar failure". Ties and indeterminate pairs count in the denominator, never as wins. A claim of learner improvement needs learner
  evidence with the same task and scoring.
- **Protect** prerequisites, supported versions, command behaviour, lab access and cleanup, accessibility, accepted routes, the source allowlist and author-verifier
  separation. Run the examples on the pinned versions.
- **Compare blind:** neutral labels, the same rubric and learner prompt, and authorship, revision identity and which version is new kept from the judge. Each
  preference or tie cites evidence from both texts. Swap the order in an isolated judgment ([position bias, §3.3](https://arxiv.org/abs/2306.05685)); an
  order-dependent result is indeterminate. Report wins, losses, ties and indeterminate pairs separately.
- **KubeDojo source acceptance** follows its own documents at the target revision:
  [page completion](https://github.com/kube-dojo/kube-dojo.github.io/blob/main/docs/content-upgrade/execution-plan.md#bounded-execution-and-acceptance-loop),
  [acceptance contract](https://github.com/kube-dojo/kube-dojo.github.io/blob/main/docs/content-upgrade/evidence-and-acceptance.md) and
  [source receipts](https://github.com/kube-dojo/kube-dojo.github.io/blob/main/docs/content-upgrade/source-receipt-procedure.md). The independent verifier looks for
  omitted claims and binds the receipt to the exact page and sources. Its editorial review, structure checks, lab and deployment evidence stay. Missing or stale
  evidence blocks, a preference win never replaces it, and acceptance stays with the KubeDojo lead.
- Learner-facing Ukrainian in the change also needs the next section's checks and review.

## Ukrainian lesson

- **Goal:** what the learner does better, such as a 20-point gain on one frozen set of held-out transfer tasks. An editorial preference (four wins of five
  pairs on a frozen rubric) is reported as preference.
- **Protect** the approved plan, outcomes, progression, CEFR level, required activities and immersion rules, with A1 English support. Run the project's
  curriculum checks on the candidate revision at every level and keep the output with the revision. For A1 that includes the executable checks for
  `IMMERSION_POLICIES` and `compute_immersion_band()`; a rule without one goes in the needs list and blocks A1 completion.
- **Author from Sources MCP** as [verify-ukrainian](../verify-ukrainian/SKILL.md) says. Save the lookups; mark open items `<!-- VERIFY -->`.
- **Check the exact final page**, headings, glosses, feedback and exercises included, with every step of `verify-ukrainian`, and record checked and total items and the revision. An
  unresolved required check blocks approval.
- **Gate author and reviewers on a positive `sources_mcp_call_count`** and receipts that show item coverage. Unknown or zero stops the run. The count proves
  tool use only; model knowledge or a web fallback never satisfies this gate.
- **The curriculum owner judges the first comparison** before the method is used on more lessons: baseline against candidate, on the same learner task and the frozen
  rubric, with the preference (ties included) and its reasons recorded. Keep it apart from the held-out result and the formal review. If the owner cannot
  judge, stop the rollout.
- **Review** at the exact head through the [Ukrainian profile](../review-loop/references/ukrainian.md), with its seats, quorum, family exclusions and mandatory Sources
  calls.
