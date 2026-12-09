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
  is `agy:gemini:b`.

While `agy_accounts.json` does not exist the fleet has one AGY account and nothing changes:
no task record carries `agy_account`, no `agy_accounts` routing-budget section, pool row,
Monitor routing pool or `/usage` probe for b exists, and the pace file's AGY routes are not
applied.

## What account b runs

- Read-only and workspace-write AGY dispatches. Neither moves the worker's `HOME`, so the
  worker keeps its Git identity, gh relay and tool configuration; only the login AGY finds
  there changes:
  - the read-only sandbox gives AGY a private home and copies one login into it; for
    account b it copies b's login instead;
  - the write boundary's `HOME` is an overlay that is empty except for the toolchain, with
    the login file bound writable at its usual path. For account b it binds b's login file
    there, from the descriptor it checked (`--bind-fd`), so a token refresh lands in b's
    own login and the user's login is not in the run's view.
  Another mode (an orchestrator turn) refuses with `agy_account_mode_unsupported`.
- Gemini models only. A Claude or GPT pin on b refuses with `agy_account_model_unsupported`.
- Formal reviews keep account a, as Claude and Codex reviews keep their default account.

Refusals are value-free codes (`AGY_ACCOUNT_REFUSED: <code>`) raised before any task record
or worktree exists: `agy_account_unbound`, `agy_account_binding_invalid`,
`agy_account_home_not_private`, `agy_account_binding_is_default`,
`agy_account_not_logged_in`, `agy_account_login_not_private`,
`agy_account_ambient_conflict` (an AGY or Gemini API key in the environment),
`agy_account_mode_unsupported`, `agy_account_model_unsupported`.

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
| Dispatch admission meter and hold (write runs) | `agy:gemini` | `agy:gemini:b` |
| Monitor routing page | `AGY Gemini` | `AGY b Gemini` |

## Adding the second login (host steps, operator or CTO)

Run these as the fleet user on the host. Never print or copy the login file.

1. Create a private home for account b:
   `install -d -m 700 <agy-b-home>`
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
   `agy_pool: agy:gemini:b`; then one real read-only dispatch on b settles `done`, and one
   small workspace-write dispatch on b (`--mode workspace-write`) pushes its branch with the
   worker's usual Git identity.

To go back to one account, move `agy_accounts.json` away; nothing else needs changing.
