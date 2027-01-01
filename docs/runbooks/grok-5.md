# Grok 5

Grok 5 does coding, second reviews of code and infrastructure, research, recon and advice, and is a member of the
approval council ([#3980](https://github.com/agentic-machinery/machinery/issues/3980)). The fleet calls it `xai-grok5`.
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
| `GROK_UKRAINIAN_REFUSED` | The job kind, the review profile, the language lane, the research family or track, a page or a path is Ukrainian, or the commit it starts from, or the landed commit it is asked to read, changes Ukrainian content. A folder or a glob that reaches such content counts too, and so does a writing order without `--owned-path` in the product or the KubeDojo repository. A path granted during the run is judged the same way. |
| `grok_borrowed_tree_refused` | A run, reading or writing, is sent into an existing tree with `--cwd`. Name the commit with `--pinned-head` or `--branch`. |
| `grok_effort_refused` | A writing job asks for an effort other than medium, or a review, advice or council vote for one other than high. |
| `cursor_auto_outside_coding_task` | Cursor is asked to choose the model itself (`auto`, `default`). It could choose a fast one. |
| `GROK_DISPATCH_ONLY` | Something other than `dispatch --agent grok` starts it. |
| a closed model | Grok 4.7 and older, and Grok 5 while it has no observed name. |

The program's own helpers may run on a faster model, so every run starts with `--no-subagents`.

The text of a brief is not searched for Ukrainian. Whoever writes the order keeps such work away from it.

## Effort

| Job | Effort |
| --- | --- |
| All writing and coding, hard and security code too | medium |
| Second reviews, advice, council | high |

Leave `--effort` out: dispatch takes it from the job kind (`job_routing.yaml`, route `xai-grok5`).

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
