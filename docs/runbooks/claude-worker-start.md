# What a Claude worker's first request leaves out

A Claude worker that writes starts without two things it never used. The settings are in
[`dispatcher/providers/claude.py`](../../lu_machinery/dispatcher/providers/claude.py), function `build`.

| Left out | How | Saves |
| --- | --- | --- |
| The 15 skills that Claude Code copies from the claude.ai account | `--settings '{"syncClaudeAiSkills":false}'`, default account only | 3,775 tokens |
| The tool `ReportFindings` | its name in `--disallowedTools` | 940 tokens |

Everything else stays: our own skills, Claude Code's other skills, all other tools and the worker's memory.

## Who gets it

| Run | Copied skills | `ReportFindings` |
| --- | --- | --- |
| Write worker, default account | removed | removed |
| Write worker, any other account | never had them: its setting sources omit `user` | removed |
| Read-only run | never had them | never had it: `--tools` names six tools |
| Coordinator turn, CTO seat | unchanged | unchanged |

The setting does not delete the copied skills from the login directory, so other sessions still see them.

## Measured

Claude Code 2.1.358, Opus 5.6, 2026-12-24. Tokens in the first request of one test worker, started with the command that
`build` returns and a one-line prompt. A real worker also gets the rules core and its brief, the same before and after.

| Run | Before | After |
| --- | --- | --- |
| Write, default account, this repository | 31,899 | 27,185 |
| Write, default account, checkout with our 37 skills installed | 24,173 | 19,455 |
| Write, account `b`, this repository | 28,470 | 27,531 |
| Read-only | 37,000 | 37,000 |

In the second row the two lists differ by exactly the 15 copied skills and the one tool.

## Tried and dropped: memory

`CLAUDE_CODE_DISABLE_AUTO_MEMORY=1` works, and saves 10,362 tokens in this repository. It is not set. It also removes
the index of lessons from earlier work, and workers use that: 166 of 331 dispatched sessions from the four days before the
measurement wrote to it. The [prompt audit](../research/prompt-audit-2026-12.md) (row 4) counted 2 writes in 28 sessions.

## Check it again

Do this after a Claude Code update, or when a worker misses a skill or a tool. Start one worker and read its stream: the
`init` event lists `tools` and `skills`, and the `usage` of the first `assistant` event gives the tokens (`input_tokens`
plus both cache counts). In the session log, the `skill_listing` attachment holds the names the model saw.

To take it back, revert the change in `build`; nothing is stored elsewhere.
