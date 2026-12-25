# Cloud test runs

Workers run only the test files they changed on our machines. Everything larger runs on
GitHub: push and open the pull request. When no pull request is wanted yet, run it on Claude
cloud machines instead (#3283):

```bash
"$LU_PYTHON" -m lu_machinery.ci.cloud_test_run --out "$LU_TASK_SCRATCH/cloud.json" tests/ci tests/review
"$LU_PYTHON" -m lu_machinery.ci.cloud_test_run --out "$LU_TASK_SCRATCH/cloud.json"   # the full suite
```

Push the branch first; a push without a pull request starts no CI. The command tests the pushed
head of the current branch, or of `--branch`. The script that runs there comes from `main`, so any
branch can be tested; to try a change of the script itself, add `--script-branch`. With test files
or folders it uses one cloud session. Without them it runs every `[run]` file of
`tests/machinery_tests.txt` in eight sessions. It waits, prints one line per finished session and
writes one file:

- `commit`, `seconds`, `counts` (passed, failed, error, skipped)
- `failures`: test, outcome and the shortened reason
- `shards`: per session its ID, times, tool versions, or an `error` with the end of the setup log

Two folders take about 5 to 10 minutes, the full suite 10 to 20: a slow session machine can
double one shard's time.

Exit codes: 0 all passed, 1 a test failed, 2 refused or not started, 3 a session did not start or
gave no result; the file then holds the results of the others.
Never read 3 as a pass. A cloud run is evidence for the author. The CI Gate stays the gate.

## What leaves our machines

Nothing is uploaded. The session clones the public repository from GitHub. The CLI could send a
copy of the local repository when GitHub access is missing; the command switches that off
(`CLAUDE_CODE_DISABLE_FEATURE_FLAGS`), so such a run fails to start instead. Managed settings could
switch it on again, so the command refuses to start on a machine that has any. The command first
reads the branch from GitHub with every credential switched off, and refuses a repository that
does not answer. Never work around that refusal: a private repository does not go to the cloud.
A session gets no address, credential or network path to our services, and must not be given one.
The command ignores a cloud environment chosen with `/remote-env` and uses the account's default
one. Keep that default as Anthropic creates it: no variables, no secrets, no extra domains.

## How it works

`cloud_test_run.py` starts `claude --cloud` sessions with a small model whose only job is to
repeat one command, `cloud_tests.sh`. That script starts a container of CI's Ubuntu release,
because the session machine has an older Git and PostgreSQL and no bubblewrap. In it, an
ordinary user installs the locked dependencies and a wheel of the commit, then runs pytest with
an empty environment, as `tests.yml` does. When `tests.yml` changes its install or pytest
command, change `cloud_tests.sh` too.

The result comes back through the session log, which keeps only the start of a command's
output. The script therefore prints it compressed in short parts, and the tool joins them.

## Sessions are used again

Claude Code has no command to archive a cloud session, so this command does not leave a new one
behind each time. It remembers the sessions it started, one small file each below
`cloud-test-sessions/` in the scratch root, and sends the next run into them. It never touches any
other session. A run takes only sessions that no other run is using. A session is not used again when
it gave no whole result, when it could not confirm that its container is gone or when the command was
stopped before it had the result, because its tests may still run. The same holds for one whose file
the scratch cleanup removed. Archive those by hand at claude.ai/code (their names begin with `tests`).

## On the fleet page

The Monitor's Fleet page lists the newest run of each session under "Outside our servers": what it
tested, its state, when it started and the result. The command writes this in one more small file per
session, and the page only reads it; it asks no cloud session. `finished` means that the tests were seen
to have stopped. A run whose command was stopped, or that gave no result in time, shows as running until
its time limit and then as `unknown`: its tests may still run. The page shows only sessions started on
the Monitor's own server, and never one that a person started by hand.

## Record a cloud agent

A cloud session that writes code instead of running tests is a cloud agent. No task record speaks for it, so
whoever starts one records it right after `claude --cloud` printed its session ID:

```bash
"$LU_PYTHON" -m lu_machinery.ci.cloud_agents start --repository machinery --branch claude/cloud-queue \
  --title "Repair the queue" --session session_01AbC --model claude-opus-5-6 \
  --account a --task-id cloud-queue
```

`--branch` is the `claude/…` branch that the session pushes, `--model` the model that writes the code, and
`--task-id` the name in the `X-Agent` line of its commits. `--account` names the Claude account whose allowance it
uses, `--hours` (default 6) its time limit.
Run the command on the Monitor's own server. It writes one small file below `cloud-agents/` in the scratch root and
refuses a private repository and a task name that is recorded already. It asks no cloud session and sends nothing.

The Monitor asks no cloud session either. It reads the branches and pull requests of GitHub at most every 15 minutes,
and the first page tells the last sign of each agent in a group of its own: started and nothing pushed yet, last
pushed, in review, or past its time limit without a pull request. It never says that such an agent is running. An agent leaves the
page when its pull request is merged or closed, or a day after its time limit.

## When it does not start

| Message | What to do |
| --- | --- |
| `only public repositories run in the cloud` | Use CI. |
| `cannot rule out an upload of local files` | Use CI. The message names the managed settings found. |
| `branch ... is not on GitHub` | Push the branch. |
| `the CLI asks whether to trust this repository` | The owner of the machine answers that question once in an interactive `claude` session. The tool never answers it. |
| `session ... may still work on an earlier request` | Start the run again later. If the log of that session can never be read again, delete the one file below `cloud-test-sessions/` in the scratch root that names it; the next run then starts a new session. |
| `the CLI started no cloud session` | Check `claude auth status`; the account needs cloud sessions, and the repository the Claude GitHub App. |

## Limits

Five tests fail there and pass in CI. Any other failure is a finding.

| Tests | Reason |
| --- | --- |
| `tests/test_agent_github_identity.py`: `test_mint_redirect_never_delivers_assertion`, `test_revoke_redirect_never_delivers_token` | The session machine has no IPv6. |
| `tests/test_sibling_git_https.py`: `test_redirect_fails_without_delivering_credential` | The session machine has no IPv6. |
| `tests/dispatcher/test_hands_ssh.py`: `test_placed_exec_names_registered_clone_as_product_root`, `test_placed_claude_exec_opens_only_product_paths_its_registered_clone_declares` | The product refuses to identify a checkout behind a mount, and the container's temporary folder has to be one. |

The website build does not fit the cloud: its content exceeds the 100 MB upload limit and the
release downloads it needs are refused.
