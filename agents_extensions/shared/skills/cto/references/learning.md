# Learning from mistakes

A closed loop for the CTO's own mistakes: a wrong claim, a wasted seat, a missed check, an operator correction. It is
blameless, and [recovery over gates](../../review-loop/references/policy.md#5-recovery-over-gates) binds.

CTO process mistakes go in this private ledger. System and production defects go in `docs/bug-autopsies/` (public, one per
root cause), and consequential decisions in the decision journal (`docs/decisions/`).

## 1. Record

Give each mistake one private tracker item: `lu-driver-state add --lane cto --kind commitment` with an alias prefixed
`ML-`, an owner and a done condition.

- **Statement**: the date (`date -u`), what happened, its impact and the root cause in the CTO's process. Ask why until you
  reach why the process allowed it; "I forgot" is not a cause.
- **Done when**: the corrective change landed.
- **Evidence**: the PR or commit, recorded with
  `lu-driver-state evidence <id> --claim '<claim>' --command '<command>' --excerpt '<excerpt>'`.

An operator correction is always an entry.

## 2. Fix at the source

Revert or fix forward, then fix the cause: code, a test, a lint rule or one line in a skill. Do not add a refusal check,
wrapper, checklist or ritual for a single slip. Record the landed fix with
`lu-driver-state evidence`, then set `lu-driver-state status <id> done --reason <reason>`.

## 3. On a repeat

Reopen the same item with `status` and add a `lu-driver-state note <id> <text>` with the recurrence count. That note only
counts. Close the repeat only with a check in code, a test or a lint rule, or by removing the text that contradicts the rule.
Another memory note or rule line never closes it. Report the repeat to the operator with its fix. There is no escalation ladder.

## 4. Read it

At session start save `lu-driver-state list --lane cto --kind commitment --all --json` to scratch and read `id`, `alias`,
`status`, `statement` and `done_when` of every open `ML-` entry and the last ten done ones. Use `show <ID>` when you act
on one. The handoff scorecard counts new mistakes and repeats.

## Improvement items

Telemetry-driven improvements are separate from `ML-` mistakes. The method and guardrails are in
`docs/runbooks/agent-telemetry.md` § Improving from the report, the cadence in [daily learn](cycle.md#daily-learn)
(operator orders C-9100, C-9215).

Record each with `lu-driver-state add --lane cto --kind goal --alias IMP-<slug>`, an `--owner`, a `--done-when` (the target
reading) and a `--statement` with:

- the metric or blocking data gap, and its rolling 7-day baseline with denominator and unknown share;
- the target, its direction and a paired counter-metric (never put targets in worker or reviewer briefs);
- the accountable owner and the next check date, updated with `lu-driver-state note <id> <text>`.

List open items with `lu-driver-state list --lane cto --kind goal` (filter `IMP-`). Close an item only after its qualifying reading is recorded with
`lu-driver-state evidence <id> --claim '<reading>' --command '<command>' --excerpt '<excerpt>'`, then
`lu-driver-state status <id> done --reason '<why>'`. Drop an ineffective one with
`lu-driver-state status <id> dropped --reason 'operator order C-9215: <why>'`; dropping needs an operator reference.
