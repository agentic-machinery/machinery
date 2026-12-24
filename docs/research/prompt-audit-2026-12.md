# What our agents read twice, or need not read at all

Date: 2026-12-24 (UTC), measured at `bedc829ee`. For `claude-cto`, for [#3173](https://github.com/agentic-machinery/machinery/issues/3173). This is a list: no rule, skill or clause changes here.

**Result:** three small pull requests take the rules core from 5,122 to 3,388 words. I made all the cuts in a scratch copy and counted that copy. Sections P5, P6, P8 and P9 (Ukrainian sources, approvals, secrets, mission) stay word for word the same. Start with model routing: a worker does not choose models, and the dispatcher already refuses wrong ones.

**The core is only a third of what an agent holds.** Two lists of skills cost almost as much, and shortening them changes no rule (see [Cheaper than any rule](#cheaper-than-any-rule)).

## What an agent holds before its first action

Six Claude workers started between 07:53 and 08:09 UTC today: four in another repository, one in this one, and this session. The totals come from the first model call. The parts are split by their share of characters, so they are estimates.

| Part | Four workers elsewhere, tokens each | Worker in this repository |
| --- | --- | --- |
| Rules core | 13,000 | 12,900 |
| List of skills from Claude Code itself | 10,600 | 7,700 |
| Descriptions of the built-in tools | 9,000 | 8,900 |
| Names of further tools, agent types, start hooks, date and similar | 4,300 | 2,900 |
| The repository's own instruction file | 3,300 | none |
| Our list of 21 shared skills, from the dispatcher | 3,100 | 3,000 |
| Claude Code's own instructions | 2,400 | 2,400 |
| The brief (its 12 standard clauses: 570) | 1,700 | 1,000 |
| Memory instructions | 1,000 | 1,000 |
| Dispatcher's opening text | 600 | 600 |
| **Total, measured** | **48,961 to 49,013** | **40,564** |

This session: 40,645. No driver, CTO, Codex or Gemini session is in the sample.

When I looked, about 20 minutes in, the four workers elsewhere had opened none of seven central pages (`workflow.md`, `critical-rules.md`, `full-send` and others). So a rule that moves from the core to a page is no longer seen by everyone. That sets the order below: first what only drivers need, last what workers need.

## The list: rules core

Reasons: **E** = a hook, the dispatcher or CI enforces it. **T** = said twice; the other place is named. **S** = tells a strong model what it does anyway. **Move** = the named page lacks this or points back to the core for it, so the text must go there in the same pull request. Names in code type are the anchors in [`core.md`](../../agents_extensions/shared/rules/core.md). Words saved are net of the short pointer that stays.

### Pull request 1: choosing models (566 words, to 4,556)

MA = [`model-assignment.md`](../../agents_extensions/shared/rules/model-assignment.md).

| # | What goes | Why, and where it is | Words |
| --- | --- | --- | --- |
| 1 | P2 table: ten rows, "Drive a stream" to "Codex content writing". The security row and both Ukrainian rows stay | T: MA § Worker priority ladder, § Codex routing, § Fleet topology, § Haiku mechanical placement | 136 |
| 2 | "Sol 6.2 @ high … refuse xhigh and max" | E: dispatch refused `gpt-6.2-sol` at `xhigh`. T: MA § Worker resource policy and its "Effort" paragraph | 59 |
| 3 | The Opus, Sonnet and Fable bullet, except "Opus is the only Claude model for Ukrainian" | E: dispatch refused `claude-sonnet-5` as retired. T: MA opening; operator contract item 12 (Fable) | 48 |
| 4 | `p2-retired`: "Grok is closed …", "Haiku takes only typed work …" | E: dispatch refused an untyped Haiku task. T: MA opening (Grok) | 47 |
| 5 | `p2-agy`: "Gemini runs via AGY …" | T: MA § Gemini routing on AGY and its credits paragraph; `critical-rules.md` §4 | 44 |
| 6 | "Luna @ high … and Haiku …" | E: as 4. T: MA § Codex routing | 42 |
| 7 | `p2-cursor` | T: MA § Cursor dispatch and attribution | 35 |
| 8 | `p2-capacity`: "At a limit use …" | T: operator contract item 6; fleet doctrine §10 | 33 |
| 9 | `p2-kimi`: "Retired catalog models are refused …" | E: as 3 (`retired_model_refusal`). T: MA, Kimi paragraph | 29 |
| 10 | `p2-select`: keep where to read, "never lower quality for cost" and "the resolver gives the review seats" | T: MA opening | 27 |
| 11 | `p2-others`: keep "DeepSeek never gets private-repository content or secrets" | T: fleet doctrine §4 | 25 |
| 12 | `p2-glm`: Gemma | T: fleet doctrine §4. Move to MA: "AGY never via OpenRouter" | 24 |
| 13 | `p2-table`: launcher flags | T: MA, Claude interactive default | 17 |

### Pull request 2: what only drivers do, and plain repeats (673 words, to 3,883)

| # | What goes | Why, and where it is | Words |
| --- | --- | --- | --- |
| 14 | `r2-lease`: keep who owns leases, no takeover, forced release only by the operator, the check after compaction, own identity only, and add a pointer to the runbook | T: `docs/runbooks/session-supervisor.md` § Recovery authority (remote leases) and § Dispatch-turn lease recovery (turn claims): two different procedures, so the pointer names both. Codex as alternate driver: `fleet-comms-coordination.md` § Operator launch surface | 107 |
| 15 | `r2-research`: keep one line | T: `workflow.md` § Project Research Registry; `routing-and-dispatch.md` (staggered starts). E: the commit and push hooks check owned paths. Move to the registry section: explain a relevant pointer that went unused; give helpers disjoint paths | 73 |
| 16 | "Load when" at the end, except the Ukrainian and curriculum lines, which stay word for word | T: `task-scoped-reading.md`, which the core's first line names. Move there: `review-merge-cleanup.md`, `worktree-cleanup.md`, `task-quality.md` and `task-lifecycle-closeout.md` | 54 |
| 17 | `p1-brief`: "Loop. …" and "Jobs expected over 15 minutes …". The sentence on briefs stays | T: `drive-epic` § The loop. The jobs sentence contradicts a clause, see below; move it to `routing-and-dispatch.md` for drivers | 64 |
| 18 | `p0-thorough-brave`: keep "State the strongest well-founded recommendation … never instead of a recommendation" | T: word for word in operator contract item 13. S. It has its own order (#12830): ask the operator first | 48 |
| 19 | `r2-fleet`: keep "owns durable messages and jobs", "never review over ACP", "never switch providers silently" | T: `fleet-comms-coordination.md` § Plane modes, § ACP provider transport | 46 |
| 20 | `p3-recheck` | T: operator contract item 3b | 41 |
| 21 | `r2-prompts` | T: `workflow.md` § Pre-dispatch outcome adequacy gate; operator contract item 14 | 33 |
| 22 | `p1-inbox` | T: `drive-epic` § The loop; `fleet-comms-coordination.md` § Two halves | 31 |
| 23 | `p3-dor`: keep "start only with a green card and preflight, and plan input from outside the author's family" | T: operator contract item 3b; `workflow.md` § Mandatory task workflow, steps 1 to 3. Neither names the outside family, so the core keeps it | 22 |
| 24 | `p0-live`: "Agent definitions prove no live dispatch …" to its end | T: `workflow.md` § Don't confuse `claude agents`; `fleet-comms-coordination.md` § Routing observability | 29 |
| 25 | `p7-health`: keep "end on the seat's signal" and "stop on a failed handoff" | T: `workflow.md` § Two-tier handoffs (detector); `fleet-comms-coordination.md` § Standalone contract, point 6 | 28 |
| 26 | `p7-end`: "Supplemental briefs …" to its end | T: `workflow.md` § Two-tier handoffs | 27 |
| 27 | `p3-ac`: "User-visible criteria require …" | T: `workflow.md` § Mandatory task workflow, step 5 | 24 |
| 28 | `r2-root`: "PR CI runs the affected tests, not …" | T: `workflow.md` § Merge policy, item 2. E: CI decides what it runs | 21 |
| 29 | `p0-challenge` | T: `critical-rules.md` §7. S | 16 |
| 30 | "`core-manifest.yaml` maps each …" | T: the opening comment of that file. It helps maintainers, not agents | 9 |

### Pull request 3: landing and cleanup (495 words, to 3,388)

The sentences on approval of the exact head, on a moved head and on failing tests stay as they are.

| # | What goes | Why, and where it is | Words |
| --- | --- | --- | --- |
| 31 | `p4-issues`: all after "lanes send findings via Fleet Comms" | T: `workflow.md` § Work intake. Move there: the four ways to close an issue; cite issues in commits; where review findings and leftover work go | 107 |
| 32 | `p4-head`: "Infrastructure means …" to "… request direction" | E: the publisher keeps a record of one rerun per head and refuses a second. T: `pr-watch.md` § Failing CI; `docs/runbooks/ci-gate.md` (what counts as infrastructure). Move to `pr-watch.md`: no issue or fix task for such a failure; re-enqueue only once the service is back and branch CI is green | 65 |
| 33 | `p4-stream` | T: `workflow.md` § Merge policy (stream membership) and § Work intake | 55 |
| 34 | `p4-reap` | E: the dispatcher removes the worktree when a task settles. T: `workflow.md` § Post-merge cleanup; `drive-epic` § Delivery and done | 47 |
| 35 | `p4-head`: "A cancelled required check …" to "… JUnit artifacts" | E: the merge guard counts `cancelled` as failed. T: `pr-watch.md` § Failing CI. Move there: why not `run-rerun` after a base fix (it tests the old merge commit) | 45 |
| 36 | `p4-order`: "A merge queue also needs …" to "… auto-arm label". Keep "land only with the publisher's `pr-merge`, then confirm MERGED" | E: the merge hook refused a raw merge, `--auto`, `--admin` and a merge without both pins. T: `full-send` steps 7 to 9; `workflow.md` § Merge policy | 36 |
| 37 | `p4-deliver` | E: settlement gives `no_deliverable`. T: `critical-rules.md` §8.3 | 26 |
| 38 | `p4-skip` | T: `workflow.md` § Post-merge cleanup; `drive-epic` § Delivery and done | 25 |
| 39 | `p4-closeout`: keep "close out as `full-send` says" and "never force a removal" | E: the dispatcher runs `merge_closeout` after a merge. T: `workflow.md` § Post-merge cleanup | 20 |
| 40 | `p4-next` | T: `queue-and-capacity.md` § Epic issue ownership cycle, step 4 | 19 |
| 41 | `p4-sweep` | T: `workflow.md` § Post-merge cleanup; `drive-epic` § Delivery and done | 19 |
| 42 | `p4-worktree`: "An explicit `--worktree` path stays within …" | E: dispatch refused a path outside its own directory. T: `dispatch-must-use-worktree.md` § Layout | 16 |
| 43 | `p4-head`: "or retrigger with empty commits. No re-review …; no shielded review" | T: `fleet-comms-coordination.md` § CF thrash ban | 15 |

## The list: shared rules, skills and clauses

These pages load only when a task calls for them, so they rank below the core.

| # | What goes | Why, and where it is | Words |
| --- | --- | --- | --- |
| 44 | `model-assignment.md`: passages repeated word for word inside the file, the longest (90 words) on security paths raising the review risk | T. E: the resolver applies it | up to 563 |
| 45 | Operator contract items 3 and 3a, except the `core.bare` repair | T: `workflow.md` § Merge policy and § Post-merge cleanup; core P3 and P4 | up to 537 |
| 46 | `dispatch-must-use-worktree.md` § MANDATORY in every dispatch brief, except its last paragraph on task IDs | E: the dispatcher creates the worktree, and for structured write briefs only it writes the `X-Agent` and `Task-ID` lines. T: for other briefs, the same page § Required commit trailer; asking before work without a worktree, core `p4-worktree` | 204 |
| 47 | `review-merge-cleanup.md` §6: the example that starts a review and waits | T: `review-loop` steps 3 and 4. A test (`test_drive_epic_review_docs.py`) runs it and must change too | 222 |
| 48 | `dispatch-must-use-worktree.md` § Why this matters, § Enforcement | T: `critical-rules.md` §8.2. The second also says that the page loads in every session, which is no longer true | 157 |
| 49 | `dispatch-must-use-worktree.md` § Post-merge cleanup, except its last sentence | T: `workflow.md`, same title | 64 |
| 50 | Clause LOCAL-TESTS: its last two sentences. "One suite at a time with the normal test slots" stands nowhere else and stays | T: `workflow.md` § Mandatory task workflow (test placement); core `p0-honest` | 9 per brief |
| 51 | Clause BOUNDARY-FACTS | E: the commit and push hooks and settlement check owned paths. T: `full-send` § Ask the CTO | 23 per brief |
| 52 | Clause SIMPLEST-FIRST | T: core `r2-simple` | 16 per brief |

Retired models also cost space everywhere: Kimi and Grok are named 29 times each in the shared pages. One line per retired family in `model-assignment.md` is enough, because dispatch refuses them.

In the skills I read in full (`full-send`, `review-loop`, `drive-epic`, `correct`, `benchmark-checklist`, `blast-radius`, `caveman`), only row 47 qualifies. The new clauses CLASS-FIRST and TEST-PROOF are not listed: they landed this week against known review findings, so measure them first.

## Cheaper than any rule

1. **Do not send our skill list twice.** In all four workers elsewhere, Claude Code already listed the same 21 shared skills that the dispatcher lists: about 3,100 tokens each. Leave the dispatcher's list out when the skills are installed in the target checkout. In this repository they are not, and there the list is needed.
2. **Name the shared folder once.** The full path stands in each of the 21 entries: 3,233 of the list's 8,308 characters.
3. **Leave out Claude Code skills that no worker uses.** Fifteen of them (Word files, phone widgets, a morning brief and the like) take about 4,600 tokens. I did not test how to switch them off.
4. **Drop the anchor comments when the core is delivered.** The 78 comments such as `p2-kimi: M26` serve only our coverage test. They are 320 words, about 700 tokens. The file keeps them; the loader strips them.
5. **Decide on the start pages.** `start.md` (356 words) already exists to replace the core for ordinary workers, behind a switch. All six sessions still got the full core. If the switch is turned on, the three pull requests matter mainly for the CTO, content seats and everyone still on the core.

## Looks enforced, but is not: keep the sentence

- **The `X-Agent` line.** CI in this repository only reports a missing one; the setting that makes it fail is not passed. `core-lifecycle.yaml` names a checking script that does not exist here.
- **Never bare `python`.** The hook stops a command that starts with `python`, but let `cd x && python3 y.py` through.
- **Only the CTO and eggbot open issues.** I found no check of who files one.
- **The branch and queue settings in `critical-rules.md` §8.6.** GitHub applies such settings today, but this text is what tells a maintainer how to set them: no force-push, no bypass for agents, cancel only pull request runs, one pull request per merge group.
- **The clause CLEAN-EXIT.** Settlement keeps a worktree with uncommitted tracked changes, but it archives untracked files and removes the tree. Nothing makes a worker tidy up.

The hooks do carry real weight. The four workers elsewhere had the Python rule in the core and still broke it nine times in 1,151 tool calls; the hook stopped each one.

## Contradictions I met

- Core `p1-brief` says that long jobs run in their own tmux session. The clause NO-TMUX forbids that in every brief.
- The core says effort `high`; the fleet doctrine says `medium` for day-to-day coding; row 46 shows an example with `xhigh`.
- The clause QUIET-MESSAGES asks for a single final report. The brief for this page asked for one per milestone.
- All 86 rules in `core-lifecycle.yaml` had a review date of 22 November. The decision page that the file cites is not in this repository.

## How to do it safely

**Each pull request** changes `core.md`, the pages named under "Move", and `core-manifest.yaml`: 16 anchors disappear, and their entries must point to a rule that stays. The frozen list `core-expected-ids.txt` need not change. Pages that send the reader to a removed part need a new pointer. For pull request 1 these are the CTO skill, `routing-and-dispatch.md`, `model-deltas.md`, `moonshot` and `model-assignment.md`. Changes to rules need the usual designated approval.

**Read both places first.** The first review of this page found seven rows that claimed too much, mostly because the second place holds only part of the rule. I then compared the rows with their second places again and corrected five more. The author of each pull request should do the same, sentence by sentence, on the text of that day.

**One at a time.** The core reaches agents only with an installed release. Release one, wait for about 40 merged pull requests, compare, then send the next.

| Watch | Today | Take it back when |
| --- | --- | --- |
| First review approves | 28 of the last 60 merged pull requests (47%); 2.1 recorded reviews each | under 30% over 40 pull requests |
| Guard hooks refuse a command | 57 in 1,151 tool calls, four workers | twice that rate |
| After 1: dispatch refuses model, effort or task type | not counted separately | clearly more in the week after than in the week before |
| After 2: failed handoffs, stranded leases | not counted | any that a removed sentence would have prevented |
| After 3: merge hook refusals, `no_deliverable`, leftover worktrees | not counted | the same |

Forty pull requests show only a large change: a fall from 47% to 40% could be chance. So also read each rejected review and each refusal for a sentence we removed. One such case is enough to put that sentence back; taking back a whole step is one revert.

**After these three,** the next candidates are the first sentences of `r2-root` and all of `r2-simple`. Both are also in the operator contract (items 2, 8 and 15). Row 52 relies on `r2-simple`, so take one of the two, not both.

## How this was measured

- Words: `wc -w`; every cut was applied by script to a copy of `core.md`, and each old passage had to match exactly once.
- Sessions: sizes and counts from the session logs, never their text. The parts use 2.7 characters per token, the ratio of each whole request.
- "Refused" means that I fed the command to the hook or ran the dispatcher with `--dry-run` today. Other E entries were read in the code and not triggered.
- Repeats: a script looked for runs of nine or more equal words; I then read both places for every core row.
- First reviews: the verdict comments on pull requests from #3380 to #3451.
- Not read in full: `model-assignment.md`, `storage-topology.md`, the role scorecard and the CTO reference pages. More repeats are likely there.
- The prompt audit in the built-in `claude-api` skill was not available to this worker.
