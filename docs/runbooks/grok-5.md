# Grok 5

Grok 5 does coding, second reviews of code and infrastructure, research, recon and advice, and is a member of the
approval council. As a coordinator it is on trial ([#3980](https://github.com/agentic-machinery/machinery/issues/3980)). The fleet calls it `xai-grok5`.
That is our own name. xAI's name for it is entered in one place once a real run has shown it.

## The day the access opens

Until then every start is refused with a message that names this page, and the council has its three other members.

1. Ask the program for its models, on the server that holds the Grok sign-in. This uses no model:

   ```bash
   grok models
   ```

   Take the line of Grok 5 that has no `fast` in it. If there is none, stop: the access is not open.
2. Run one small real job in an empty folder, outside every repository, and read the name the run reports:

   ```bash
   DIR=$(mktemp -d); cd "$DIR"
   printf 'Write add.py with add(a, b) and a test, then run the test.\n' > brief.txt
   grok --prompt-file brief.txt --output-format streaming-messages-json --no-alt-screen --no-subagents \
     --effort medium --permission-mode bypassPermissions --always-approve -m '<name from step 1>' > run.jsonl
   jq -c 'select(.modelUsage) | .modelUsage | keys' run.jsonl
   ```

   Exactly one name must come back, without `fast`. More than one, or none: do not go on, report it on the ticket.
   Never print or copy the sign-in file of the program.
3. Enter both names in `lu_machinery/config/model_catalog.yaml`, at `models.xai-grok5`. It is the only line to change:

   ```yaml
   observed_name: {selector: "<name from step 1>", reported: "<name from step 2>"}
   ```

   A name with `fast` in it, or one that another model has already, does not load.
4. Land that line like every change and install the release on each server that starts Grok.
5. Start the first real order, and compare the model in its record with the name from step 2:

   ```bash
   "$PY" -I -m lu_machinery.dispatch dispatch --agent grok --model xai-grok5 --mode workspace-write \
     --job-kind everyday_code --task-id <id> --prompt-file <brief> --owned-path <path> --worktree
   ```

To close it again, set `observed_name: null`. Everything above goes back to the refusal; recorded work keeps its name.

## What is refused, and where

| Refusal | When |
| --- | --- |
| `FAST_MODEL_REFUSED` | The model name has `fast` in it, on the Grok program or on Cursor. Dispatch, the older runner and the provider each check it. The catalog, the agent defaults and a Cursor pin cannot name one. |
| `fast_model_reported` | The run's own record names a fast variant, on the Grok program or on Cursor. The run has failed, whatever it replied, and a merged pull request does not change that. |
| `GROK_UKRAINIAN_REFUSED` | The job kind, the review profile, the language lane, the research family or track, a page or a path is Ukrainian, or the commit it starts from, or the landed commit it is asked to read, changes Ukrainian content. A folder or a glob that reaches such content counts too, and so does a writing order without `--owned-path` in the product or the KubeDojo repository. A path granted during the run is judged the same way, and so is every order that a Grok run gives to another model. |
| `grok_borrowed_tree_refused` | A run, reading or writing, is sent into an existing tree with `--cwd`. Name the commit with `--pinned-head` or `--branch`. |
| `grok_effort_refused` | A writing job asks for an effort other than medium, or a review, advice or council vote for one other than high. |
| `cursor_auto_outside_coding_task` | Cursor is asked to choose the model itself (`auto`, `default`). It could choose a fast one. |
| `orchestrator_area_refused` | It is sent to coordinate an area that `orchestrator_seats.grok.areas` does not name. |
| `GROK_DISPATCH_ONLY` | Something other than `dispatch --agent grok` starts it. |
| a closed model | Grok 4.7 and older, and Grok 5 while it has no observed name. |

The program's own helpers may run on a faster model, so every run starts with `--no-subagents`.

The text of a brief is not searched for Ukrainian. Whoever writes the order keeps such work away from it.

## Effort

| Job | Effort |
| --- | --- |
| All writing and coding, hard and security code too | medium |
| Second reviews, advice, council | high |
| Coordinator turns | low |

Leave `--effort` out: dispatch takes it from the job kind (`job_routing.yaml`, route `xai-grok5`).

## Council

Grok 5 is the fourth member of the approval council ([rule](../../agents_extensions/shared/rules/operator-expectations.md), item 12).
While it is closed, out of allowance or down, the other three decide under the same rule. Its vote is a read-only run:

```bash
"$PY" -I -m lu_machinery.dispatch dispatch --agent grok --model xai-grok5 --mode read-only \
  --job-kind council --repo machinery --task-id <id> --prompt-file <brief> --worktree
```

## Second reviews

Grok 5 reads real pull requests beside the reviewer of record. Its verdict does not count and is not recorded. After the
first 20 readings the CTO decides whether its reviews can become reviews of record; until then `formal_review_eligible` stays false.

1. Put `MEASURE: xai-grok5 until 20 samples` in the briefs of the next code and infrastructure pull requests, in the order
   they come, without choosing. Leave out pull requests that Grok wrote and those with Ukrainian content, which dispatch
   refuses by itself.
2. Start it together with the reviewer of record, on the same first review head and with the same brief, and write in both
   briefs: "Another reader works on this head. Do not open the reviews and comments of the pull request." Show neither
   the findings of the other.

   ```bash
   "$PY" -I -m lu_machinery.dispatch dispatch --agent grok --model xai-grok5 --mode read-only --research-role advisory \
     --pinned-head <head> --repo <key> --task-id <id> --prompt-file <brief> --worktree
   ```

   The brief names the pull request and its base commit. Give no `--pr` and no review flag.
3. When both are done, check every finding of both against the code, as for any review. A finding is real if it would be
   labelled `fixed`, and wrong if it would be labelled `wrong` or `invented`.
4. Put one line in the body of the pull request, and bring it up to date when it lands:

   ```text
   GROK5-READING: pr=<number> head=<first 12> real=<n> only_grok=<n> missed=<n> wrong=<n> both_missed=<n> minutes=<n>
   ```

| Field | Counts |
| --- | --- |
| `real` | Real faults that Grok 5 found |
| `only_grok` | Of these, the ones that the reviewer of record did not find |
| `missed` | Real faults that the reviewer of record found and Grok 5 did not |
| `wrong` | Findings of Grok 5 that are not true |
| `both_missed` | Real faults of this head that came out later: in a later round, in CI or after landing |
| `minutes` | `duration_s` of its task record, divided by 60 |

List the faults of `only_grok` and `both_missed` below the line, one sentence each. They show whether the two readers
have the same blind spots. All readings so far, for each repository:

```bash
gh pr list --repo agentic-machinery/machinery --state all --limit 200 --search '"GROK5-READING" in:body' \
  --json body --jq '.[].body | split("\n")[] | select(startswith("GROK5-READING: pr="))'
```

## Coordinator on trial

Grok 5 may coordinate KubeDojo for three days, English parts only. The Ukrainian pages and everything that decides about
them stay with the Claude coordinator. One lease serves the stream, so the two never coordinate at the same time.

1. The CTO starts each turn ([how turns work](../../agents_extensions/shared/skills/drive-epic/references/orchestrator-turn.md)):

   ```bash
   "$PY" -I -m lu_machinery.dispatch dispatch --agent grok --model xai-grok5 --mode orchestrator --stream epic:13636 \
     --repo kube-dojo --initiator claude-cto --hard-timeout 7200 --task-id turn-<slug> --prompt-file <brief> --worktree
   ```

2. The brief says: English parts only. Dispatch refuses an order for Ukrainian content and a writing order without paths.
3. Keep each turn within two hours. Nothing measures yet how full its context is, so no watchdog asks it to hand over.
4. After each turn of Grok, and for the Claude coordinator's turns of the three days before, the CTO writes one line as a
   comment on [#3980](https://github.com/agentic-machinery/machinery/issues/3980):

   ```text
   COORDINATOR-TURN: seat=<grok|claude> turn=<task id> orders=<n> corrected=<n> calls=<n> waiting=<n> landed=<n> claims=<n> wrong=<n>
   ```

| Field | Counts |
| --- | --- |
| `orders`, `corrected` | Tasks it started, and those whose order had to be changed or sent again because the order was wrong |
| `calls`, `waiting` | Its tool calls, and those that only wait or ask for a status: `seat-wait`, `dispatch wait`, `dispatch status`, `sleep` |
| `landed` | Pull requests of its tasks that landed |
| `claims`, `wrong` | Checkable statements in its reports, and those that the repository or GitHub shows to be wrong |

Compare the shares, not the sums: corrected of orders, waiting of calls, wrong of claims, and the cost for each landed pull
request. The daily coordinator report has the tokens of each turn. Use the same kind of work and about the same number of turns.
The router offers Grok for no coordinator job during the trial.
Another area follows only when its shares are about as good or better: add it to `orchestrator_seats.grok.areas`, and its
slot to `area_assignments.yaml` and `terminal_abandon_succession.yaml` if missing. An area with Ukrainian content is never added.

## The shared allowance

One subscription serves the fleet and the Grok bot. It fills up each Tuesday at 06:49 UTC. A fleet run waits while only
`owner_reserve_pct` of it is left (`pool_pace.yaml`, 15 percent), so that the bot keeps working. The bot never waits. When
nobody can read the meter, nothing is held back: the last reading counts until its own reset.

Prepared work (`--when expiring`) does not take Grok jobs: its sweep starts jobs by account, and Grok has only one.

## The Ukrainian trial

Grok 5 gets no Ukrainian work. To find out how well it reads, the CTO seat can open one single task for it:

```bash
"$PY" -I -m lu_machinery.dispatch dispatch --agent grok --model xai-grok5 --mode read-only --initiator claude-cto \
  --ukrainian-trial 'AC-05, page 1 of 5' --job-kind ukrainian_review --task-id <id> --prompt-file <brief> --worktree
```

- It is read-only, needs a task ID and a reason, and the reason is in the task record as `ukrainian_trial`.
- It starts only from the CTO seat and outside any task. With a review flag (`--pr`, `--risk`, `--review-profile` and the
  like, or `--branch`) it is refused, so it can never become a review of record. The router never offers it.
- It runs on the main server only, never on another one.
- The Sources server is there under the name `sources-relay`, for reading only. Without it the run does not start. Other
  Grok runs do not get the server.
- It runs at high. For a text to be compared, give `--effort medium`: the text comes back as the reply, not as a file.

Name in the brief the commit and the files, and do not show it the other reader's findings.
