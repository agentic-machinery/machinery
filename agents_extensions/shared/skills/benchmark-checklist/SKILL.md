---
name: benchmark-checklist
description: Check performance claims against a comparable baseline and reproducible measurements. Use for /benchmark-checklist, measured speedups, regressions or benchmark methodology review.
---

# Benchmark checklist

Vet a performance number before anyone acts on it. Run only what the task permits: no production load or paid runs.

**Before you run,** write the claim in the words you would ship, with metric, unit, workload and threshold. Read the
script for what it times and ignores, and check whether the host is busy. Without a comparable baseline the answer is
*inconclusive*.

1. **Did the work happen?** Show that it completed inside the timed region and that its result was used.
2. **Did it fail?** Count errors, timeouts and retries, and check that outputs are right. Fast failures look like
   speedups.
3. **Is it fair?** Both sides have the same data, dependencies, build mode, concurrency, cache state and tuning. If
   one side is untuned, you compared settings: pick no winner.
4. **Does it repeat?** At least five runs a side, interleaved. Report median, range and run count. A gap smaller than
   the spread is no measurable difference.
5. **What is the limiter?** Find it in a separate profiled run. If you cannot name it, the result is inconclusive.
6. **Is it possible?** Check the number against bandwidth, cores and the share of time the changed part took.
7. **Does it matter?** Measure the path a user waits on and give the micro result as a share of it.

Report the verdict first: faster, slower, no measurable difference or inconclusive. Then both values with range and run
count, the limiter, the exact commands and revisions, and any question you could not answer. A quick ballpark may be one
run if you say so and answer 1 and 2.

[Credit](../pstack-provenance.md).
