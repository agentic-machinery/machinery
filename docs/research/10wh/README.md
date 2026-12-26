# 10x Win Hunt: where the programs lose time

Refs [#3655](https://github.com/agentic-machinery/machinery/issues/3655). Date: 2026-12-26 (UTC).

The hunt went through startup, rendering, network, database, memory and background work of machinery, machinery-infra, Learn Ukrainian and KubeDojo. This page keeps the numbers, also for the areas where nothing was found, so that nobody has to measure them again without a reason.

## Rank of the wins

This is the rank of 2026-12-26, 10:40 UTC, after eleven rounds. The ticket has the current state of each one.

Best first, by size of win, then by risk. "Confirmed" means that the helper who built it measured it again on unchanged and changed code. The other numbers are a hunter's, on synthetic data.

| # | Win | Repository | Before | After | Ratio | Confirmed | Size of win | Risk | Pull request |
|---|---|---|---|---|---|---|---|---|---|
| 1 | Three checks before a commit read the changed files only | machinery | 59.1 s | 1.8 s (2 files), 5.0 s (200 files) | 33x (12x) | yes | high | low | [#3702](https://github.com/agentic-machinery/machinery/pull/3702), merged |
| 2 | Dictionary search: first words on a slow phone | learn-ukrainian | 3.1-3.3 s | 0.27-1.3 s | 2.4-11.5x, by the word | yes | high | low | [#14716](https://github.com/learn-ukrainian/learn-ukrainian.github.io/pull/14716), merged |
| 3 | A search in the sources uses an index for its context | learn-ukrainian | 1.4-1.9 s | 0.16-0.76 s | 2.5-9.9x, by the words | yes | high | low | [#14719](https://github.com/learn-ukrainian/learn-ukrainian.github.io/pull/14719), merged |
| 4 | Merge-queue keeper finds recorded CI results without decoding a month of telemetry each minute | machinery | 3.23 s | 0.27 s | 11.9x (4.6x with 2 new results) | yes | high | low | [#3726](https://github.com/agentic-machinery/machinery/pull/3726), merged |
| 5 | Reporter and context guard read the task records they need | machinery | 4.4 s and 3.0 s (5,000 records) | 0.10 s and 0.075 s | 43x and 40x (38x and 6x with 50,000) | yes | high | low | [#3711](https://github.com/agentic-machinery/machinery/pull/3711), merged |
| 6 | The note for the reviewer at a review start reads the few task records it needs | machinery | 11.0 s (32,740 records) | 0.32 s | 35x (no gain on the first run without an index) | yes | high | low | [#3719](https://github.com/agentic-machinery/machinery/pull/3719), merged |
| 7 | A second server fetches only what is new when it meets a new commit | machinery | 6.1 s and 41 MB | 0.30 s and 1.6 KB | 20x (KubeDojo 9x) | no | high | low | none yet, brief ready |
| 8 | The news page loads small portraits when they come near the screen (slow phone) | learn-ukrainian | 26.7 s, 5.1 MB | 1.9 s, 76 KB | 14x | no | high | low | none yet, brief ready |
| 9 | The size of the temp folder is measured every 15 minutes, not every 5, and with the faster tool | machinery-infra | about 7,500 s of processor time a day | about 1,500 s (estimated) | about 5x | no | high | low | none yet, brief ready |
| 10 | Monitor: a page click reads one page, other requests no longer wait | machinery | 113 ms; others 552 ms | 3.5 ms; others 30 ms | 32x (158-299x with ten times the pages) | yes | high | medium | [#3678](https://github.com/agentic-machinery/machinery/pull/3678), merged |
| 11 | Git ref changes no longer start Python for events the audit hook discards | machinery | 36.3 s (60 loose refs) | 1.4 s | 27x (36x with 600) | yes | high | medium | [#3685](https://github.com/agentic-machinery/machinery/pull/3685), merged |
| 12 | Diagrams load and draw when they come near the screen (worst page, slow phone) | kube-dojo | 5,655 ms blocked | 424 ms | 13x | yes | high | medium | [#5021](https://github.com/kube-dojo/kube-dojo.github.io/pull/5021), merged |
| 13 | Bug found on the way: practice answers stored twice after a reload | learn-ukrainian | 4 events for 2 answers | 2 | bug | yes | high | medium | [#14696](https://github.com/learn-ukrainian/learn-ukrainian.github.io/pull/14696), merged |
| 14 | Keeper, roster and scorecard use the task index | machinery-infra | 0.56-0.68 s per run (5,012 records), 3.3-3.5 s (27,012) | 0.02-0.04 s, 0.14-0.21 s | 15.5-25.7x (5,012), 16.2-24.5x (27,012), no gain without an index | yes | high | medium | machinery-infra #2449 (private), merged |
| 15 | Starting a review: the budget check looks up each repository name once, not once per record | machinery | 40.9 s (32,700 records; real median 29 s) | 5.6 s | 7.3x (3.8x with 98,100 records) | yes | high | medium | [#3720](https://github.com/agentic-machinery/machinery/pull/3720), merged |
| 16 | Fault: exercises stay dead after a dropped connection until the page is loaded again | learn-ukrainian | 7-16 of 16 dead (6 of 6 runs) | all alive 1 s after the return | repair | no | high | medium | none yet, brief ready |
| 17 | Agent files in a new lesson-site checkout | machinery | 10.4 s | 1.9 s | 5.5x | no | high | medium | none yet, brief ready |
| 18 | Fault: search and diagrams stay dead after a dropped connection until the page is loaded again | kube-dojo | search dead 6 of 6, diagrams 7 of 7 | both back 5 of 5 | repair | no | high | medium | none, not started |
| 19 | A finished placed worker is settled sooner: a waiting connection starts the final check, not the next 15 s check | machinery | 13.2 s from its end to the stored result (50 ms delay) | 1.4 s | 9.3x (300 ms delay: 15.3 -> 3.3 s, 4.6x) | yes | high | high | [#3712](https://github.com/agentic-machinery/machinery/pull/3712), merged |
| 20 | Alarm for unanswered worker questions looks at running workers only | machinery | 3,135 ms | 42 ms | 75x (over 172x with ten times the mail) | yes | medium | low | [#3687](https://github.com/agentic-machinery/machinery/pull/3687), merged |
| 21 | Claiming mail from an empty inbox reads open deliveries only (database step; the whole command with its start: 1.33 -> 0.60 s, 2.2x) | machinery | 46 ms (506 with ten times the mail) | 4.8 ms (4.0) | 10x (128x) | yes | medium | low | [#3689](https://github.com/agentic-machinery/machinery/pull/3689), merged |
| 22 | Last report of a coordinator turn uses an index | machinery | 39 ms per turn (469 with ten times the mail) | 3.6 ms (9.2) | 11x (51x) | yes | medium | low | [#3698](https://github.com/agentic-machinery/machinery/pull/3698), merged |
| 23 | Check for repeated incidents | kube-dojo | 123.4 s | 7.6 s | 16x (16x with ten times the content, one run) | yes | medium | low | [#5030](https://github.com/kube-dojo/kube-dojo.github.io/pull/5030), merged |
| 24 | Dictionary lookup of 400 words that are not in the dictionary, half of them only the start of an entry (67,274 entries), uses the index | learn-ukrainian | 2,905 ms (400 words) | 5.7 ms | 511x (one word 31-41x; 400 words that are all found, and wildcards: no gain) | yes | medium | low | [#14700](https://github.com/learn-ukrainian/learn-ukrainian.github.io/pull/14700), merged |
| 25 | Waiting for a queued start checks its own ticket, not the whole line | machinery | 34.4 ms of processor time per second waited (line of 60) | 1.8 ms | 19x (2.6x with a line of 1) | yes | medium | low | [#3725](https://github.com/agentic-machinery/machinery/pull/3725), merged |
| 26 | Status of a session stream reads the live session only | machinery | 147 ms | 1.8 ms | 82x | no | medium | low | none yet, brief ready |
| 27 | Account watch reads the end of the quota history (365 days: 177x) | machinery | 2.7 s | 0.09 s | 30x | no | medium | low | none yet, brief ready |
| 28 | Browsing the dictionary by letter adds rows only (longest letter, slow phone) | learn-ukrainian | 28.7 s blocked | 5.8 s | 4.9x | no | medium | low | none yet, brief ready |
| 29 | Stress exercise in lesson 1 no longer loads the whole practice engine (slow phone) | learn-ukrainian | 1,312 ms | 357 ms | 3.7x | no | medium | low | none yet, brief ready |
| 30 | Lesson pages no longer jump on a phone while they load (layout shift, not time) | learn-ukrainian | 0.53-0.61 | 0.02 | quality | no | medium | low | none yet, brief ready |
| 31 | A call between programs on different machines skips start scripts that nobody reads | machinery-infra | 62 ms of processor time per call | 5 ms | 12x | no | medium | low | none yet, brief ready |
| 32 | The opening picture of a history lesson has the size of the phone | learn-ukrainian | 2,980 ms | 1,220 ms | 2.4x | no | medium | low | none yet, brief ready |
| 33 | Fault: a recording that failed once stays silent | learn-ukrainian | 9 of 9 later presses fail | 6 of 6 play | repair | no | medium | low | none yet, brief ready |
| 34 | A new checkout on a second server is written by several workers | machinery | 6.1 s (whole step 7.5 s) | 1.9 s (3.9 s) | 3.2x (whole step 1.9x) | no | medium | low | none yet, brief ready |
| 35 | The check of the stored site packages before each lesson-site start reads ahead | machinery | 9.6 s (whole step 11.5 s) | 1.6 s (3.0 s) | 6x (whole step 3.8x) when the files are not in memory, 1.3x when they are | no | medium | low | none, not started |
| 36 | Reconcile sweep and stalled-work check read the records they need | machinery | 0.63 s and 2.9 s | 0.03 s and 0.15 s | 20x and 19x (7-8x with ten times the records) | yes | medium | medium | [#3694](https://github.com/agentic-machinery/machinery/pull/3694), merged |
| 37 | The wait of a coordinator seat looks at what changed, not at every record each second | machinery | 403-433 ms of processor time per tick; quiet store 320 ms | 41-45 ms; 0.6 ms | 9.3-10.5x (quiet store 525x; no gain when its state file is lost) | yes | medium | medium | [#3723](https://github.com/agentic-machinery/machinery/pull/3723), merged |
| 38 | Data steps before a site build | learn-ukrainian | 96 s of processor time | 34 s | 3x | no | medium | medium | none yet, brief ready |
| 39 | Audit of the issue streams reads GitHub ten at a time | machinery | 29.6 s | 2.9 s | 10x | no | medium | medium | none yet, brief ready |
| 40 | Telemetry page shows each table when its source answers (one source hangs) | machinery | 8,464 ms | 237 ms | 36x (healthy: 1.9x) | no | medium | medium | none yet, brief ready |
| 41 | Opening a pull request reads the closed ones at the same time | machinery | 10.6 s | 1.5 s | 7x | no | medium | medium | none yet, brief ready |
| 42 | Deploys render only the lessons that changed, a full build each night compares | kube-dojo | 213-337 s | 66-90 s | 3.5x | no | medium | medium | none yet, brief ready |
| 43 | Checks of the lesson site compile only the lessons that changed | learn-ukrainian | 67 s | 24 s | 2.8x | no | medium | medium | none yet, brief ready |
| 44 | Fault: the stop of a coordinator calls its worker count unknown, because reading the store takes longer than the limit | machinery | "unknown" after 6.3-7.5 s, 4 of 4 tries | about 0.2 s with the index | about 35x | no | medium | medium | none, dropped |
| 45 | The proof on GitHub runs before a release is cut, not during it | machinery | 324-357 s of waiting per cut | 5 s | about 60x | no | medium | medium | none needed: [#3621](https://github.com/agentic-machinery/machinery/pull/3621) built it |
| 46 | The contents list of a lesson does its work once, not twice, and with fast lookups (slow phone) | kube-dojo | 873 ms (longest lesson), 211 ms (median lesson) | 53 ms, 31 ms | 16x and 7x (whole blocking time 4.7x and 1.5x) | no | medium | medium | none, not started |
| 47 | Generating one lesson page keeps the small link table and uses an expression that is not quadratic | learn-ukrainian | 11.2-15.9 s, 1.8 GB | 2.4-2.6 s, 0.15 GB | 4.5-6x | no | medium | medium | none, not started |
| 48 | The CI step that checks the teacher reads uses four processes and few Git starts | learn-ukrainian | 31.2 s (18 s in CI) | 8.3 s (about 5 s, estimated) | 3.8x | no | medium | medium | none, not started |
| 49 | Recording a review checks its schema once, not 35 times | machinery | 19 ms per check | 0.6 ms | 30x | no | low | low | none yet, brief ready |
| 50 | Page history finds the recipients of new messages without reading the whole message store (2.3 GB) | machinery | 1,386 ms every 180 s | 120 ms | 12x | no | low | low | none yet, brief ready |
| 51 | A practice answer reuses the saved progress it already read, if it is unchanged (slow phone, 3,000 cards) | learn-ukrainian | 360 ms | 196 ms | 1.8x | yes | low | medium | [#14694](https://github.com/learn-ukrainian/learn-ukrainian.github.io/pull/14694), closed below 2x |
| 52 | Hourly branch clean-up asks Git a few times | machinery | 58 s with 1,465 branches, about 4 s with today's 110 | 5.2 s | 11x | no | low | medium | none, dropped |
| 53 | The hourly temp sweep looks at the processes once per batch, not once per file | machinery | 19.0 s (59 files) | 0.38 s | 50x | no | low | medium | none yet, brief ready |

## How it was measured

- The later rounds use the real number of task records, 32,694. The first ones assumed 3,000 to 5,000, so programs that read all records cost more in use than their "before" says.
- Real programs on copies, with synthetic data of a realistic size and mostly also ten times that size. No running service was load-tested. The two public sites were measured in a headless browser with a few dozen page loads.
- Median of at least five runs, three for runs of more than ten seconds. The machine was shared, so times vary by 20 to 30 percent; ratios below 2 count as noise.
- "Slow phone" means a processor slowed down four times, 1.6 Mbit/s and 150 ms delay.
- Each open pull request has its own section with the commands that repeat its measurement. A helper measured again before and after on its own; two hunter numbers fell at that point (diagrams from 45x to 13x, practice answer from 2.1x to 1.8x), and one rose (page click from 27x to 32x).
- A win counts from 2x. The hunt stops after two rounds without one.

## Checked in real use

- Check for repeated incidents (KubeDojo): the step took 62 to 97 s in the CI runs of five other branches on the same morning, and 5 s with the change.
- Diagrams (KubeDojo, public site, slow phone, the lesson with 27 diagrams): 5,251 ms of blocking in one load before the change, 308 ms after it (median of three loads, 294 to 332 ms).
- The merged wins of machinery work from the first release after their merge. They were not measured in use for this page: the server used for measuring still ran 0.1.155.

## What was looked at, by area

"Best found" names the largest measured ratio. "Nothing" means that the parts measured there gave less than 2x or save too little to matter.

### machinery

| Area | Measured today | Best found |
|---|---|---|
| Startup | Monitor import 1.4 s (at restart only). `--help` 64 to 495 ms. `dispatch status` 940 ms, `list` 178 ms, `fleet_comms backlog` 282 ms | `dispatch status` 1.7x (881 to 522 ms), landed with #3673 of another search |
| Monitor routes | 95 addresses: most answer in 2 to 6 ms from stored snapshots. Page click 134 ms, epic health 2.3 s, telemetry trace 0.7 s warm and 8.8 s after a restart | Page click 32x. Epic health 2.7x and trace 4.3x are measured, not built |
| Monitor pages in the browser | Poll 5 to 45 ms of processor time each 30 s. No leak in 200 polls. At most 6 requests open while the server hangs | Telemetry page 36x when one source hangs |
| Fleet Comms database | With 30,000 messages: publish 11 ms, ack 1.6 ms, pending 4.5 ms, wait tick 5 ms, all flat as the store grows. Empty receive 47 ms | Queries that read the whole history: 10x to 140x |
| Session streams | Heartbeat 6 ms, append 5.5 ms, digest 11 ms | Status 82x |
| Dispatcher | 2.9 s from the call to the provider's start with 3,000 records, 3.7 s with 30,000. Ten starts at once 2.0 to 3.4 s | End of a placed worker 15x |
| Parsing of provider output | 100 MB in 0.6 to 1.9 s, once per run | Nothing |
| Background work and timers | Reconcile 2.35 s, guard 2.8 s, reporter 4.3 s, account watch 2.7 s, branch clean-up 58 s with 1,465 branches (dropped: 110 are real). Temporary files 2.1 s for 200,000 files | 11x to 61x |
| GitHub, publishing, review | Issue-stream audit 117 to 120 s, duplicate check 8.9 s, recording a verdict 3.4 to 4.4 s, merge 3.0 s (at 150 ms per call) | Audit 10x, duplicate check 7x, schema check 30x |
| Checks before a commit | Three whole-tree checks take 62 s | 38x |
| Preparation of a worker or a review | Test environment 0.05 to 0.27 s, worktree 0.7 to 1.0 s, write boundary 0.6 s | Nothing |
| Monitor after a restart | With the last store data is back after 1.6 s. After a change of the store format the home page has none for 70 s | 2.4x by a better order of the first collection, 44x with a version per row. Rare, not built |
| Telemetry log | Writing an event 0.4 to 0.7 ms. Search for recorded CI results 3.3 s each minute | 12.6x |
| Start of a review | Budget check 39 s with 32,700 task records (the median of 637 real checks was 29 s). Note for the reviewer 8.5 s | 4.3x and 24x |
| Fixed time limits | A review start through the relay between servers may take 120 s. With three starts ahead in the same repository it needed 156 to 182 s: the caller saw a failure while the start went on. With a worker minimum configured, a coordinator's stop counts its running workers. The count answers "unknown" as soon as it meets one of them later than 6 s after its start, and with 32,740 records it did so in 4 of 4 tries, after 6.3 to 7.5 s | Not a speed ratio. With the faster budget check the same review start took 37 s |
| Waiting processes | Seat wait 0.5 s of processor time per tick. Wait on a queued start 38 ms per second in a line of 60. `deliveries wait` 7 ms, wait on a running task 1.1 ms | 7x and 12x |
| Other readers of the whole task store | With 27,000 records: claims of a worktree 13 s, driver stop 7.6 s, hourly clean-up 14 s, two checks before a red-team review 7 to 8 s each | 45x for the driver stop, not built. The others run seldom |
| Memory | Monitor 120 MB at start, 182 MB after 1,000 and after 5,693 requests: no growth. Waiting process 27 MB per seat. Parent of a placed worker 44 MB, needs 8 | 5x per parent process, handed to #3653 |
| Start of a placed worker | Median 26 s from the first call to the provider (32 real starts): checkout 10 s, preparation 4 s, provider setup 4 s, more for the lesson site. The question whether a server can take a run: 5,221 times a day, median 2.1 s, 99th percentile 15.8 s | Fetch of a new head 20x, package check 6x, agent files 5.5x, checkout 3.2x, repeated question 12x (not built, see below) |
| End of a placed worker | Seal 0.5 to 0.7 s, export 0.07 s, landing of a commit 0.5 s | Nothing after #3712 |
| Long sessions | Reading the context size of a session file: 86 ms at 30 MB, 516 ms at 150 MB, 4,560 times a day per local coordinator. Context hook 28 to 52 ms at any size | Over 800x per read when only new lines are read, but minutes a day: not built |
| Release | From merge to tag a median of 263 min (a decision), merge queue 8 min, published to installed a median of 73 min (23 min the last time). Each cut waits 5 to 6 min for a proof that can run before it | About 60x for that wait, with the command that exists |
| Temp sweep | 28 s of processor time an hour (median), 0.54 s per deleted file | 50x per file, 2.5x for the walk |

### machinery-infra

| Area | Measured today | Best found |
|---|---|---|
| Timers that count running tasks | 1.2 to 3.0 s of processor time each, one of them every minute | 18x to 50x |
| Other programs with a timer | Most between 0.02 and 0.3 s of processor time a run. The size metric of the temp folder walks the whole folder every five minutes, 26 s a run: synthetic data had hidden that | 5x by a longer interval and a faster tool |
| Calls between programs on different machines | One new connection per call. Opening it costs more processor time than most answers | 12x on one step of it. One shared connection is open, see below |
| CI | Longest job 294 s; the dispatcher test sandbox compiles Python again in each process | 1.6x to 2x, handed to #3653 |

### Learn Ukrainian

| Area | Measured today | Best found |
|---|---|---|
| Lessons and pages on a slow phone | Largest content after 0.7 to 1.8 s, blocking 182 to 279 ms with 11 to 15 activities. At six times slower: 0.7 to 1.4 s | Nothing |
| Actions inside 22 kinds of activity | From input to paint at six times slower: median at most 136 ms, worst 192 ms. One action renders one activity again, never the lesson | Nothing |
| Audio | Nothing is loaded before the press, sound after 224 to 327 ms | Nothing |
| Lesson list on a phone | Layout shift 0.53 to 0.61 on about 310 lessons | 0.02 after a small change |
| Back and forward, theme, menu, handwriting | Back/forward cache works on all six pages tried. Theme 32 to 232 ms, menu 16 to 40 ms, pen 16 to 18 ms | Nothing |
| Practice | Answer 360 ms at four times slower with 3,000 cards. 94 to 107 MB over 140 reviews | 1.8x without a new storage format, 20x with one |
| Dictionary search | First result after 2.9 s, then 2 ms per key | 5x to 12x for the first words |
| Dictionary by letter | 28.7 s of blocking for the longest letter read to its end | 4.9x |
| Dropped connection | A drop of over a second while a lesson loads leaves its activities dead until a reload; a recording that failed once stays silent. Practice, dictionary search, menu and theme recover | Repairs, briefs ready |
| News page on a slow phone | 26.7 s and 5.1 MB for 41 portraits | 14x |
| Opening picture of a history lesson | Largest content after 2,980 ms | 2.4x |
| Year of practice, storage blocked or full | Ready after 7.1 s with 10,000 answers, 5.0 s with none. Blocked: works and warns. Full: old answers are folded into totals without a message, the schedule stays | 1.2x |
| Programs of the lesson authors | One lesson page is generated in 11 to 16 s. Teacher-read check in CI 18 s. Other checks 1 to 3 s | 4.5x to 6x and 3.8x |
| Import into an own deck | 29.4 s for 3,000 characters | 3.7x, measured, not built |
| Sources server | 500 words: `verify_words` 50 ms, `inspect_words` 67 ms, `vet_vocabulary` 536 ms. `search_sources` 1.0 to 2.0 s | 2.5x to 10x, prefix lookup over 100x |
| Site build | Page rendering 561 pages in 11 s, own Markdown plugins no measurable cost, data steps 37 and 50 s | Data steps 3x |
| From merge to public page | Median 51 minutes over 88 merges; 46 of them wait for the manual start of the deploy, which takes 5m14s | A decision, not code |
| Bundling | 67 s locally; every build compiles all 387 lessons | 2.8x with a cache, not built |
| CI | 85 to 110 s of collecting before the first repository-wide test | 5x, handed to #3653 |

### KubeDojo

| Area | Measured today | Best found |
|---|---|---|
| Pages on a slow phone | Largest content after 0.8 to 1.3 s, also with math and with 13,692 elements. Layout shift at most 0.08 | Diagrams 13x less blocking on the page with most of them |
| Sidebar and page size | Already limited to the section: 2 to 7 KB compressed. Longest page 100 KB compressed | Nothing |
| Search | 1.0 to 2.0 s per query: a typing pause of 300 ms, then five files that each hold a whole lesson | 2.2x for the first title, not built |
| Dropped connection | Search opens an empty box, diagrams stay source text until a reload | Repair, no brief yet |
| Contents list of a lesson | 211 ms of work on the median lesson, 873 ms on the longest | 7x and 16x |
| Saved progress, scrolling, menus | 71 KB for all 913 lessons. At most one frame over 50 ms. Menu, copy and quiz 15 to 128 ms | Nothing |
| Build | 3m32s: lessons 2m35s, search index 33 s, routes 14 s. With the stored lessons of the pull requests 66 to 90 s | About 3.5x for deploys, a decision |
| Checks | Repeated incidents 112 s, link check 63 s of processor time, site health 14 s | 11x, link check 3.4x (not built) |

## Measured, but not built, and why

- Practice answers with one stored record per event (20x): needs a new storage format for the learner's progress. High risk, a design decision.
- Merge-queue keeper with parallel reads (12.7x with 40 pull requests, about 4x with today's 3): it lands code, so the risk is high and the gain small today.
- Merging and recording of a verdict with parallel reads (3x and 2x): the same reason.
- Telemetry trace (4.3x): few calls a day, and the change touches the check that guards privacy.
- One shared connection to the second server (start 3.3 to 1.3 s in the first shift's prototype). It would also save the cost of opening nearly all of them. The client tells "never reached" from "reply lost" by a line that a shared connection does not print, so the risk is medium to high. Measure the calls again when #3712 and #3715 run in use, then decide.
- Keeping a "yes" to the question whether a server can take a run for five minutes (12x): #3715 already removes a part of the repeats. Measure what is left first.
- Off-screen code blocks of KubeDojo rendered late (2x to 3.6x, long lessons only): finding a word in the page gets three times slower.
- A second visit after a deploy of the lesson site downloads unchanged files again. A service worker saves 88 % of the bytes, less than 2x of the time, and is a new part with its own faults.

## Not measured

- Real phones, Safari and Firefox, screen readers' speed. (Lessons have no typed translation and no speech recognition.)
- Nightly backups, and all live sizes of data. The synthetic sizes are taken from documented counts where they exist.
- The main server itself: its timers, and its metric walks. All real times here come from the second server or from GitHub.
- `scripts/validate`, whole-tree tests and commit hooks of Learn Ukrainian.
