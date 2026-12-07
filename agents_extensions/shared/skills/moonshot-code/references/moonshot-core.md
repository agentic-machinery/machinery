# Run a moonshot

## Return the needs list on the first launch

Read the brief and inspect the target read-only as needed. Return a needs list on every first
launch, even if the brief already answers every question. Show confirmed values alongside
missing inputs and decisions. The coordinator resolves the list and relaunches with the agreed
values before the worker starts the baseline, experiments, edits, or additional dispatches.

Include these fields in the list:

| Input | What the coordinator resolves |
| --- | --- |
| Goal | State the observable change users or learners should notice. |
| Target | Name the repository or module, baseline revision, owned paths, and accountable owner. |
| Success number | Set the metric, unit, threshold, denominator, protected outcomes, and independent held-out proof. Freeze which samples count and how to handle failures, ties, or missing results. Keep held-out cases with the evaluator. |
| Must-not-touch | List protected paths, behavior, data, and gates. Add the domain safeguards in the skill's reference. |
| Budget | Cap wall time, paid or model use, compute, review rounds, and PRs as applicable. Name the stop conditions, required access, eligible seats, and required evidence tools. |

## Measure, rank, and deliver after relaunch

1. Freeze the resolved brief and its SHA-256. Include non-goals, roles, the denominator, the
   independent evaluation, the stop and residual policy, and the completion terms. Verify the
   baseline on the pinned revision and record the commands, inputs, and raw evidence. If a valid
   baseline or an eligible reviewer is unavailable, stop and name what the coordinator must resolve.
2. Rank bold ideas by expected gain, evidence, cost, and risk to protected outcomes. Include the
   simplest credible idea. For each idea, write the hypothesis, the first test that could disprove
   it, and how to undo the change. Follow the normal approval rules for new designs and decisions.
3. Try one idea at a time within budget. Use one idea per PR and attach its proof, including
   before and after results and the exact revisions. An idea that needs several ordered PRs
   under the repository's existing procedure must have a verifiable outcome for each PR.
   Use dispatch worktrees, the [review loop](../../review-loop/SKILL.md), and
   [full-send](../../full-send/SKILL.md) or [full-stop](../../full-stop/SKILL.md) as the brief
   directs. Rebind evidence whenever its inputs change. Stop on a breached safeguard or exhausted
   budget. Report a candidate with a failed or missing gate as unverified and leave it unlanded.
4. Report whether the target was met, missed, or could not be measured. Give the baseline,
   candidate, observed delta and denominator, the independent held-out result, revisions and
   evidence links, and the budget spent. List the ideas rejected or left untried and each open
   gap with its owner and next dependency. Distinguish landed work, verified improvement, and
   an unmet goal.
