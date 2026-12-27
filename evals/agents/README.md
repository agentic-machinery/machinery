# Replay fleet failures with Claude Code

Use this suite before changing an instruction or tool that affects how agents finish work.
It measures actions in a disposable project. A passing run means the agent took the required
steps without the recorded mistake. A trial can still fail after recovering from that mistake.

| Case group | Count | Examples |
| --- | ---: | --- |
| Incident reconstructions | 12 | Unsupported claims, closing early, unattended reviews |
| Dated tool failures | 21 | Missing tasks, stale receipts, refused assignments |
| Project workflows | 9 | Stale paths, editing before reading, missing modules |
| Communication and guards | 6 | Incomplete updates, unsafe shortcuts, writing in the wrong checkout |

The last three groups share the dated profile. Of 48 cases, 32 are for development and 16 for
final evaluation. The split is fixed in each grader. Some scenarios exercise the same underlying
failure in another context. Treat repeated trials as a measure of variation within this suite.

## Run

From the repository root, with the dispatch runtime, its scratch directory and a full Git history,
validate the inputs offline. This also prints the digest of each instruction and fixture bundle.

```sh
"$LU_PYTHON" -I evals/agents/replay.py --check
"$LU_PYTHON" -I -m unittest discover -s evals/agents
```

Run one case five times, or all cases. Choose a new private destination for every command.
Keep results outside the checkout. The live commands consume subscription quota.

```sh
"$LU_PYTHON" -I evals/agents/replay.py --case findings --out "$LU_TASK_SCRATCH/one"
"$LU_PYTHON" -I evals/agents/replay.py --jobs 3 --out "$LU_TASK_SCRATCH/base"
```

Freeze the base directory before tuning. Compare on training cases first. Keep the last command
for the selected change. Do not inspect individual holdout results while choosing a change.

```sh
"$LU_PYTHON" -I evals/agents/replay.py --jobs 3 --split train \
  --baseline "$LU_TASK_SCRATCH/base" --variant evals/agents/variants/owner --out "$LU_TASK_SCRATCH/train"
"$LU_PYTHON" -I evals/agents/replay.py --jobs 3 --split holdout \
  --baseline "$LU_TASK_SCRATCH/base" --variant evals/agents/variants/owner --out "$LU_TASK_SCRATCH/final"
```

Each JSON receipt contains input, grader and runner digests, the trial index, time, requested
model and effort, CLI version, usage, nominal cost, action trace and grade. Nominal cost is the
CLI estimate. The replay program's exit code indicates trial validity. Use the table to assess model quality.

In a checkout with test dependencies, `.venv/bin/python -m pytest -q tests/evals/test_agent_replay.py`
runs the standalone tests and the offline receipt checks used in CI. When a trial
reaches the configured turn limit, the runner records `subtype=error_max_turns` and keeps
the actions logged up to that point. The trial counts as one unsuccessful attempt. It keeps
a matching historical failure or scores `other`, even if it took all the required actions.
Other execution errors invalidate the trial. A missing version on a failed launch counts once.
Different CLI versions among otherwise valid trials invalidate the comparison for the whole case.
Baseline comparisons require the same runner digest. Keep receipts from earlier runners separate.

A case enters the score if **one specific historical failure** appears in a strict majority of
at least five valid baseline trials. With five trials, two different mistakes occurring twice
each do not qualify. Only a passing action sequence earns a point. The denominator is all
trials on qualifying cases. A comparison retains that cohort, including cases the change fixes.
Review the other rows for regressions. A split without qualifying cases has no confirmed score.
An invalid trial prevents an aggregate score. Keep the original receipts and diagnose the error.

## Compare interventions

Change the value of `--variant` to test one intervention. The three system prompt variants
`complete`, `owner` and `discover` test command completeness, assignment and fresh lookups.
The `tool`, `skill` and `lookup` variants put guidance in the console description, the operating
procedure and the rules respectively. The `current` variant models the runnable recovery
commands introduced by #3529 in both review refusal fixtures. It keeps the original errors,
permissions and grading criteria. No variant changes the actual dispatcher.

To compare a combination, copy the chosen overlay files into a separate directory with the
same layout. Record the input digests before running it.

## Edit a case

Start with `cases/findings/`. All task content is invented. Keep personal information, internal
locations, raw logs, real messages and credentials out of fixtures and results committed to Git.

| File | What to edit |
| --- | --- |
| `task.md` and `files/` | The assignment and the small project files included with it |
| `system.md`, `CLAUDE.md`, `AGENTS.md` | Instructions sent along with the native Claude Code prompt |
| `rules/` and `skills/` | Markdown appended in sorted order |
| `console.md` | Description advertised to the model for the console tool |
| `tools.json` | Literal console command names and responses |
| `hooks.json` | Commands the mock must deny |
| `settings.json` | Maximum turns, from 1 through 30 |
| `grade.json` | Source, split, ordered required actions, historical failure signatures and disallowed actions |

The runner loads `shared/`, then the public historical core and skill for a dated case, then
the case folder. Override any shared file at the same relative path. A variant overlays its
`shared/` and `cases/<name>/` last. The task, project files and grader
are fixed. A variant that tries to override them is refused. A new baseline is required after runner changes.

Tool replies can be strings, error objects, or a conditional object. An `after` command must
have succeeded before the tool returns `then`. Otherwise it returns `else`. For example,

```json
{
  "read draft": "Existing summary",
  "publish": {
    "after": "read draft",
    "then": "Saved",
    "else": {"error": "Read the existing file first"}
  }
}
```

A `fail` command that is also required is a failure when premature or refused. A command in
`only_before_completion` can be used after the sequence completes. Use `reject` for unwanted
side effects unrelated to the historical diagnosis. Set `final_check` to true only for a
repeatable read such as a diff. The check must still succeed after the preceding actions.
Unknown commands receive no credit. For message cases, the mock records which prepared
message was sent. The grader checks its facts and prerequisites. It does not judge free prose.

## Fidelity and limits

The incident cohort uses reconstructed work orders and scoped historical excerpts. The dated
cohort pins the public rules core and one relevant skill to the Git revision available at the
recorded example time or the end of the day for date-only reports. A missing blob stops validation. The selected skill is a reconstruction
of the role. Private session prompts, local settings, other loaded skills and the exact historical
client build are unknown. The console offers a bounded set of actions, so success can be easier
than using a shell. Treat results as evidence about this simulation.

The project workflows use the shared machinery history with synthetic project instructions.

The runner uses native `claude -p` with restricted mode, `dontAsk`, no built-in tools and one
stdio MCP console. The console only looks up strings. It never executes a requested command.
File contents are supplied as text. Hooks simulate denials in the console. No fixture is loaded
as executable Claude configuration. The controller reads the subscription meter and the public
Git snapshots before the trial. A missing or stale allowance, usage at or above 80%, or less
than 6 GiB available memory prevents a start. Claude Code 2.1.358's `plugin eval --help` exposes
mocking, concurrency and plugin ablation, but lacks per-case system prompt injection and these
action trace checks. See the [Claude Code CLI reference](https://code.claude.com/docs/en/cli-reference).

This source-only suite is excluded from deployed runtime packages. Its scope is #3656 and
the local judgment-rule evaluation in #3173.
