   Use the same profile for the query and dispatch. Stop as soon as the required approvals converge.
   Exit 0 admits the round. On `REVIEW_OUTCOME_REQUIRED`, record the missing outcomes (step 5) and ask again; any
   other refusal stops the loop. Dispatch refuses a head with a failed required check,
   unless you posted its [infrastructure evidence](../../../../docs/runbooks/ci-gate.md) first. It prints the
   After step 7 recorded a blocking verdict, label each blocking finding before the next round; without
   blocking IDs, run it once with no `--finding`:
