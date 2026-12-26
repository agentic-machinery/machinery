# How much of the Machinery gate is test preparation?

In the last eight successful merge groups before 04:19:17 UTC on 26 December 2026,
the pytest matrix finished last on the way to CI Gate every time. The median gate
took 362.5 seconds. On the last shard to finish, the median time before the pytest
step was 50 seconds. Building the source distribution and wheel accounted for
9 seconds of that preparation. Improving this step alone cannot halve gate time.

## Baseline

Times are seconds. The groups used 24 shards each. Preparation starts when the
last-finishing shard starts, so it excludes waiting for a runner. The pytest
column measures the step, including collection and result checks.

| Merge group | Gate wall | Last shard | Preparation | pytest |
| --- | ---: | ---: | ---: | ---: |
| [51894506034](https://github.com/agentic-machinery/machinery/actions/runs/51894506034) | 375 | 9 | 55 | 264 |
| [51892512317](https://github.com/agentic-machinery/machinery/actions/runs/51892512317) | 355 | 15 | 50 | 236 |
| [51891692060](https://github.com/agentic-machinery/machinery/actions/runs/51891692060) | 335 | 9 | 43 | 227 |
| [51891154506](https://github.com/agentic-machinery/machinery/actions/runs/51891154506) | 435 | 15 | 62 | 305 |
| [51890080412](https://github.com/agentic-machinery/machinery/actions/runs/51890080412) | 367 | 15 | 50 | 244 |
| [51888162113](https://github.com/agentic-machinery/machinery/actions/runs/51888162113) | 346 | 15 | 50 | 227 |
| [51885844458](https://github.com/agentic-machinery/machinery/actions/runs/51885844458) | 367 | 18 | 60 | 249 |
| [51884037255](https://github.com/agentic-machinery/machinery/actions/runs/51884037255) | 358 | 15 | 48 | 255 |

## Reproduce the comparison

Use the Actions API for `ci-gate.yml`, which calls `tests.yml`. Select successful
first attempts created and completed before the cutoff. Subtract the run's
`created_at` from `updated_at` for gate wall time. In the attempt's jobs, find
the latest `completed_at` among numbered pytest jobs. Subtract its `started_at`
from the start of its pytest step. Compare the build step separately across the
same workload and runner image. Count the longest shard once for elapsed time.
Adding all shards measures runner usage instead.

In the 30 days ending at that cutoff, 1,271 successful first-attempt merge groups
had a median of 832 seconds. The window includes earlier shard counts. Use a
matched baseline when estimating the effect of a new change.
