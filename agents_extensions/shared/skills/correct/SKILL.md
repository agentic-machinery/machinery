---
name: correct
description: Make a targeted correction to an identified defect or repeated mistake within the assigned worker's scope. Use for /correct or a specific correction request.
---

# Correct

Fix the mistake, then make it hard to repeat. Stay within the owned paths; a reviewer returns the finding and
its reproduction to the author instead.

1. **Name the mistake** with a reproducible input and the expected result. Search recent commits, reverts and
   review findings for the same cause. Twice is a repeat, and so is breaking a rule that was already written
   down.
2. **Fix this case** at its root cause, with the smallest change. Never weaken a test or a rule to silence it.
3. **Turn a repeat into a check**, at the highest level that works:
   1. remove the chance: one owner for the state, one supported way, one list instead of two kept in sync;
   2. a type or schema that cannot hold the bad value;
   3. a lint or CI check whose message names what to use instead. If the pattern is already common, fail only
      new uses;
   4. a test of the behaviour;
   5. a sentence in a rule or skill, only for a judgement call. Nothing fails when an agent skips it.

   A single slip gets the fix and no new gate
   ([policy §5](../review-loop/references/policy.md#5-recovery-over-gates)). A check outside your paths, or new
   policy, goes to the CTO as a proposal with its evidence.
4. **Prove both.** The original failure now passes. The new check rejects the real past mistake and accepts valid
   input. Give commands, revision and output.

Report each mistake with its evidence, the level you chose, why a higher one did not work, and the residual's
owner. This skill approves and lands nothing.

[Credit](../pstack-provenance.md).
