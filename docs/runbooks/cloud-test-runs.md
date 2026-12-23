# Cloud test runs

Workers run only the test files they changed on our machines. Everything larger runs on
GitHub: push and open the pull request. When no pull request is wanted yet, run it on Claude
cloud machines instead (#3283):

```bash
"$LU_PYTHON" -m lu_machinery.ci.cloud_test_run --out "$LU_TASK_SCRATCH/cloud.json" tests/ci tests/review
"$LU_PYTHON" -m lu_machinery.ci.cloud_test_run --out "$LU_TASK_SCRATCH/cloud.json"   # the full suite
```

Push the branch first; a push without a pull request starts no CI. The command tests the pushed
head of the current branch, or of `--branch`. With paths it uses one cloud session, without
paths six, split as in `tests.yml`. It waits, prints one line per finished session and writes one file:

- `commit`, `seconds`, `counts` (passed, failed, error, skipped)
- `failures`: test, outcome and the first line of the reason
- `shards`: per session its ID, times, tool versions, or an `error` with the end of the setup log

Exit codes: 0 all passed, 1 a test failed, 2 refused or not started, 3 a session gave no result.
Never read 3 as a pass. A cloud run is evidence for the author. The CI Gate stays the gate.

## What leaves our machines

Nothing is uploaded. The session clones the public repository from GitHub. The command first
reads the branch from GitHub with every credential switched off, and refuses a repository that
does not answer. Never work around that refusal: a private repository does not go to the cloud.
A session gets no address, credential or network path to our services, and must not be given one.

## How it works

`cloud_test_run.py` starts `claude --cloud` sessions with a small model whose only job is to
repeat one command, `cloud_tests.sh`. That script starts a container of CI's Ubuntu release,
because the session machine has an older Git and PostgreSQL and no bubblewrap. In it, an
ordinary user installs the locked dependencies and a wheel of the commit, then runs pytest with
an empty environment, as `tests.yml` does. When `tests.yml` changes its install or pytest
command, change `cloud_tests.sh` too.

The result comes back through the session log, which keeps only the start of a command's
output. The script therefore prints it compressed in short parts, and the tool joins them.

## When it does not start

| Message | What to do |
| --- | --- |
| `only public repositories run in the cloud` | Use CI. |
| `branch ... is not on GitHub` | Push the branch. |
| `the CLI asks whether to trust this repository` | The owner of the machine answers that question once in an interactive `claude` session. The tool never answers it. |
| `the CLI started no cloud session` | Check `claude auth status`; the account needs cloud sessions and GitHub access. |

## Limits

The website build does not fit the cloud: its content exceeds the 100 MB upload limit and the
release downloads it needs are refused.
