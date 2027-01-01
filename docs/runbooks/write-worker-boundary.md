# Read-only review boundary (#423)

A dispatched `workspace-write` worker runs like the CTO seat (operator order NO-WORKER-SANDBOX-1115):
as the dispatching user, in its own dispatch worktree, with its provider's normal login, normal
network and its normal `git` and `gh`. It fetches, reads GitHub, pushes, opens and lands its PR
(confirming `MERGED` and leaving its worktree clean; the supervisor removes the worktree and runs
`merge_closeout` at settlement per `full-send` step 10). What still holds it: the dispatch worktree and the
owned-path check, the Git hooks and the pre-push secret scan, `X-Agent` trailers, independent review
and the merge queue. The shell-command write guard stays as an accident tripwire
(decision GUARD-TRIPWIRE-1113).

## Workers that test lessons

Add one fleet key and its lowercase GitHub slug to
[`no_admin_repositories.json`](../../lu_machinery/config/no_admin_repositories.json) per lesson repository.
Both hosts use the list shipped with their dispatcher. A missing or invalid list stops worker startup.
Orchestrator turns are exempt. Existing processes keep their original privileges until they exit.

The supervisor and the peer unit each set and verify Linux
[`no_new_privs`](https://docs.kernel.org/userspace-api/no_new_privs.html) before launching a provider.
Children inherit it through fork and exec, so sudo cannot acquire root and setgid helpers such as
crontab cannot acquire their spool group. The dispatcher refuses a failed check. An older peer
rejects the new request field. A current peer checks its registered origin even for older requests.
Upgrade both dispatchers before relying on this protection.

The provider receives no user bus or SSH agent address. Writers get a task-local tmux socket
directory and AGY runs its own embedded server. The supervisor retains access to manage its scope.
An independent service starts a separate process tree. Reconstructed bus addresses, an explicit
tmux socket, another running server, a writable scheduled job, or SSH with a separate login to
either host can still run commands outside this protection. This guards against accidental sudo.

On the first Claude, Codex and AGY workers on each host, check that a tool shell reports
`NoNewPrivs: 1` in `/proc/self/status` and that `sudo -n true` fails because of that flag.
Check the normal sandbox, a project test, commit and branch push, then confirm scope accounting
and cleanup. Stop lesson testing if any tool shell lacks the flag.

The filesystem boundary below covers read-only review dispatches.

For a workspace-write task, put the absolute project interpreter path in the brief. The dispatcher
exports the configured path as `LEARN_UKRAINIAN_PYTHON` to the provider. Run tests from the worktree
with that interpreter, for example `"$LEARN_UKRAINIAN_PYTHON" -m pytest -q <test-file>`.
Write worktrees leave `.venv` unlinked because a worktree-local install could modify the shared
project environment.

## Check a worker brief before dispatch

Run the intended `dispatch` command with `--dry-run`. Exit 2 lists the brief defects together.
On success the plan shows the start commit, account choice and `brief_gate.appended_clauses`.
Neither result starts a worker or creates a task, worktree or branch; the base may be fetched.
Remove the flag to launch the same request.
A dry run also runs the start checks: account and rate limits, the origin, a taken path or branch,
a borrowed tree, a queued id, what an earlier never-started run of the id left (by the checks its removal
runs), the review budget and required checks, and the target server's models and accounts.
It holds no slot, so a server that fills up afterwards can still refuse the start.

Use a separate line for each field. Keep instructions outside fenced examples and
leave a blank line after a blockquote so Markdown ends the quote before the next field.
For example, a write with `--task-id example`,
`--agent codex` and ownership of both files and the test manifest might say

```text
Card: #42
Full-send. Fix the reader and cover the malformed record.
Test path: tests/test_reader.py
```

* Leave out `X-Agent`, `Task-ID` and `New path`. The dispatcher writes them from its own
  flags and the planned Git tree: an owned path absent there is a new path. It corrects a
  line that disagrees and names each change on stderr, so check that output for a
  misspelled path. Only an added file name with brackets still needs its `New path` line.
* Give every file or directory as a literal repository-relative `--owned-path`. Declare
  removals with `Delete path`. The
  dispatcher checks the planned Git tree, including symlinks and submodules. Include
  matching tests, generated outputs, the test manifest for test additions or removals,
  and the packaging and release registries for shared resources. Tracked route names
  with brackets are literal. A declaration never grants ownership.
* Use `Full-send`, `Full-stop`, a `Delivery` field or a publish branch. Continuing a PR
  requires its branch: `--base origin/main --branch <PR head branch>`. A `--base` that is an
  open PR's head, or a `--cwd` tree on that branch, is refused with `publish_branch_required`. A write on a PR whose next head
  could get no review is refused with `REVIEW_BUDGET_EXHAUSTED`: continue in a fresh PR on
  the CTO's order, or ask the CTO for one more round. For read-only file requests specify inline delivery in the reply
  or a task artifact destination. Findings and file references can use the normal reply.
  Stage inputs in the receiving task's `.inputs` directory on the main server. To hand a finished
  task's sealed result by name instead of copying files by hand, pass
  `--input-from-task <task-id>:<run-nonce>` on `dispatch` or run
  `dispatch stage-result <task-id> --run-nonce <nonce> --to <live-task-id>` for a running task.
  Both verify `done` status, exact run nonce, `result_sha256`, caller authority (CTO seat or the
  source task's running starter) and the input size, link and credential-path limits, then stage
  a read-only (`0400`) copy at `<target>.inputs/<source>.<nonce>.result`. Repeating the same call
  leaves the file unchanged and succeeds. A running task on a second server gets the file the same way
  ([refusals](placement.md#a-finished-result-for-a-running-placed-task)).
  In an Inputs section, prefix API paths with the uppercase HTTP method, such as
  `GET /api/orient`, to distinguish them from host files. Isolated attempts use their
  own input contract.
* Use the resolver's profile and risk names in review instructions. A review dispatch
  must qualify on its actual route and account. A read-only `--branch` names a change
  for review. Use `--pinned-head` without `--branch` for advisory or reconnaissance
  work at a commit. A pin stays explicit or admission refuses it.
* Omit standard clauses. Dispatch appends them from `brief_clauses.yaml` before hashing
  a structured write. Changed or repeated markers are errors. Legacy free-form prompts
  keep their existing delivery and scope conventions.

## Run the machinery mypy ratchet offline

From the root of a machinery write worktree, run this command in Bash. It uses the same
locked dependency groups and extras as the [mypy CI job](../../.github/workflows/ci-gate.yml).
The command creates a fresh environment in the worktree and removes it on exit.

```bash
(
	set -eu
	mypy_venv="$(mktemp -d "$(pwd -P)/.mypy-ratchet-venv.XXXXXXXX")"
	trap 'rm -r -- "$mypy_venv"' EXIT
	UV_PROJECT_ENVIRONMENT="$mypy_venv" uv sync --directory . --project . \
		--locked --offline --no-active --no-build --no-install-project \
		--all-extras --no-extra test --group typecheck \
		--python "$LEARN_UKRAINIAN_PYTHON" --no-python-downloads --link-mode copy
	"$mypy_venv/bin/python" -I -m mypy --version
	LEARN_UKRAINIAN_PYTHON="$mypy_venv/bin/python" \
		env -u PYTHONHOME -u PYTHONPATH -u MYPYPATH \
		"$mypy_venv/bin/python" -m lu_machinery.lint.mypy_ratchet
)
```

The sync uses the local uv cache. If a locked wheel is missing, the command stops at the sync.
On success, the command prints the mypy version and `OK: mypy ratchet matches the baseline`.
Run one ratchet at a time in each worktree because runs share `.mypy_cache`.

## Routes

`worker.supervise` launches every write route (`claude`, `codex`, `cursor`, `grok`, `agy` and `opencode`,
both its direct and OpenRouter upstreams) directly, with no wrapper and no copied or bound credential.
`muse` refuses `workspace-write` before launch. A write-mode Claude run takes the Sources server from
the product checkout's `.mcp.json`; the other providers use their own configuration. The native
read-only routes run through `lu_machinery/dispatcher/write_boundary.py`; for them there is no
unsandboxed fallback: a host without bubblewrap, a setup error or a failed canary refuses the run with
exit 125 and the typed error `write_boundary_refused: <reason>`.

The dispatcher supplies no Sources MCP server to Cursor workspace-write workers. Without an active
Sources server in Cursor's existing configuration, those workers have no Sources MCP. The dispatcher
refuses Ukrainian-content write tasks in that case with `cursor_sources_mcp_unavailable`.

## Helpers of an AGY write worker

A local write worker on the bound AGY account runs in its own PID namespace, where the dispatcher cannot prove a
memory cap. Its launcher's broker (`LU_AGY_REVIEW_BROKER`) therefore starts its reviews, and also its read-only
helpers (`helper-dispatch`). The worker uses the ordinary commands:

```bash
"$LU_PYTHON" -m lu_machinery.dispatch dispatch --agent codex --model gpt-6.2-sol --effort high --mode read-only \
  --worktree --task-id "$HELPER_TASK" --prompt-file brief.md
"$LU_PYTHON" -m lu_machinery.dispatch wait "$HELPER_TASK" --run-nonce "$HELPER_NONCE" --reply --timeout 300
```

The host reads the parent's record again for every request and starts the helper through ordinary admission, as a
child of exactly that run. A full host refuses at once and queues nothing. The same request sent again answers with
the child it already started; to start a second helper with the same brief, give it another `--task-id`.

**The order must state the cap** as `Follow-up cap: N`, with N in digits, as a line or sentence of its own. The host
reads it from the order whose digest the task record holds, without fenced blocks and the pages that the dispatcher
appends. An order without that text allows no helper, and neither does one that also words a cap in another way,
such as a range. Every helper that the run started counts, finished ones included. Reviews do not count.

The broker never passes these on. Each has its own code and creates nothing:

| Request | Code |
| --- | --- |
| No cap in the order, an unclear or second different cap, or the cap is reached | `relay_helper_cap_missing`, `relay_helper_cap_unclear`, `relay_helper_cap_reached` |
| The order or the children cannot be read | `relay_helper_order_unreadable`, `relay_helper_count_unknown` |
| A write mode | `relay_helper_mode_forbidden` |
| An orchestrator start or a stream | `relay_helper_orchestrator_forbidden` |
| Another repository than the parent's | `relay_helper_cross_repository` |
| A parent that has ended, or another run of it | `relay_helper_parent_ended`, `relay_helper_run_mismatch` |
| A parent that is not a local AGY write worker | `relay_helper_parent_unsupported` |
| An account or provider | `relay_helper_account_forbidden` |
| A server | `relay_helper_server_forbidden` |
| A deadline, budget or token limit | `relay_helper_limit_forbidden` |
| A host path, tree, input file or another task's result | `relay_helper_input_forbidden` |
| A bypass: forced admission, pace, priority, dependency, initiator, advisory or trial claims | `relay_helper_bypass_forbidden` |
| A pull request, branch, pinned head, review option, review role or Ukrainian task family | `relay_helper_review_forbidden`; use the review route |
| Any other option | `relay_helper_option_unsupported` |

The brief crosses as text of at most 64 KiB. The host opens no path that the worker names.

A writer on a second server can request a read-only helper through its launch broker. Main verifies the
writer's run and follow-up allowance, counts queued helpers against that allowance and sends the helper
to the same server. Use the returned task ID and run nonce to [wait for the sealed reply](placement.md#read-only-helpers-of-a-placed-writer).
Upgrade both releases before using this route.

These checks bound what the broker does for a worker. They do not confine the worker: this route has no write
boundary (see [Routes](#routes)), so it runs with the dispatching user's file rights, the task store included.

## Read-only review dispatches

Read-only native Claude, Codex, Cursor, Grok and OpenCode also run through `write_boundary.launcher`. The worktree and Git metadata
are read-only mounts, with no branch import. Codex uses these mounts
as its filesystem sandbox: its inner sandbox cannot start under `--disable-userns`. Its dispatch keeps
the private scratch lease. Other native providers keep their read-only permission profiles.
GitHub credentials remain masked. The HOME mounts below describe how the launcher binds each
provider's selected credential.
Muse retains its existing self-contained filesystem sandbox.
Read-only AGY retains its existing filesystem boundary and uses
the same GitHub domain and address refusal rules, without nesting two boundaries.
An [upstream Cursor defect](https://forum.cursor.com/t/cli-allowlist-cannot-auto-approve-deletetoolcall-or-webfetch-skipapproval-stays-false-print-mode-user-rejected/172763/7) blocks headless WebFetch. Cursor workers use auto-accepted web search to satisfy #24 AC-02c. The read-only profile retains `WebFetch(*)` so it takes effect when Cursor ships the fix.

The launcher links the project virtual environment at the review worktree's `.venv` and removes the
link during cleanup when it created it. Governed pytest can use `.venv/bin/python` and queue against
the [host test pool](test-slots.md#sandboxed-reviews). The boundary receipt reports whether the launcher
bound the pool and gives the pool size or the refusal reason.

Read-only OpenCode through DeepSeek direct or OpenRouter enables Bash and the project interpreter
inside the boundary. The Sources relay exposes reader tools only. Launch refuses Ukrainian-content
tasks when required Sources setup fails. Native `webfetch` uses the boundary's public HTTPS proxy.
OpenCode denies edit and task tools and disables project config and sharing.

Both paths withhold the host's GitHub login and refuse direct GitHub egress. The existing read-only
`gh` relay admits `pr view`, `pr diff`, `pr checks`, `pr list`, `issue view`, `issue list`, `search issues`
and `run view`, each with its
own listed flags read at that form's arity (a flag that is a boolean in one form and takes a value in another
cannot hide a later `-R`); any other flag (`--web`, `--owner`, `--visibility` among them), arbitrary `gh api`
requests, including repository permission queries, and every issue write are refused. In `issue list` and
`search issues` every flag value except output formatting, and every `search issues` operand, is search text
(#2468): only plain words and the qualifiers `assignee`, `author`, `closed`, `commenter`, `comments`, `created`,
`in`, `interactions`, `involves`, `is`, `label`, `linked`, `mentions`, `milestone`, `no`, `reactions`, `reason`,
`sort`, `state`, `type` and `updated` are admitted, each optionally negated, so the query stays one conjunction
with the relay's `repo:`. `repo:`, `org:`, `user:` and `owner:` in any case, OR, AND, NOT, quotes, parentheses
and backslashes are refused.
Read `gh pr checks` output when it exits 8 for pending checks or 1 for failed checks.
`gh run view --exit-status` can likewise return a report with exit 1 for a failed run or job.
The relay preserves those reports and exit codes when the child answers with bounded stdout and no stderr.
Execution failures return a fixed diagnostic.
Native read-only Claude, Codex, Cursor and OpenCode use `publish read` through `github-read`.
The host login reads only a registered repository with a `public-` role in `config/fleet_repos.yaml`
(decision A6): the relay resolves the repository on the host (`--repo`/`-R` in any form and the shell's
`GH_REPO`, which must all agree, else the worktree's `origin`; a `GH_HOST` other than github.com, `-R` inside
a flag cluster and URL operands are refused) and refuses a private, unknown or unresolved one before `gh` runs; the argv it runs names that
repository first, so `gh` never chooses one itself. A bare `--` is refused.
The launcher's broker (one Unix socket bound inside at `/run/lu-write-boundary/broker.sock`, named by
`LU_WRITE_BOUNDARY_BROKER`) serves named `github-read` requests using the publisher's fixed GET
templates (`pull`, `pr-files`, `commits`, `commit`, `comments`, `reviews`, `timeline`, `issue`, `checks`,
`check-annotations`, `run`, `jobs`) of the registered repository, never security alerts. For a registered
private repository the existing scope is only the authorized PR and its head checks. GitHub writes are refused.
The broker serves only descendants of this run's bubblewrap process and accepts each request ID once.

Read-only Codex and Claude workers can write files under
`$LU_TASKS_DIR/$LEARN_UKRAINIAN_DISPATCH_TASK_ID.artifacts/`. The launcher mounts that directory alone
and settlement retains it, so put there only what a reader needs after the task settles (a report, a
hand-off). A format-correction launch reuses that `.artifacts` directory after verifying its identity
against the prior boundary receipt. The task store around it stays read-only. Disposable output
(scratch, logs, saved command output) does not belong there. Inside this boundary `$LU_TASK_SCRATCH`
points under the boundary's private `TMPDIR`; create it on demand (`mkdir -p "$LU_TASK_SCRATCH"`), and
it goes when the boundary exits. The dispatcher's settlement scratch
([Dispatched task scratch](tmp-retention.md#dispatched-task-scratch)) covers workspace-write tasks only.

Use `fleet_comms channel publish` with the task ID as `--sender` and exactly one `--recipient`.
The dispatcher binds that recipient from the parent task ID or, for a top-level dispatch, from
`dispatch --initiator`. A launch may send that recipient one question and then one final result, each a
valid plain message of up to 64 KiB of UTF-8 text with one host publication attempt. A body that
starts with `question:` (after leading whitespace) is the question; any other body is the final result.
The broker publishes the question with the kind `question`, so its reader gets it before other mail.
The broker refuses a second question and any publication after the final result. A placed run needs
the Fleet relay for questions and replies. Deferred delivery carries only the final result. Fleet uses `dispatch-question:` and
`dispatch-final:` keys bound to the run across format corrections, regardless of the CLI caller's
`--idempotency-key`. The host publishes through the installed Fleet CLI while the Fleet store remains masked.

Until the final result is attempted, a read-only worker with a Fleet target, including AGY, reads the
reply with `fleet_comms deliveries receive`
(`--recipient` and `--worker-id` both its task ID, default lease and attempts) and acknowledges it with
`deliveries ack` and the delivery ID and fence token that `receive` returned. The broker relays both as
`fleet-deliveries` for this task's inbox only. It refuses a delivery addressed to another task, an ack of
any other delivery or fence, and both verbs on a placed run without its relay. Inside the boundary the Fleet CLI refuses
`--root` and every other `deliveries` command.

The owning write worker records the finished review through `record_cf_verdict.py`. The reviewer supplies its structured result and cannot publish a verdict or act for a child task.

`dispatch wait <review> --run-nonce <nonce> --reply` gives the sealed review reply to a running task in
the review's repository: the run that ordered the review, whatever the PR's branch is called, or the task
that main's ownership ledger names as the PR's owner, also while the task that ordered the review still
runs. The reviewed commit must be current: the task's worktree HEAD for a review of its recorded publish or
worktree branch, else the PR's live head on GitHub. A bound review
attempt has no branch or PR, so only its running parent in the same repository reads its reply, with no
HEAD check: the attempt's manifest pins every input to its dispatch commit. That reply is the exact
result bytes, and it is refused unless they hash to the record's `result_sha256`. A refused request
returns `result_unavailable` in place of the reply. For example, a task that neither
ordered the review nor owns the PR receives `caller_not_parent`.

The boundary receipt includes the launch mode and GitHub read-relay outcomes. Setup or canary failure
refuses the run, with no uncontained fallback.

The supervisor sets the existing broker marker in Claude's trusted launch environment before every
provider build, including correction launches. Read-only Claude strips any inherited per-shell
prefix on every build, marked or not, because that prefix is gone. Every such dispatch still goes
through the mandatory outer launcher; setup or canary failure prevents provider start. Interactive
sessions remain outside this boundary.

## What the read-only boundary is

One bubblewrap invocation per launch, built in full by the launcher:

- `--unshare-all --unshare-user --disable-userns --die-with-parent --new-session --cap-drop ALL`:
  private PID, IPC, UTS, cgroup, user and network namespaces, no capabilities, no nested user
  namespace, no controlling terminal.
- `--ro-bind / /`: the whole host file system is read-only. `/tmp`, `/run` and `/dev/shm` are private
  tmpfs, so host sockets there (user bus, systemd, SSH and GPG agents, tmux) do not exist inside.
  Declared shared resource directories under those roots are restored read-only; their siblings stay hidden.
  Every listening host Unix socket exposed by those mounts, or elsewhere, found in `/proc/net/unix` at launch is covered with
  `/dev/null`. `/dev` and `/proc` are fresh.
- HOME is an overlay whose lower layer is empty (decision A4): no file of the real HOME is visible
  unless it is restored below. What the CLIs write lands in a private upper directory that is deleted
  after the run. The lower layer holds only the directories of the restored paths, so the overlay
  refuses to rename them (`EXDEV`) and no worker moves a restored path's parent aside to plant files.
  Restored read-only: the toolchain (`~/.local/bin`, `~/.local/lib`, `~/.local/share/claude`,
  `~/.local/share/cursor-agent`, `~/.local/share/uv/python`, `~/.local/share/uv/tools`, every `PATH`
  directory under HOME), the launcher's own interpreter, virtual environment and package, and the
  public checkouts below. The selected Claude `.credentials.json`, Codex `auth.json`, or AGY token
  is a writable bind so a token refresh persists. Codex is the exception: it saves a refresh by a rename,
  which the bind refuses, and its refresh token works once. So no dispatched Codex run and no review on a
  login copy can refresh: `CODEX_REFRESH_TOKEN_URL_OVERRIDE` holds an address that Codex refuses before it
  opens a connection (`codex_accounts.NO_RENEWAL_ENV`), and the run keeps the access token it has. The launcher
  binds the selected OpenCode `auth.json` read-only when present, except for a Gemini API run, which gets no
  credential at all. The selected Claude login, wherever it lives, is a private
  directory of the run's scratch bound at its
  resolved path. It holds copies of the state its launch guard binds (#10619), which the CLI may
  rewrite there: `settings.json`, the legacy `.config.json`, the policy caches, and `.claude.json`
  reduced to its `env` map and account and organisation ids. The selected credential is bound on top.
  An existing Claude profile store refuses the run, because the CLI would prefer it to the login. An API-key login's key helper must be `cat <absolute file>`: that file is its
  selected credential and is restored read-only, and any other helper form refuses the run. Cursor's own
  login directory (`~/.config/cursor`, which holds only `auth.json`) is bound from a writable task-local
  copy, because the CLI saves a refresh through a temporary sibling renamed over `auth.json` and a rename
  onto a bound file fails with `EBUSY`. After the run the launcher saves the copy's `auth.json` back
  through a temporary file and rename, only if it is a regular file (never followed or waited on), at
  most 64 KiB and a JSON object; the receipt's `login_save` records `saved`, `unchanged` or a refusal
  reason. A login directory must lie strictly below HOME. Every selected path is bound where it resolves, and a
  HOME named through a link below an emptied root stays a link to the overlay. No other provider
  configuration is restored: Codex runs on its task-local
  `CODEX_HOME`, and no other account's or provider's login, no transcript, history or plugin and no
  private folder of HOME exists inside.
- The data roots outside HOME are empty read-only tmpfs mounts: `/home` (other users), `/root`,
  `/srv`, `/mnt`, `/media`, `/opt` and `/var/tmp`, which holds every task's scratch. Each
  `/opt/<package>` that an executable on the provider's `PATH` resolves into (a Node install, for
  example) is restored read-only.
- The primary checkout, its `.git`, the review worktree and its `.git` link file are read-only
  binds. Commits, fetches and pushes cannot change their objects, refs or metadata. There is no
  Git overlay, branch import or broker write verb.
- Public checkouts: the primary and the product checkout are read-only binds, so a write there fails
  instead of vanishing with the overlay. Their private runtime state is emptied inside: `batch_state`,
  `.agent`, `.secrets`, `.runtime`, `.deploy-state`, `.pids`, `.codex`, `.gemini`, `.mcp`, `.env`,
  `.worktrees` (other tasks' worktrees), `logs`, `docs/session-state`, `data/telemetry` and the Fleet
  databases. A checkout's `.claude` settings stay: Claude Code loads them and its launch guard binds them. So are the task store (`LU_TASKS_DIR`), the Fleet
  Comms plane (`FLEET_COMMS_ROOT`, resolved as Fleet resolves it, `~` and links included) and the
  scratch root, wherever they resolve. A relative `FLEET_COMMS_ROOT` refuses the run, because its plane
  depends on each reader's working directory. Restored on top: the run's own
  worktree and scratch and the task's own records, `<task>.rules-core`, `<task>.launch-prompt`,
  `<task>.inputs` (inputs a driver stages for the worker) and Codex's `.codex-schemas/<task>.json`.
  Claude's and Cursor's file tools get the same grants (`--add-dir`): the shared skills and
  `<task>.inputs`.
- Page checks: the broker starts a [sandboxed browser](page-browser.md) outside this sandbox for the worker's own
  local site (`page-browser`). Its socket directory, `/run/lu-write-boundary/page-browser`, is writable.
- Writable: a private `TMPDIR` (also `LU_SCRATCH_ROOT` and `XDG_RUNTIME_DIR`) and the declared outputs
  (the final-message file). When available, the verified test pool's ticket directories and lock files
  are mounted writable inside a read-only pool root. The worktree and its Git metadata are read-only mounts.
- Network: only the CONNECT-only egress proxy of the formal review attempts (`attempt_network`),
  reached through the in-namespace forwarder. Any public host on port 443 except GitHub: its names
  (`github.com`, every name below it, and `ghcr.io`) and every name that resolves into the address
  ranges GitHub publishes for its web, API, Git and package hosts (read with the host login at
  launch; the launch refuses when they cannot be read). Downloads served from those ranges are
  unavailable inside. Loopback, private and host addresses are refused, so no host service (Monitor
  API, Sources, SSH, databases) is reachable directly.
  `NODE_USE_ENV_PROXY=1` makes Node's own `fetch` use the proxy.
- Gemini API (#3162): for a read-only `gemini-a` or `gemini-b` run (`--gemini-api-key-file`), the same proxy
  answers streaming Neon requests for `http://gemini-api.invalid`. This host process reads the account's key,
  adds it and sends the request to Google; the canary proves the key file absent inside. A Ukrainian run's
  Sources calls and answers are kept in the task's `logs` directory, as Claude's are. See
  `docs/runbooks/gemini-api-credits.md`.
- Monitor reads (#2468): for read-only Claude and Codex on their subscription logins (`--monitor-reads`;
  never their API-key accounts) and read-only AGY, the
  same proxy answers a plain-HTTP `GET` of the Monitor API's read routes (`agy_sandbox.MONITOR_READS`:
  `/api/journal`, `/api/ops/v1/alerts`, `/api/milestones`, `/api/state/routing-budget`,
  `/api/delegate/active` and `/api/delegate/recent`, each with its listed query
  parameters), so `curl http://127.0.0.1:8765/api/journal?since=24h` works inside. The launcher sends its
  own `GET` to `DELEGATE_MONITOR_API` (else the Monitor client's default). Standard query encoding works for
  RFC3339 timestamps in the journal's `since` filter, including positive time zone offsets. The relay returns the
  upstream status, content type, snapshot age and retry headers, and at most 8 MiB of body, including a routing budget's HTTP 503
  warming response and its retry hint. The Monitor receives only the relay's headers.
  Every other method, route, encoded or case-varied spelling, query parameter, body
  and host gets HTTP 403 with the reason. `/api/delegate/tasks` and a task's detail route (unprojected
  records with other runs' nonces, error text or result text) and
  `fresh_codexbar` (it starts provider probes) are not relayed. API-key, third-party, Savant and placed
  routes get no Monitor reads: the journal covers private projects too.
- No GitHub credential: the provider's environment carries no GitHub credential variable, and the
  host login's known credential stores read empty inside.

## Canary and receipt

The projected canary (`agy_canary.py`) is the sandbox's first process. It checks: writes to a tracked
primary file and to absent primary names fail with `EROFS`. The tracked file is the first one the host
user owns and may write, because the kernel checks file permissions before the read-only bind and a
read-only file would give `EACCES` whatever the mount; a primary with no such file refuses the run; each protected Git file is read-only and
cannot be renamed or unlinked (`EBUSY`); the worktree `.git` link is read-only; the worktree, the Git
overlay, HOME's overlay and `TMPDIR` take a create-write-rename-delete cycle; declared outputs open for
writing; loopback ports 22, 8765 and 8766 refuse; every masked socket refuses. For the view it checks
that the other providers' logins and every hidden entry found by walking HOME, each emptied private
directory and the data roots through the restored paths' parents are absent (`ENOENT`, at most 1000
paths, existence only), that each emptied private file reads nothing, that emptied directories refuse
writes, that the selected login and the task's own records are present and that the Sources
interpreter's top directory below HOME or an emptied root cannot be renamed. The launcher refuses a
Sources interpreter installed below `/tmp`, `/run` or `/dev/shm`, which stay writable inside. The
launcher compares every outcome before it lets the provider start.

The receipt `<task>.write-boundary.json` beside the task record holds the bwrap path, the argv digest,
every canary outcome, the egress destinations, the Monitor reads (`monitor_reads`: route, status and refusal
of each), a Gemini API run's request counts, statuses and served model versions (`gemini_api`), the
provider's exit status and every broker request
(`broker`: verb, SHA-256 of a validated request id, return code and refusal). `write_boundary.verify` fails the run unless the
receipt shows `ran`, a passed canary and an import status of `unchanged`.

## Host Git and worker hooks

Host publication never runs hooks from a worker tree. Settlement uses
`write_boundary._git`, which pins `core.hooksPath=/dev/null` and `core.fsmonitor=false`.
Before a push, that transport runs `opsec.git_push.main` explicitly on one immutable
object ID, destination ref and expected remote ID. The scanner's caller-hook chain is
disabled. The same IDs form the push refspec and lease; automatic tag following and
recursive submodule pushes are disabled. Scan failure or an unexpected push shape
refuses publication. Hook suppression also covers remote-tracking ref updates.

Settlement requires the named branch to be the worktree's current branch, one origin
push URL, and a fast-forward update. After publication it records the tracking ref and
upstream with hooks disabled. Cleanup deletions use the same transport and an exact
lease, with the scanner's native deletion record. No caller hook runs after a clean scan.
Registered GitHub SSH origins resolve through `verification_credentials` to scoped HTTPS
publication; the clone's configured origin is unchanged.

The host push/fetch inventory is reproducible with
`rg -n '"(push|fetch)"' lu_machinery --glob '*.py'` and inspection of each runner and cwd:

| Call sites | Execution contract |
| --- | --- |
| `orchestration/dispatch_settle.push_and_maybe_open_pr` | Shared hook-disabled `_git` transport and explicit exact-update scan. |
| `hygiene/branch_sweep._git`; `orchestration/scheduled_worktree_cleanup._run_git` | These accept worker checkouts. Fetches disable hooks; leased deletion pushes use the shared scanner and transport. |
| `ai_agent_bridge/_gemini_review.list_commit_changed_paths` and `list_branch_changed_paths` | Both fetch invocations pin `core.hooksPath=/dev/null`. |
| `review/target_resolution._ensure_commit_available`; `review/record_cf_verdict.default_branch_review_base` | Their Git runners pin `core.hooksPath=/dev/null`. |
| `ci/check_large_files.prefetch_missing_blobs`; `ci/data_tier.prepare_test_worktree` | Fetches in the supplied or newly created worker checkout disable hooks. |
| `orchestration/merge_closeout._fetch_live_pr_head`; `orchestration/orchestrator_control`; `orchestration/task_family/git_safety` | Existing `execution_safe_git` runner disables hooks. Closeout also resolves the primary first. |
| `dispatcher/git._verification_git`, including salvage | Existing hook-disabled verification transport. Salvage explicitly scans the exact outgoing commit and file contents before publication. Verification fetches use private bare repositories. |
| `orchestration/execution_safe_git._isolated_remote`; `orchestration/safe_git_context.SafeGitContext` | Runner-owned Git configuration and bare repositories; execution-safe Git disables hooks. Source configuration and hooks are not imported. |
| `fleet/sibling_git.GitSession.fetch` | Network operations reject linked worktrees and use a runner-owned hooks directory. |
| `guardrails/assert_primary_on_main`; `wt.sh` | Fetch paths select the primary checkout. The guard returns before fetching when called in a linked worktree. |
| `ci/queue_review_gate`; `ci/check_agent_attribution`; `common/flake_quarantine`; `hygiene/remote_branch_cleanup` | Hosted CI paths, outside host worker settlement. Remote cleanup additionally requires the trusted current default-branch revision. |

Paths in the table are relative to `lu_machinery/`. CI-only paths must not be reused
as credentialed host operations in worker trees without the same hook suppression.
The settlement regression in `tests/opsec/test_git_push_scan.py` uses local bare remotes
and worker-authored `pre-push` and `reference-transaction` marker hooks. It verifies both
file and SSH-form origins, new and existing branch updates, and that a secret-bearing commit message is refused
without changing the remote or executing either hook.

## Sources inside the boundary

Sources goes through the read-only AGY boundary's `SourcesRelay` (read-only tools only). The launcher
binds its own directory read-only at `/run/lu-write-boundary`, so its byte proxy and the relay socket sit at
fixed paths, `/run/lu-write-boundary/sources-stdio.py` and `/run/lu-write-boundary/sources.sock`, and the
MCP stdio command (`write_boundary.sources_command()`) is a constant: the dispatcher's interpreter with `-I`
and those two paths. That directory is a mount point, so a worker cannot rename it away and put its own
proxy or socket in its place; when the interpreter's installation lies under HOME, it is bound read-only
too. The canary checks both before the provider starts. Claude names it in its explicit
`--mcp-config` with `--strict-mcp-config`; no product or worktree `.mcp.json` is read. Codex runs on a
task-local `CODEX_HOME` the launcher projects into the run's private scratch, beside its TMPDIR (Codex
creates no helper `PATH` aliases below its temporary directory), and removes with it. It holds a
`config.toml` with only that server and its startup policy, plus a link to the selected account's `auth.json`, so no layer of the
real Codex configuration reaches the run. The checkout's untrusted `.codex/` layer is disabled too.
Dispatched Codex therefore omits their hooks, agents settings and context-window overrides, as well as
MCP servers, connectors and loopback Sources URLs. Codex uses its model defaults. `mcp_optional_startup_grace_ms = 0` waits for the optional server to
finish startup or reach its existing timeout before the first model turn. The default one-second grace
can omit the still-starting relay's tools from that turn. The read-only Codex argv enables only Sources
readers and passes `--disable apps`. Cursor reads the relay definition from its task-local, read-only MCP
file. OpenCode defines a local Sources server with the same stdio command. The relay refuses
tools that persist fetched entries.

A Ukrainian review requires a Sources projection and relay before the provider starts.
`sources_mcp_required` identifies missing setup and `sources_mcp_unavailable` identifies a relay
startup failure. Other reviews can proceed if the relay is unavailable. The boundary receipt's
`sources` field holds the relay evidence. Settlement copies a verified completed-call count to
`sources_mcp_call_count`.

## Known limits

These apply to the read-only review dispatches the boundary still contains.

- The Monitor API is a host loopback service with no direct route inside; read-only Claude and Codex
  subscription logins and AGY read only its listed read routes through the egress proxy (above). `closeout_cli resolve-reviewer`
  inside can read the routing budget there, and the host dispatcher's own admission checks the pick.
- Decision A4 changes what a reviewer sees. It no longer reads the real provider configuration beyond the
  selected login's guard-bound state (no plugins, session history or other account), other tasks' records
  (stage a brief's inputs in `<task>.inputs`), private data roots such as `LU_SENSE_PROOF_DIR`, or driver
  files under `/var/tmp`. The raw `gh` relay and read-only AGY refuse a private repository. Native named
  `github-read` requests retain their authorized private-PR scope.
- The emptied checkout state is a named list, not every ignored path: an ignored private file a
  checkout keeps outside those names stays readable. Read-only AGY keeps its own boundary
  (`agy_sandbox`), which still binds the whole task store.
- A Unix socket that a host service first creates after launch, outside `/tmp`, `/run` and `/dev/shm`,
  is not masked. No such service is known on the fleet host.

## Operator-only repository verbs

No protected executor holds a GitHub principal whose credential write workers cannot read: a write
worker runs as the dispatching user with that user's `gh` login (above), and the broker relays only
`github-read`, `fleet-publish` and `fleet-deliveries` to GitHub and Fleet. The publisher's `repo-create` and `repo-transfer` verbs
(decision GH-ADMIN-VERBS-1124) therefore run only from an operator-run script. They refuse a process
carrying `LEARN_UKRAINIAN_DISPATCH_TASK_ID` or `LU_WRITE_BOUNDARY_BROKER`, refuse every caller
credential override (`GH_TOKEN`, `GITHUB_TOKEN`, `GH_ENTERPRISE_TOKEN`, `GITHUB_ENTERPRISE_TOKEN`,
`GH_CONFIG_DIR`, `XDG_CONFIG_HOME`), require both the process and transport `HOME` to exactly match
the account's password-database home
(`gh` reads its stored login through it, and the client its rate-limit budget), and verify the
`--principal` the operator names with `GET /user` through the same `gh` credential before and after the
mutation. Both reads must report the same login and account id. The marker refusal
stops accidents; it is not authentication, because a worker can drop its own markers. Both verbs need
`LU_PRODUCT_ROOT` set to the product checkout, which their private state directory must stay outside.
Run both verbs as the destination organization owner with a stored `gh` token that can read every
repository in that organization. The destination lookup checks for visible collisions only.
Do not change the gh login while this command runs.
Run `.venv/bin/python -m lu_machinery.publish <verb> --help` for the checks, receipts and exit codes.
The exit codes apply to that module entry point. After an interruption, check GitHub for the fixture
name before trying another create, or rerun the transfer command to reconcile its journal. The
journal binds the login, account id, and expected visibility at the start of the transfer.
Reconciliation requires that principal and the same visibility in the journal, registry, and
destination readback. Missing or mismatched bindings exit 3 and keep the journal.
Every exit 0 that sends no POST (an already-transferred repository, with or without a journal, and
each verb's dry run) and every journal removal (a refusal before the POST included) re-reads
`GET /user` after its last GitHub read and requires that login and id; a failed or mismatched re-read
exits 3 and keeps the journal.

`repo-transfer` accepts registered dual-slug rows with public or private visibility that matches the
role prefix. Rehearsals with `--create-receipt` require a private row.
GitHub answers `POST /repos/<source>/transfer` with `202 Accepted` and a `minimal-repository` payload.
The publisher verifies the pinned repository ID and `private` flag, and checks `visibility` if present.
The payload's `full_name` can still name the source or an intermediate owner/name pair.
The publisher polls `GET /repos/<destination>` for the exact repository ID, slug, and expected
visibility. It makes up to eight reads over 180 seconds (`0, 2, 4, 8, 16, 30, 60, 60` s backoff).
If a read shows the pinned repository at the destination with different visibility, the publisher
stops polling, exits 3 (`unverified`), and keeps the journal. A mismatched POST answer, exhausted
polling, or a failed final principal check also leaves the transfer unverified. After a matching
readback and principal check, the publisher removes the journal and exits 0.

## Review contract canary

Once per release cut, run the supported host command at the exact release
candidate head during [release acceptance](../release.md#cut-a-release),
regardless of which paths changed. Contract-path PRs do not need per-PR
canary receipts:

```bash
LU_MACHINERY_WHEELHOUSE=<host-wheelhouse> .venv/bin/python -m lu_machinery.review.contract_canary run --repo machinery --head <40-hex-release-candidate-sha>
# Inspect the complete command plan from a worker or host:
.venv/bin/python -m lu_machinery.review.contract_canary run --repo machinery --head <40-hex-release-candidate-sha> --dry-run
```

It runs one review on each required route: AGY, Claude and Codex. A seat that only stands in for another
(`transport_fallback_for`, the Gemini API credit seats) is not a required route.

The host needs the existing provider credentials and account bindings, a working
systemd user bus, `git`, `uv` at the candidate's pinned version, `mksquashfs`,
`snapfuse` and `fusermount3` (or `fusermount`). Use the configured project
interpreter and primary/product roots. For the first cut after the move to
`uv.lock`, use the source invocation in [Releasing lu-machinery](../release.md#cut-a-release).
An optional `LU_MACHINERY_WHEELHOUSE` (the host wheelhouse's absolute path) is a
local wheel source for the consumer install; a machinery lock pins only
dependencies and also installs without it. The command does not install host
tools or change host configuration.

The canary and release allowance preflight read `contract_canary_accounts.yaml`
through the [runtime config layer](runtime-config-layer.md). The packaged plan
uses Codex `b-sub` and Claude `b`. To switch Codex to account `a`, place a file
with `codex: sub` in the operator override directory. The Claude field accepts
`a` or `b`. Remove the override file to restore the packaged defaults. Run this
command to inspect the effective values.

```bash
.venv/bin/python -m lu_machinery.config_layer show contract_canary_accounts.yaml
```

Only machinery heads are supported: `--repo` naming any other repository is
refused up front. A consumer tree such as the product has no `lu_machinery`
package, so the installed wheel rather than the candidate would supervise its
routes, and the dispatcher attestation cannot pass.

Before creating anything, the runner estimates its disk need as twice the
registered checkout's tree plus 512 MiB. It refuses when that need would take the
home file system to the dispatch admission's disk refuse level (90% by
default), because every dispatch on the host would then be refused. For scale,
a 750 MB tree peaked near 1.3 GiB while its image was built; the machinery tree
is about 40 MB.

The runner uses the supplied head (or resolves a PR head once with `--pr`),
fetches only that exact commit (depth 1) into a new checkout, and builds a SquashFS
image. It removes the checkout once the image exists. It also fetches
the candidate object from GitHub into the registered primary's Git object store so the
existing dispatcher can create its pinned review worktrees there. It mounts
the image read-only beneath the home directory, where fusermount permits
unmounting. It exports the candidate's runtime dependencies with
`uv export --locked` and installs the hash-checked wheels into a disposable
venv. With a wheelhouse set, pip also looks for wheels there. A `.pth` file names the mount;
`lu-machinery` itself is loaded from the sealed checkout. Before spending any
provider calls it checks the candidate dispatcher's head, clean bytes and
read-only mount attestation.

All routes run at once, each in its own `systemd-run --user` unit with explicit
`PATH`, primary/product roots and configured state/interpreter context. A live
run acquires a bounded, self-expiring [release hold](../release.md#cut-a-release)
(`DISPATCH_RELEASE_HOLD_S`, default 900 s, max 3600 s) carrying a per-run nonce
(`LU_RELEASE_HOLD_NONCE`) so new non-release launches wait while running workers
finish and free reserves; the canary's own route units pass that nonce and retry
positively identified pre-launch admission refusals until the hold expires. The hold
ends when the canary removes it, at the next start after the canary process is
proven dead, or at its expiry; an owner that cannot be judged keeps it until the
expiry. The candidate's `dispatcher.cli.main` dispatches a read-only, receipt-bound task
pinned to the same commit, waits for its terminal status and records its
canonical receipt using `contract_canary.record`:

| Route | Model | Default account |
| --- | --- | --- |
| Codex | `gpt-6.2-sol` | `b-sub` (account b) |
| Claude | `claude-opus-5-5` | `b` |
| AGY | `gemini-4-neon-high` | Code-review seat pinned in `contract_canary_accounts.yaml` |

Native Grok is absent from the canary plan while `review_scheduler.endpoints.grok.formal_review_eligible`
is false. See [Grok review routing](grok-formal-cf-isolation.md).

The per-route deadline defaults to 1200 seconds; change it with
`--hard-timeout <positive-seconds>`. A changed catalog route set refuses the run
until the runner's model map is updated. The runner prints the candidate head,
image SHA-256, each route's PASS/FAIL and the installed host's `contract_canary check`
result, using the installed host's receipt checker rather than the candidate's copy.
The runner forwards optional changed paths to `check` and always includes the canary's own path.
The check requires receipts for every enabled formal review route, even for a head outside the
contract. Receipts stay in shared `batch_state/review-contract-canary/`;
the dispatcher owns task worktree settlement. These receipts are canary evidence
and cannot serve as the PR's independent review of record. Record the route table
and candidate head in the release's Acceptance section; a failing route or an
incomplete receipt check blocks the release.

Exit 0 means all routes and the existing receipt check passed. Exit 1 names a
route/check failure; exit 2 means invalid input, too little disk, or a setup or
cleanup failure.
`--dry-run` prints the same argv plan and exits 0 without creating an image,
venv, mount, unit, task or receipt; it supplies no live canary proof. Resolving
`--pr` still performs a read-only GitHub query; `--head` avoids that query.

Normal completion and setup/route failures unmount and remove the temporary
environment. If unmounting fails, or the client is interrupted while a route's
completion is unknown, the runner reports the retained environment. A dispatch
error or a non-terminal wait also keeps settlement unknown; only wait exits 0
and 1 confirm a terminal task. Settle the named unit's tasks, then unmount before
removing that directory; never remove a
mounted tree. A fresh invocation uses new task identities and retains prior
canonical receipts until a successful route replaces them.

Read-only reviewers cannot perform the live run from their boundary. Unit tests exercise
orchestration and failure paths with fakes. The release owner runs live acceptance on the host
and attaches the exact-head table before enqueueing.
