# What our agents read twice, or need not read at all

Date: 2026-12-24 (UTC), measured at `bedc829ee`. For `claude-cto`, for [#3173](https://github.com/agentic-machinery/machinery/issues/3173). This is a list: no rule, skill, clause or setting changes here.

**Result:** leave the rules core alone, except for one table. The easy savings are elsewhere: about 9,200 of the 49,000 tokens that a Claude worker holds before its first action (19%) are lists and tools that nobody used, or that arrive twice. Removing them changes no rule. Start with three settings in one file (6,100 tokens).

## What an agent holds before its first action

Six Claude workers started between 07:53 and 08:09 UTC today: four in the product repository, one in this one, and this session. The totals come from the first model call. The parts are split by their share of characters, so they are estimates.

| Part | Four workers elsewhere, tokens each | Worker in this repository | Can something go? |
| --- | --- | --- | --- |
| Rules core | 13,000 | 12,900 | One table, see below |
| List of skills from Claude Code | 10,600 | 7,700 | Yes, row 1 |
| Descriptions of the built-in tools | 9,000 | 8,900 | One tool, row 3 |
| Names of further tools, agent types, start hooks, date and similar | 4,300 | 2,900 | Not studied in detail |
| The repository's own instruction file | 3,300 | none | No: already short, mostly links and commands |
| Our list of 21 shared skills, from the dispatcher | 3,100 | 3,000 | Yes, row 2 |
| Claude Code's own instructions | 2,400 | 2,400 | Not ours |
| The brief (its 12 standard clauses: 570) | 1,700 | 1,000 | 48 words, row 6 |
| Memory instructions | 1,000 | 1,000 | Yes, row 4 |
| Dispatcher's opening text | 600 | 600 | No |
| **Total, measured** | **48,961 to 49,013** | **40,564** | |

This session: 40,645. No driver, CTO, Codex or Gemini session is in the sample. "Used" below refers to the 28 dispatched Claude sessions that were active on this server since 23 December, 08:00 UTC.

## The list: before the first action

Reasons: **twice** = it arrives two times; **unused** = no session needed it.

| # | What goes | Why | Tokens per start |
| --- | --- | --- | --- |
| 1 | The 15 skills that Claude Code copies from the claude.ai account (Word files, phone widgets, a morning brief and the like) | Unused: 0 of 28 sessions called one. The documented setting `syncClaudeAiSkills: false` stops the copying | 4,100 |
| 2 | The dispatcher's list of shared skills, when the target checkout already has them installed. One line with the shared folder stays, because the release may be newer than the installed copy | Twice: in all four workers elsewhere both lists named the same 21 skills | 3,100 |
| 3 | The tool `ReportFindings` | Unused: 0 of 28. Our reviews answer in our own format, and the prompt for sealed reviews even forbids it | 1,000 |
| 4 | Claude Code's memory instructions, for dispatched workers only | Nearly unused: 2 writes in 28 sessions, and two small files in the whole memory store. A worker's lasting record is its pull request and hand-off | 1,000 |
| 5 | In this repository, where the list of row 2 must stay: the full folder path in each of its 21 entries. Name it once | Twice: 3,233 of 8,308 characters | 1,200 |
| 6 | Clauses: SIMPLEST-FIRST (core `r2-simple`), BOUNDARY-FACTS (the commit and push hooks check it; `full-send` § Ask the CTO), and the last two sentences of LOCAL-TESTS (`workflow.md` § Mandatory task workflow; core `p0-honest`) | Twice | 100 |

Rows 1, 3 and 4 fit in one file, [`dispatcher/providers/claude.py`](../../lu_machinery/dispatcher/providers/claude.py), which builds the start command: a setting in `--settings` (row 1), a name in `_BACKGROUND_DENIES` (row 3) and the variable `CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` (row 4). That list already denies four tools by name, and those four were absent from the start of all 28 sessions. I did not try rows 1 and 4, and skills that were already copied may stay listed. The first request of one test worker shows whether it works.

## The rules core: leave it

The core was cut twice on purpose, each time rule by rule:

- **30 September:** 655 obligations in the old rules became one file that [states each rule once](https://github.com/learn-ukrainian/learn-ukrainian.github.io/pull/9258), with 344 of them. An audit put back 142 clauses that the first drafts had lost.
- **22 December:** [#3242](https://github.com/agentic-machinery/machinery/pull/3242) took it from 5,695 to 5,092 words. The [table on #3220](https://github.com/agentic-machinery/machinery/issues/3220#issuecomment-7965394556) gives the reason for every rule. The first drafts had lost 14 obligations; all came back. The closing note there: what is left "states rules that no tool enforces and no other page holds".

My own first draft of this page confirms that. It listed 43 cuts in the core, and seven of them would have lost part of a rule. Even a rule that also stands on another page earns its place: only 10 of the 28 sessions opened `workflow.md`, and 1 opened `critical-rules.md`.

**One step is left, and it is now due.** #3220 named it: the model table in P2 can become a pointer to [`model-assignment.md`](../../agents_extensions/shared/rules/model-assignment.md) once #3262 has landed, which it did on 23 December. Ten rows can go, "Drive a stream" to "Codex content writing": 136 words. A worker does not choose models, and dispatch refuses retired ones. The security row and both Ukrainian rows stay.

## Shared rules and skills outside the core

They have 99,515 words, up from 95,097 [a month ago](claude-code-creator-guide-2026-12.md). They load only when a task needs them, so cutting them helps only the sessions that open them.

**Where the growth is:**

- **Start pages, 3,595 words** (`start.md`, `coordinator.md`, `reviewer.md`, `short-rules.md`, `start-map.md`). Most of the month's growth. They were written to replace the core, behind a switch, and none of the six sessions got one. Decide: switch them on for one role and measure, or delete them. Keeping both means two texts of the same rules.
- **`storage-topology.md`, 1,821 more words.** One section, "Sources store generations" (1,950 words), describes the inner workings of one tool. The ban on writing by hand belongs in the rule, the rest in a runbook.
- **New skills:** `test-prune` (2,734), `verify-ukrainian` (1,657), `moonshot` (1,083), `catch-up` (568). New work, not repeats; I propose nothing.

**What is said twice.** Little is repeated word for word: about 1,200 words in 82 pages, almost half of it inside one page.

| # | What goes | Why, and where it is | Words |
| --- | --- | --- | --- |
| 7 | `model-assignment.md` (15,368 words, the largest page): passages repeated inside the file, the longest (90 words) on security paths raising the review risk | Twice; the resolver applies it | up to 551 |
| 8 | Operator contract items 3 and 3a, except the `core.bare` repair | Twice: `workflow.md` § Merge policy and § Post-merge cleanup; core P3 and P4 | up to 537 |
| 9 | `review-merge-cleanup.md` §6: the example that starts a review and waits | Twice: `review-loop` steps 3 and 4. A test (`test_drive_epic_review_docs.py`) runs it and must change too | 222 |
| 10 | `dispatch-must-use-worktree.md` § MANDATORY in every dispatch brief, except its last paragraph on task IDs | The dispatcher creates the worktree, and for structured write briefs it writes the `X-Agent` and `Task-ID` lines. For other briefs, twice: same page § Required commit trailer; core `p4-worktree` | 204 |
| 11 | The same page, § Why this matters and § Enforcement | Twice: `critical-rules.md` §8.2. The second also says that the page loads in every session, which is no longer true | 157 |
| 12 | The same page, § Post-merge cleanup, except its last sentence | Twice: `workflow.md`, same title | 64 |

**Retired models.** `model-assignment.md` still names Kimi 28 times and Grok 20 times. Dispatch refuses the retired families, so one line for each is enough.

## Looks enforced, but is not: keep the sentence

- **The `X-Agent` line.** CI in this repository only reports a missing one; the setting that makes it fail is not passed. `core-lifecycle.yaml` names a checking script that does not exist here.
- **Never bare `python`.** The hook stops a command that starts with `python`, but let `cd x && python3 y.py` through.
- **Only the CTO and eggbot open issues.** I found no check of who files one.
- **The branch and queue settings in `critical-rules.md` §8.6.** GitHub applies such settings today, but this text tells a maintainer how to set them.
- **The clause CLEAN-EXIT.** Settlement keeps a worktree with uncommitted tracked changes, but it archives untracked files and removes the tree. Nothing makes a worker tidy up.

The hooks do carry real weight. The four workers elsewhere had the Python rule in the core and still broke it nine times in 1,151 tool calls; the hook stopped each one.

## Contradictions: repair these, do not cut

- **Long jobs.** Core `p1-brief` says that they run in their own tmux session. The clause NO-TMUX forbids that in every brief. Proposal: the core sentence applies to drivers only.
- **Effort.** The core says `high`; the fleet doctrine says `medium` for day-to-day coding; `dispatch-must-use-worktree.md` shows an example with `xhigh`. This needs a decision, see [the creator guide, change 2](claude-code-creator-guide-2026-12.md#2-try-medium-effort-for-everyday-claude-coding).
- **Messages.** The clause QUIET-MESSAGES asks for a single final report. The brief for this page asked for one per milestone. Proposal: add "unless the brief says otherwise".
- **Review dates.** All 86 rules in `core-lifecycle.yaml` were due for review on 22 November.

## The first three pull requests, and how we would see harm

1. **Worker start** (rows 1, 3 and 4): three settings in one file. About 6,100 tokens per Claude worker that writes; read-only runs already start with a short, fixed list of tools.
2. **Dispatcher's skill list** (rows 2 and 5): 3,100 tokens elsewhere, 1,200 here.
3. **Model pages:** the table in core P2 becomes a pointer, and `model-assignment.md` loses its repeats and most of its history (row 7). This one changes rule text and needs the usual designated approval.

One at a time, each in its own release, then compare after about 40 merged pull requests:

| Watch | Today | Take it back when |
| --- | --- | --- |
| Tokens at the first model call | 49,000 elsewhere, 40,600 here | they do not fall as listed: the change does not work |
| A worker asks for a missing skill or tool | not counted | any case where it was needed |
| First review approves | 28 of the last 60 merged pull requests (47%); 2.1 recorded reviews each | under 30% over 40 pull requests |
| After 3: dispatch refuses model, effort or task type | not counted separately | clearly more in the week after than in the week before |

Forty pull requests show only a large change: a fall from 47% to 40% could be chance. So also read each rejected review for something we removed. Taking back a step is one revert.

## How this was measured

- Words: `wc -w`, all Markdown files under `agents_extensions/shared`. Repeats: runs of 12 or more equal words outside the core, then both places read.
- Sessions: names, sizes and counts from the session logs, never their text. Tokens per part use 2.7 characters per token, the ratio of each whole request. "Opened" means that a tool call named the page.
- The setting in row 1: Claude Code's documentation on [skills](https://code.claude.com/docs/en/skills); in row 4, on [memory](https://code.claude.com/docs/en/memory).
- Hook claims: I fed sample commands to the hooks and ran the dispatcher with `--dry-run`.
- First reviews: the verdict comments on pull requests from #3380 to #3451.
- Not read in full: the second half of `model-assignment.md`, the new skills and the CTO reference pages.
- The prompt audit in the built-in `claude-api` skill was not available to this worker.
