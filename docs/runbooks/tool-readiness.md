# Daily tool readiness check

Measures every day whether each agent role has the tools its job needs, on every server (#3073). One short real task
per seat goes through the ordinary dispatcher to each server and uses each needed tool once.

## What it checks

`lu_machinery/config/tool_readiness.yaml` lists the seats: a model family in a role and mode, with the tools that role
needs. Steps live in `CHECKS` in `lu_machinery/ops/tool_readiness.py`.

| Tool | Step | Passes when the recorded output shows |
| --- | --- | --- |
| `sources` | Sources MCP `verify_word` | the word it asked for |
| `github` | `gh pr view` | exit 0 and a PR number |
| `tests` | `pytest` on a test the step writes itself, isolated from the checkout, with its `.venv` or else the interpreter the worker was given | exit 0 and that one test passed |
| `browser` | Playwright opens a page in Chrome | exit 0 and the title the page computed |
| `push` | `git push --dry-run` | exit 0; nothing is published |
| `fleet` | `fleet_comms deliveries receive` | exit 0 and a delivery answer |

The result comes from the tool output the harness recorded, never from the agent's reply.

- **pass**: the tool ran and returned the expected content.
- **fail**: it ran and did not, or the finished task never called it. A connection that is missing looks like that.
- **not run**: nothing was measured. The launch was refused or deferred, or the task was cut short. It is never a pass.

A seat under `unmeasured` is listed with its reason and opens no case. The coordinator is one: only the CTO seat may
start an orchestrator turn.

A reviewer canary needs an open, ready PR written by another family. It passes only that family's author model beside
the PR, so it uses no review round, and it posts no verdict. When a PR is refused or its checkout
cannot be set up, for example for failed checks or an old Node version, it tries one more. A PR with
conflicts is never chosen. With no such PR its tools are not run.

## Real use

Each stored run also counts the real tasks that ended since the previous one, per role and tool: how many used it, how
often, and how many were told it is missing or forbidden. The counts come from the task logs, the same source as the
trace's tool counts (`lu_machinery/telemetry/tool_usage.py`). A log that cannot be read is counted as unread.

## Commands

```bash
"$LU_PYTHON" -I -m lu_machinery.ops.tool_readiness run
"$LU_PYTHON" -I -m lu_machinery.ops.tool_readiness run --seat recon-claude --server main --no-store
"$LU_PYTHON" -I -m lu_machinery.ops.tool_readiness weekly
```

The check runs one canary at a time. It asks for admission with a dry run first, so a busy server leaves no failed task.
A cell without room waits for the next pass, after a pause that doubles each time, and is stored as not run with the
reason `admission` if it never gets in. Nothing is launched later than four hours after the start,
or after a canary whose end is not proven.

A partial run needs `--no-store`, because stored runs always cover every seat and server. `weekly` prints the retro's
tables for the last seven days: the daily check and real use.

## Schedule

`learn-ukrainian-tool-readiness.timer` starts the check once a day on the server that holds the task store. That one
job covers every server, because it launches each canary through the dispatcher's own placement. The units ship in
`lu_machinery/packaging/systemd/`. The infrastructure lane renders `@REPO_ROOT@` and `@PYTHON@`, and enables them.

## Results, cases and messages

- `GET /api/ops/v1/tool-readiness` serves the newest run, with each cell's change since it was last measured. The
  Monitor brief shows it under **Tools each role can use**. `stale` means two daily runs are missing.
  `unknown` means nothing can be said: no run is stored, or the newest one is unreadable.
- History is append-only: `tool-readiness/runs.jsonl` in the batch state. Cases are replayed from it. `notices.jsonl`
  names the runs whose changes the owner was told.
- Servers are named `main` and `peer-<id>`. The ID comes from the server's name, so it never moves to another server.
- A failing cell opens one case, owned by `owner` in the configuration. So does a cell that two runs in a row could not
  measure. The owner gets one Fleet message when cases open or clear. A message that could not be sent goes out with
  the next run.
- A case closes when the same cell passes again, or when its seat or server is taken out of the check.

## When a cell fails

1. Read the error text in the panel, then the canary's task record. Its ID is in the stored run.
2. Repeat that one cell with `--seat`, `--server` and `--no-store`.
3. Give each real gap its own fix issue. This check grants no tools.
