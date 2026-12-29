# Daily tool readiness check

Measures every day whether each agent role has the tools its job needs, on every server (#3073). One short real task
per seat goes through the ordinary dispatcher to each server and uses each needed tool once.

## What it checks

`lu_machinery/config/tool_readiness.yaml` lists the seats: a model family in a role and mode, with the tools that role
needs. Steps live in `CHECKS` in `lu_machinery/ops/tool_readiness.py`.

| Tool | Step | Passes when the recorded output shows |
| --- | --- | --- |
| `sources` | Sources MCP `translate_en_uk` for "book" | its Ukrainian translation |
| `github` | `gh pr view` | exit 0 and a PR number |
| `tests` | `pytest` on a test the step writes itself, isolated from the checkout, with its `.venv` or else the interpreter the worker was given | exit 0 and that one test passed |
| `browser` | Playwright opens a built page at 390 and 1440 in the [sandboxed browser](page-browser.md) | exit 0 and the width each page measured |
| `push` | `git push --dry-run` | exit 0; nothing is published |
| `fleet` | `fleet_comms deliveries receive` | exit 0 and a delivery answer |

The result comes from the tool output the harness recorded, never from the agent's reply.

- **pass**: the tool ran and returned the expected content.
- **fail**: it ran and did not, or the finished task never called it. A connection that is missing looks like that.
- **not run**: nothing was measured. The launch was refused, or the task was cut short. It is never a pass.
- **not checked**: a "not run" whose reason starts with `not_checked:`. There was only no start to give now. The rest of
  the reason is the cause, as the dispatcher's own code where it prints one.

| Cause | Counts as | Case |
| --- | --- | --- |
| An account's usage, pause or limit (`MODEL_HEADROOM*`, `MODEL_PAUSED`, `subscription_meter_defer=*`, `allowance_pacing`, `rate_limited`), a full or loaded server, a full disk, any other deferral (exit 3) | not checked | none |
| No pull request with green checks by another family, or its check turned red (`REVIEW_REQUIRED_CHECK_FAILED`) | not checked | none |
| Unknown model, bad setting, missing rights, any other refusal (`launch_refused`); pull requests or checks that cannot be read (`pull_requests_unreadable`); setup or window cut-offs | not run | none (visible as not measured; `UNCHECKED` after a day) |
| The tool failed or was never called | fail | at once |

A seat under `unmeasured` is listed with its reason and opens no case. The coordinator is one: only the CTO seat may
start an orchestrator turn. A seat on a helper-only model (Haiku) declares its `task_family`; without one the dispatcher
refuses every start.

A reviewer canary needs an open, ready PR written by another family, with every check green. It looks
at the 20 newest and reads their checks just before the start. It passes only that family's author model beside
the PR, so it uses no review round, and it posts no verdict. When a PR is refused or its checkout
cannot be set up, for example for an old Node version, it tries one more. A PR with
conflicts is never chosen. With no such PR its tools are not checked.

## Commands

```bash
"$LU_PYTHON" -I -m lu_machinery.ops.tool_readiness run
"$LU_PYTHON" -I -m lu_machinery.ops.tool_readiness run --seat recon-claude --server main --no-store
"$LU_PYTHON" -I -m lu_machinery.ops.tool_readiness weekly
```

The check runs one canary at a time. It asks for admission with a dry run first, so a server that is already full leaves
no failed task (a competing launch taking the last slot in between still leaves one refused record; tracked in #3132).
A cell that is not checked is not asked again that day: the next daily run tries it. Nothing is launched later than four
hours after the start, or after a canary whose end is not proven.

A partial run needs `--no-store`, because stored runs always cover every seat and server. `weekly` prints the retro's
table for the last seven days.

## Schedule

`learn-ukrainian-tool-readiness.timer` starts the check once a day on the server that holds the task store. That one
job covers every server, because it launches each canary through the dispatcher's own placement. The units ship in
`lu_machinery/packaging/systemd/`. The infrastructure lane renders `@REPO_ROOT@` and `@PYTHON@`, and enables them.

## Results, cases and messages

- `GET /api/ops/v1/tool-readiness` serves the newest run, with each cell's change since it was last measured and its
  `last_measured_at` timestamp (shown as the date or "never" for unmeasured cells). The Monitor brief shows it under
  **Tools each role can use**, naming failed tools (and open cases) apart from unmeasured ones. `stale` means two daily
  runs are missing. `unknown` means nothing can be said: no run is stored, or the newest one is unreadable.
- History is append-only: `tool-readiness/runs.jsonl` in the batch state. Cases are replayed from it. `notices.jsonl`
  names the runs whose changes the owner was told.
- Servers are named `main` and `peer-<id>`. The ID comes from the server's name, so it never moves to another server.
- Only a failing cell (`fail`) opens a case, owned by `owner` in the configuration. Unmeasured runs (`not_run`,
  including `not_checked:` and refused starts) open no case and never close an open failure case. Closing a case never
  reads as a pass.
- Legacy cases that the pre-#3973 two-miss rule opened without a real failure are closed on replay with their
  `never_measured:<cause>` (or `no_longer_checked`) reason; on the next stored run after deployment, `record_run` sends
  the owner one combined `CLEARED` message for all of them.
- The owner gets one Fleet message for a run that changes something, with one line for each cause: the cause, the number
  of cells and where. `UNCHECKED` names cells without a measurement for more than a day (when no failure case is open).
  It is said once, until the cell is measured again. A message that could not be sent goes out with the next run.
- A case closes when the same cell passes again or leaves the check. Any number of unmeasured runs after a failure
  leaves the case open. A returning cell after removal starts fresh without reopening an earlier failure.
  Ties in `finished_at` follow storage order. A late run that changes the decision gets its own notice; earlier notices
  stay unchanged.

## When a cell fails

1. Read the error text in the panel, then the canary's task record. Its ID is in the stored run.
2. Repeat that one cell with `--seat`, `--server` and `--no-store`.
3. Give each real gap its own fix issue. This check grants no tools.
