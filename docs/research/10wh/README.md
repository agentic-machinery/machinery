# 10x Win Hunt: where the programs lose time

Refs [#3655](https://github.com/agentic-machinery/machinery/issues/3655). Date: 2026-12-26 (UTC).

The hunt went through startup, rendering, network, database, memory and background work of machinery, machinery-infra, Learn Ukrainian and KubeDojo. This page keeps the numbers, also for the areas where nothing was found, so that nobody has to measure them again without a reason.

## Rank of the wins

Best first, by size of win, then by risk. "Confirmed" means that the helper who built it measured it again on unchanged and changed code. The other numbers are a hunter's, on synthetic data.

| # | Win | Repository | Before | After | Ratio | Confirmed | Size of win | Risk | State |
|---|---|---|---|---|---|---|---|---|---|
| 1 | Three checks before a commit read the changed files only | machinery | 62 s | 1.6 s | 38x | no | high | low | queued |
| 2 | Dictionary search: first words on a slow phone | learn-ukrainian | 2.9 s | 0.24-0.64 s | 5-12x | no | high | low | brief sent |
| 3 | A search in the sources uses an index for its context | learn-ukrainian | 1,019 ms | 101 ms | 2.5-10x | no | high | low | brief sent |
| 4 | Monitor: a page click reads one page, other requests no longer wait | machinery | 113 ms; others 552 ms | 3.5 ms; others 30 ms | 32x (158-299x with ten times the pages) | yes | high | medium | #3678 approved, CI green, ready. Cost: collecting takes 1.5x longer; filtered lists are not faster |
| 5 | Git ref changes no longer start Python for events the audit hook discards | machinery | 36.3 s (60 loose refs) | 1.4 s | 27x (36x with 600) | yes | high | medium | #3685 approved, CI green, ready. Hooks must be installed again after the release |
| 6 | Diagrams load and draw when they come near the screen (worst page, slow phone) | kube-dojo | 5,655 ms blocked | 424 ms | 13x | yes | high | medium | kube-dojo #5021 open, measured, CI green, review open |
| 7 | A finished placed worker is settled at once, not at the next 15 s check | machinery | 12.9 s | 0.84 s | 15x (with a shared connection) | no | high | medium | brief sent |
| 8 | Alarm for unanswered worker questions looks at running workers only | machinery | 3,135 ms | 42 ms | 75x (over 172x with ten times the mail) | yes | medium | low | #3687 approved, CI green, ready |
| 9 | Receiving mail reads open deliveries only | machinery | 46 ms (506 with ten times the mail) | 4.8 ms (4.0) | 10x (128x) | yes | medium | low | #3689 open, measured, review open |
| 10 | Last report of a coordinator turn uses an index | machinery | 38 ms per turn | 0.27 ms | 140x | no | medium | low | queued |
| 11 | Status of a session stream reads the live session only | machinery | 147 ms | 1.8 ms | 82x | no | medium | low | brief sent |
| 12 | Reporter and context guard read the task records they need | machinery | 4.3 s and 2.8 s | 0.10 s and 0.046 s | 43x and 61x | no | medium | low | brief sent |
| 13 | Reconcile sweep and stalled-work check read the records they need | machinery | 2.35 s | 0.043 s | 54x | no | medium | low | queued |
| 14 | Account watch reads the end of the quota history (365 days: 177x) | machinery | 2.7 s | 0.09 s | 30x | no | medium | low | brief sent |
| 15 | Check for repeated incidents | kube-dojo | 112 s | 10 s | 11x | no | medium | low | queued |
| 16 | Dictionary lookup of many words uses the index | learn-ukrainian | 2,596 ms | 1.6 ms | over 100x | no | medium | low | queued |
| 17 | Browsing the dictionary by letter adds rows only (longest letter, slow phone) | learn-ukrainian | 28.7 s blocked | 5.8 s | 4.9x | no | medium | low | brief sent |
| 18 | Keeper, roster and scorecard use the task index | machinery-infra | 1.36 s each minute | 0.027 s | 50x | no | medium | medium | brief sent |
| 19 | Hourly branch clean-up asks Git a few times | machinery | 58 s | 5.2 s | 11x | no | medium | medium | queued |
| 20 | Data steps before a site build | learn-ukrainian | 96 s of processor time | 34 s | 3x | no | medium | medium | brief sent |
| 21 | Audit of the issue streams reads GitHub ten at a time | machinery | 29.6 s | 2.9 s | 10x | no | medium | medium | brief sent |
| 22 | Telemetry page shows each table when its source answers (one source hangs) | machinery | 8,464 ms | 237 ms | 36x (healthy: 1.9x) | no | medium | medium | brief sent |
| 23 | Opening a pull request reads the closed ones at the same time | machinery | 10.6 s | 1.5 s | 7x | no | medium | medium | brief sent |
| 24 | Recording a review checks its schema once, not 35 times | machinery | 19 ms per check | 0.6 ms | 30x | no | low | low | brief sent |
| 25 | A practice answer no longer rewrites the whole history (slow phone, 3,000 cards) | learn-ukrainian | 360 ms | 196 ms | 1.8x | yes | low | medium | learn-ukrainian #14694 closed: below 2x. The rest needs a new storage format |

## How it was measured

- Real programs on copies, with synthetic data of a realistic size and mostly also ten times that size. No running service was load-tested. The two public sites were measured in a headless browser with a few dozen page loads.
- Median of at least five runs, three for runs of more than ten seconds. The machine was shared, so times vary by 20 to 30 percent; ratios below 2 count as noise.
- "Slow phone" means a processor slowed down four times, 1.6 Mbit/s and 150 ms delay.
- Each open pull request has its own section with the commands that repeat its measurement. A helper measured again before and after on its own; two hunter numbers fell at that point (diagrams from 45x to 13x, practice answer from 2.1x to 1.8x), and one rose (page click from 27x to 32x).
- A win counts from 2x. The hunt stops after two rounds without one.

## What was looked at, by area

"Best found" names the largest measured ratio. "Nothing" means that the parts measured there gave less than 2x or save too little to matter.

### machinery

| Area | Measured today | Best found |
|---|---|---|
| Startup | Monitor import 1.4 s (at restart only). `--help` 64 to 495 ms. `dispatch status` 940 ms, `list` 178 ms, `fleet_comms backlog` 282 ms | `dispatch status` 7x, built in #3673 |
| Monitor routes | 95 addresses: most answer in 2 to 6 ms from stored snapshots. Page click 134 ms, epic health 2.3 s, telemetry trace 0.7 s warm and 8.8 s after a restart | Page click 32x. Epic health 2.7x and trace 4.3x are measured, not built |
| Monitor pages in the browser | Poll 5 to 45 ms of processor time each 30 s. No leak in 200 polls. At most 6 requests open while the server hangs | Telemetry page 36x when one source hangs |
| Fleet Comms database | With 30,000 messages: publish 11 ms, ack 1.6 ms, pending 4.5 ms, wait tick 5 ms, all flat as the store grows. Empty receive 47 ms | Queries that read the whole history: 10x to 140x |
| Session streams | Heartbeat 6 ms, append 5.5 ms, digest 11 ms | Status 82x |
| Dispatcher | 2.9 s from the call to the provider's start with 3,000 records, 3.7 s with 30,000. Ten starts at once 2.0 to 3.4 s | End of a placed worker 15x |
| Parsing of provider output | 100 MB in 0.6 to 1.9 s, once per run | Nothing |
| Background work and timers | Reconcile 2.35 s, guard 2.8 s, reporter 4.3 s, account watch 2.7 s, branch clean-up 58 s. Temporary files 2.1 s for 200,000 files | 11x to 61x |
| GitHub, publishing, review | Issue-stream audit 117 to 120 s, duplicate check 8.9 s, recording a verdict 3.4 to 4.4 s, merge 3.0 s (at 150 ms per call) | Audit 10x, duplicate check 7x, schema check 30x |
| Checks before a commit | Three whole-tree checks take 62 s | 38x |
| Preparation of a worker or a review | Test environment 0.05 to 0.27 s, worktree 0.7 to 1.0 s, write boundary 0.6 s | Nothing |
| Memory | Monitor 120 MB at start, 182 MB after 1,000 and after 5,693 requests: no growth. Waiting process 27 MB per seat. Parent of a placed worker 44 MB, needs 8 | 5x per parent process, handed to #3653 |

### machinery-infra

| Area | Measured today | Best found |
|---|---|---|
| Timers that count running tasks | 1.2 to 3.0 s of processor time each, one of them every minute | 18x to 50x |
| Other programs with a timer | Between 0.02 and 0.3 s of processor time a run at today's sizes | Nothing |
| CI | Longest job 294 s; the dispatcher test sandbox compiles Python again in each process | 1.6x to 2x, handed to #3653 |

### Learn Ukrainian

| Area | Measured today | Best found |
|---|---|---|
| Lessons and pages on a slow phone | Largest content after 0.7 to 1.8 s, blocking 182 to 279 ms with 11 to 15 activities. At six times slower: 0.7 to 1.4 s | Nothing |
| Back and forward, theme, menu, handwriting | Back/forward cache works on all six pages tried. Theme 32 to 232 ms, menu 16 to 40 ms, pen 16 to 18 ms | Nothing |
| Practice | Answer 360 ms at four times slower with 3,000 cards. 94 to 107 MB over 140 reviews | 1.8x without a new storage format, 20x with one |
| Dictionary search | First result after 2.9 s, then 2 ms per key | 5x to 12x for the first words |
| Dictionary by letter | 28.7 s of blocking for the longest letter read to its end | 4.9x |
| Import into an own deck | 29.4 s for 3,000 characters | 3.7x, measured, not built |
| Sources server | 500 words: `verify_words` 50 ms, `inspect_words` 67 ms, `vet_vocabulary` 536 ms. `search_sources` 1.0 to 2.0 s | 2.5x to 10x, prefix lookup over 100x |
| Site build | Page rendering 561 pages in 11 s, own Markdown plugins no measurable cost, data steps 37 and 50 s | Data steps 3x |
| CI | 85 to 110 s of collecting before the first repository-wide test | 5x, handed to #3653 |

### KubeDojo

| Area | Measured today | Best found |
|---|---|---|
| Pages on a slow phone | Largest content after 0.8 to 1.3 s, also with math and with 13,692 elements. Layout shift at most 0.08 | Diagrams 13x less blocking on the page with most of them |
| Sidebar and page size | Already limited to the section: 2 to 7 KB compressed. Longest page 100 KB compressed | Nothing |
| Search | 1.0 to 2.0 s per query | Nothing |
| Build | 3m32s: lessons 2m35s, search index 33 s, routes 14 s | Nothing above 2x |
| Checks | Repeated incidents 112 s, link check 63 s of processor time, site health 14 s | 11x, link check 3.4x (not built) |

## Measured, but not built, and why

- Practice answers with one stored record per event (20x): needs a new storage format for the learner's progress. High risk, a design decision.
- Merge-queue keeper with parallel reads (12.7x with 40 pull requests, about 4x with today's 3): it lands code, so the risk is high and the gain small today.
- Merging and recording of a verdict with parallel reads (3x and 2x): the same reason.
- Telemetry trace (4.3x): few calls a day, and the change touches the check that guards privacy.

## Not measured

- Real phones, screen readers' speed, readings and audio, dragging and typing inside activities, and a full storage in the browser.
- The step that bundles the lesson site (36 s in CI) and a complete local build of it: the memory limit of the worker stopped it.
- Nightly backups, and all live sizes of data. The synthetic sizes are taken from documented counts where they exist.
