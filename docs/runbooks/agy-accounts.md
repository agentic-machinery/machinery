# AGY (Gemini) accounts a and b

The fleet can run AGY (Antigravity CLI, Gemini) work on two separately logged-in Gemini
subscriptions, the way Claude has accounts a and b and Codex has `sub` and `b-sub` (#2383).
Code: `lu_machinery/agent_runtime/agy_accounts.py`.

## How an AGY login is found

AGY keeps its login below `HOME`: `$HOME/.gemini/antigravity-cli/antigravity-oauth-token`.
The installed CLI (1.5.27, probed 2026-12-09) reads neither `AGY_APP_DATA_DIR` nor
`ANTIGRAVITY_APP_DATA_DIR` for it: with either pointed at an empty directory it still used
the user's login, and with an empty `HOME` it asked for a new login. A second account is
therefore a second home directory that holds its own login.

- **Account a** is the user's own home. It keeps today's behaviour, pools `agy:gemini` and
  `agy:claude_gpt`.
- **Account b** is bound in the private file `agy_accounts.json` (in the machinery
  [user config directory](user-config-directory.md); `LU_AGY_ACCOUNTS_FILE` overrides it, empty means none). Its pools
  are `agy:gemini:b` and `agy:claude_gpt:b`. The Monitor and the dispatcher each read the binding in their own
  environment, so keep it at the default location (or set the same absolute override for
  both). `dispatch` makes a relative override absolute in its own directory before admission;
  any other reader refuses a relative one (`agy_account_binding_relative`), and so does the
  write boundary.

While `agy_accounts.json` does not exist the fleet has one AGY account and nothing changes:
no task record carries `agy_account`, no `agy_accounts` routing-budget section, pool row,
Monitor routing pool or `/usage` probe for b exists, and the pace file's AGY routes are not
applied.

## What account b runs

- Read-only dispatches: the dispatcher's read-only sandbox gives AGY a private home and copies
  one login into it; for account b it copies b's login instead.
- Workspace-write dispatches (#2397). A native write worker keeps the user's `HOME`, network,
  `git` and `gh`, like every write worker. Only AGY itself runs in a mount namespace
  (`agy_sandbox.account_write_launcher`, bubblewrap 0.8 or later):
  - `$HOME/.gemini/antigravity-cli` is b's own AGY state directory, bound from the descriptor
    the launcher checked (reached without a link, owned by the user, holding a private
    login). AGY replaces its token with a new file on refresh, so the whole directory is
    bound and a refresh lands in b's own login. Account a's AGY state is not in the run's view.
  - b's home is an empty read-only tmpfs, so b's login is visible only through that projection.
  - The PID namespace and `/proc` are private, so no outside process's `/proc/<pid>/root`
    shows the unprojected tree.
  - The first process in the namespace checks the projection (device and inode of the state
    directory, b's real paths absent) and writes `agy_account_projection: verified` to the
    task's stderr before it becomes AGY. Any failure exits 125 with
    `agy_account_write_refused: <reason>` before AGY starts.
  - Unprivileged bubblewrap maps only the user's own ID, so inside the namespace root's files
    belong to the overflow user and the readers that trust root refuse them (#2440). The
    launcher therefore reads the host binding and the fleet repository selector outside, under
    those readers' own root-ownership checks, and binds a read-only copy of each from
    bubblewrap's private data: the binding at its default path, named by `LU_HOST_CONTEXT`,
    and the selector in a read-only tmpfs over its directory, with the directory's other
    entries bound back in as they were at launch. Inside, the unchanged
    readers accept the user's own read-only file, so the worker can push, publish, dispatch and
    message. A binding that fails those checks, or a selector that fails them, refuses the run.
    A binding the caller already names in `LU_HOST_CONTEXT` is used unchanged.
  - `~/.gemini/config` (the MCP configuration, no login) stays the user's. The account
    binding's location (`agy_accounts.json`) is not passed to AGY.
  - Not contained: a write worker still runs as the user (NO-WORKER-SANDBOX-1115), so
    same-user copies elsewhere stay readable to it as to every write worker. Examples are
    the read-only AGY sandboxes' private token copies under the scratch root and other
    providers' logins.
  - No account a AGY run starts inside the projection. There the user's own AGY path holds b's
    login, so every launch that would run as a refuses with `agy_account_projected_state`
    before AGY starts:
    - an account a dispatch (a review, a bound attempt, a native write);
    - staging a's login into a review home, a bound attempt or a read-only sandbox;
    - any runner session or `ab check-model` (the AGY adapter);
    - the bridge's `ab ask-agy` (a read-only dispatch) and `ab send-agy-ui`;
    - account a's `/usage` reading, which would otherwise record b's usage as a's.

    The check reads the process's mount table for a mount at the user's AGY state directory.
    An unreadable table counts as a projection.
  - Not contained either: a bare `agy` command the write worker runs itself runs on b, the
    login in its view. The Gemini driver launcher is lease-gated and started by the operator,
    not by a worker.
- For a registered orchestrator turn, only the CTO can select b, using
  `--agent agy --model gemini-4-neon-high --mode orchestrator --agy-account b` (#2940).
  The turn uses the native write projection above and the `agy:gemini:b` pool.
  Pace selection never picks b for a turn. A configured default of b cannot authorize
  the turn, and another model on b refuses with `agy_account_mode_unsupported`.
- Worker dispatches support any AGY model. A Claude or GPT model on b draws b's own Claude/GPT quota, pool
  `agy:claude_gpt:b`. An unpinned Claude or GPT dispatch keeps account a (the pace choice
  ranks the Gemini pools), so only `--agy-account b` moves it.
- Formal reviews (#2451). A review on b runs only in read-only mode, in the same read-only
  sandbox as any read-only run on b, which copies b's login into its private home; any other
  mode refuses with `agy_account_review_unsupported`. A bound review attempt on b copies b's
  login into the attempt home the same way (the boundary reads it through the same checked
  reader and refuses with `attempt_agy_account_<code>`), and records `agy_account: b`.
  The isolation of both boundaries is unchanged; only the login they copy differs. The
  attempt's scoped AGY home, which only the pre-launch `agy mcp list` gate uses, holds no
  login on b (the gate needs none), so a b attempt needs nothing of account a's.
- The attempt supervisor binds the attempt's account for the runner
  (`usage.bind_agy_account`): its usage records carry `agy_account: b`, and its pre-call
  rate-limit check reads only b's records. A record labelled b never counts for account a,
  in the dispatcher's runtime check or in a's runtime lane summary.
- The reviewer resolver chooses the account for a Gemini seat on AGY (`resolve-reviewer`,
  `reviewer_scheduler.bind_agy_review_account`): it puts `--agy-account b` in the returned
  invocation when b's routing-budget row (`agy_accounts["agy:gemini:b"]`) is fresh, its pool
  is not closed by its drain plan, it has more remaining allowance than account a's fresh
  reading (any, when a's is unknown), this host can dispatch on b now (the binding, login,
  environment and b's recent rate-limit checks dispatch runs before launch), and the seat
  passes every gate on b's row alone. Otherwise the seat is judged on account a as before. A Claude or GPT model on AGY
  keeps a unless the invocation is pinned to b. The `review-loop` launch recipe keeps the
  returned account flags.
- The interactive bridge has no account choice: it runs AGY on the user's own login, and
  refuses inside b's write projection.
- b's home must lie inside the user's `HOME`. The read-only AGY sandbox and the write
  boundary show only named toolchain paths of `HOME`, so b's login stays out of every
  bounded worker's view as a's does. The write boundary's canary also proves b's login path
  absent inside (it gets the dispatcher's binding as host context), and refuses the run if
  it is visible.
- A pool its bound drain plan closes (`conserve`) holds b's dispatches, pinned ones
  included: `agy_account_pool_held`.

Refusals are value-free codes (`AGY_ACCOUNT_REFUSED: <code>`) raised before any task record
or worktree exists: `agy_account_unbound`, `agy_account_binding_invalid`,
`agy_account_home_not_private`, `agy_account_binding_is_default`, `agy_account_home_outside_home`,
`agy_account_not_logged_in`, `agy_account_login_not_private`,
`agy_account_ambient_conflict` (an AGY or Gemini API key in the environment),
`agy_account_write_unavailable` (no bubblewrap with `--bind-fd` for a write),
`agy_account_projected_state` (an account a dispatch from inside b's write projection). The write
launcher also refuses `agy_account_home_overlaps_state` (b's home inside the user's AGY state
directory, or the reverse).

## Choosing the account

`dispatch --agent agy --agy-account a|b`, optionally with `--account-reason`. An unpinned
Gemini dispatch on a two-account fleet takes the account that
[the account rule](claude-account-routing.md#reading-the-routing-view) names
(`dispatcher/pool_pace.py`, pools `agy:gemini` and `agy:gemini:b` in
`config/pool_pace.yaml`), else a. An unpinned Claude or GPT dispatch keeps a
(`agy_claude_gpt_keeps_default`). An unpinned Gemini review takes the same paced choice;
an account the resolver names in the invocation is a pin and wins. `--dry-run` prints `agy_account`,
`agy_pool` and `agy_home` (the login's home directory, never the login itself).

## Meters, pace and holds

| Concern | Account a | Account b |
| --- | --- | --- |
| Usage probe | `agy /usage` on the user's home (usage key `gemini`) | `agy /usage` with `HOME` set to b's home (usage key `gemini:b`) |
| Routing budget, Gemini | `agents.gemini` | `agy_accounts["agy:gemini:b"]` |
| Routing budget, Claude/GPT | `agents.gemini.claude_gpt_windows` | `agy_accounts["agy:claude_gpt:b"]`, from b's same probe |
| Pool view and pace | `pools["agy:gemini"]`, `pools["agy:claude_gpt"]` | `pools["agy:gemini:b"]`, `pools["agy:claude_gpt:b"]` (subscriptions rows `AGY b Gemini`, `AGY b Claude/GPT`) |
| Plan headroom (`model_pause`) | lanes `gemini` and `agy_claude` | lanes `gemini:b` and `agy_claude:b` |
| Runtime headroom | usage records (all written on account a) | only records labelled `agy_account: b` |
| Dispatch admission meter | `agy:gemini`, `agy:claude_gpt` | `agy:gemini:b`, `agy:claude_gpt:b` (write runs) |
| Monitor routing page | `AGY Gemini`, `AGY Claude/GPT` | `AGY b Gemini`, `AGY b Claude/GPT` |

## Adding the second login (host steps, operator or CTO)

Run these as the fleet user on the host. Never print or copy the login file.

1. Create a private home for account b inside the fleet user's home, for example:
   `install -d -m 700 "$HOME/.agy-accounts/b"` (written `<agy-b-home>` below; the binding names
   its absolute path).
2. Log in once with that home, in a terminal session:
   `HOME=<agy-b-home> agy` and complete the sign-in with the second Gemini subscription,
   then quit.
3. Check the login exists without reading it:
   `test -f <agy-b-home>/.gemini/antigravity-cli/antigravity-oauth-token && echo present`
   and make sure it is mode 600: `chmod 600` on that file if needed.
4. Check the usage of b alone: `HOME=<agy-b-home> agy --prompt /usage --output-format json`
   must show the second subscription's quota.
5. Write the binding, mode 600:
   `{"schema_version": 1, "accounts": {"b": {"agy_home": "<agy-b-home>"}}}`
   to `agy_accounts.json` in the machinery [user config directory](user-config-directory.md).
6. With a release that carries this change deployed, the Monitor's scheduler probes
   `gemini:b` on its next refresh (it reads the binding file on every refresh; no restart).
   Confirm `/api/state/routing-budget` has `agy_accounts["agy:gemini:b"]` with a fresh
   reading and `pools["agy:gemini:b"]`.
7. Canary: `dispatch --agent agy --agy-account b --mode read-only --dry-run ...` shows
   `agy_pool: agy:gemini:b`; then one real read-only dispatch on b settles `done`.
8. Write canary: one real `--mode workspace-write` dispatch on b whose stderr log has
   `agy_account_projection: verified`, settles `done`, and whose run moved b's meter
   (`agy_accounts["agy:gemini:b"]`), not a's.

To go back to one account, move `agy_accounts.json` away; nothing else needs changing.
