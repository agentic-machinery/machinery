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

- **Account a** is the user's own home. It keeps today's behaviour, pool `agy:gemini`.
- **Account b** is bound in the private file `agy_accounts.json` (in the learn-ukrainian
  user config directory; `LU_AGY_ACCOUNTS_FILE` overrides it, empty means none). Its pool
  is `agy:gemini:b`. The Monitor and the dispatcher each read the binding in their own
  environment, so keep it at the default location (or set the same absolute override for
  both). `dispatch` makes a relative override absolute in its own directory before admission;
  any other reader refuses a relative one (`agy_account_binding_relative`), and so does the
  write boundary.

While `agy_accounts.json` does not exist the fleet has one AGY account and nothing changes:
no task record carries `agy_account`, no `agy_accounts` routing-budget section, pool row,
Monitor routing pool or `/usage` probe for b exists, and the pace file's AGY routes are not
applied.

## What account b runs

- Read-only AGY dispatches only. The dispatcher's read-only sandbox already gives AGY a
  private home and copies one login into it; for account b it copies b's login instead.
  A native AGY write runs outside any boundary on the user's own home, so a write dispatch
  on b refuses with `agy_account_write_unsupported` and an orchestrator turn with
  `agy_account_mode_unsupported`. Workspace-write on b is the named next step on #2383.
- Gemini models only. A Claude or GPT pin on b refuses with `agy_account_model_unsupported`.
- Formal reviews keep account a, as Claude and Codex reviews keep their default account: a
  review pinned to b refuses with `agy_account_review_unsupported`.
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
`agy_account_ambient_conflict` (an AGY or Gemini API key in the environment).

## Choosing the account

`dispatch --agent agy --agy-account a|b`, optionally with `--account-reason`. An unpinned
AGY dispatch on a two-account fleet takes the account furthest behind pace
(`dispatcher/pool_pace.py`, pools `agy:gemini` and `agy:gemini:b` in
`config/pool_pace.yaml`), else a. A review keeps a. `--dry-run` prints `agy_account`,
`agy_pool` and `agy_home` (the login's home directory, never the login itself).

## Meters, pace and holds

| Concern | Account a | Account b |
| --- | --- | --- |
| Usage probe | `agy /usage` on the user's home (usage key `gemini`) | `agy /usage` with `HOME` set to b's home (usage key `gemini:b`) |
| Routing budget | `agents.gemini` | `agy_accounts["agy:gemini:b"]` |
| Pool view and pace | `pools["agy:gemini"]` | `pools["agy:gemini:b"]` (subscriptions row `AGY b Gemini`) |
| Plan headroom (`model_pause` `gemini` entries) | lane `gemini` | the same entries on lane `gemini:b` |
| Runtime headroom | usage records (all written on account a) | only records labelled `agy_account: b` |
| Dispatch admission meter | `agy:gemini` | `agy:gemini:b` (write runs only; b runs none) |
| Monitor routing page | `AGY Gemini` | `AGY b Gemini` |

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
   to `agy_accounts.json` in the learn-ukrainian user config directory.
6. With a release that carries this change deployed, the Monitor's scheduler probes
   `gemini:b` on its next refresh (it reads the binding file on every refresh; no restart).
   Confirm `/api/state/routing-budget` has `agy_accounts["agy:gemini:b"]` with a fresh
   reading and `pools["agy:gemini:b"]`.
7. Canary: `dispatch --agent agy --agy-account b --mode read-only --dry-run ...` shows
   `agy_pool: agy:gemini:b`; then one real read-only dispatch on b settles `done`.

To go back to one account, move `agy_accounts.json` away; nothing else needs changing.
