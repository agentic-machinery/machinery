# Evidence for a code moonshot

## Define the goal and protect the contract

- **Delete unused code.** Count net maintained source lines removed from the frozen target
  against its baseline. Define generated and vendored exclusions before measuring. Moving code
  across a path boundary or generating the same shipped code earns no deletion credit.
- **Make a workload ten times faster.** Name the user-visible operation, workload, and statistic.
  For elapsed time the ratio is baseline time divided by candidate time. Report the underlying
  values and their variation, along with error counts and verified output equivalence.

Keep the operator's keep-list, public contracts, supported callers and stored data, security
controls, and required tests and gates in the protected list. Include product-specific protections
from the target repository. Resolve any proposed change to these constraints with the accountable
owner under the normal approval rules before the run.

## Prove the change

For each deletion, census the affected callers and entry points. Search source, configuration,
documentation, and tests. Check dynamic loading, external consumers, and supported old data where
they can reach the code. Cite applicable usage records or a bounded probe and state their coverage.
An empty text search or telemetry with unknown coverage leaves usage unresolved. Show the surviving
behavior through its normal entry point with independent held-out inputs.

For speed, follow the [benchmark checklist](../../benchmark-checklist/SKILL.md). Measure baseline
and candidate on the same permitted machine with the same workload, runtime, configuration,
concurrency, cache conditions, and verified work. Record the commands, samples, spread, and
failures. Measure an independent held-out workload under the same conditions. If no comparable
machine or workload is available within budget, report the speed claim as inconclusive.

Use the [test-prune evidence workflow tracked in #2240](https://github.com/agentic-machinery/machinery/issues/2240)
once it lands. Read it on the target's trusted base or in the bound release and apply its evidence
rules to any proposed test deletion or consolidation. Until it exists, take test verification
evidence from CI runs and keep test pruning out of the change. Use CI for full-suite evidence in
all cases. Follow the repository's limits on affected local checks and bounded benchmarks.
Retain the green PR CI Gate, any required merge-group CI, and the recorded exact-head approval.

## Route the work

Route the author by rules core P2 and the live catalog. Use the hard-code route for consequential
rewrites, the bounded route only for an eligible bounded packet, and the security route when the
paths or behavior require it. Resolve the independent reviewer through
[review-loop](../../review-loop/SKILL.md) at the target's `code` or `infra` profile and risk floor.
Use high effort for review and keep the resolver's provenance.
