# Machinery user config directory (#2405)

Machinery reads its private per-user configuration from the `machinery` directory under the user
config root: `$XDG_CONFIG_HOME` when it is an absolute path, else `$HOME/.config`. The old directory
name, `learn-ukrainian`, is a read fallback for one release. The next release drops it.

Code: `lu_machinery/common/user_config.py` is the one resolver. Every reader goes through it, except
two that cannot import it: the launcher's bash reader of `driver-scope.env`
(`lu_machinery/lib/driver_scope.sh`, which applies the same rule) and the project-state reporter unit
(`packaging/systemd/learn-ukrainian-project-state-reporter.service`, see below).

## How a file is found

Each file is looked up on its own:

1. An override variable, where the reader has one (`LU_CLAUDE_ACCOUNTS_FILE`, `LU_AGY_ACCOUNTS_FILE`,
   `LU_OPSEC_NEEDLES_FILE` and so on), wins. No fallback applies to it.
2. A file present in `machinery/` is read, even when the old directory holds one too.
3. Otherwise a file present in `learn-ukrainian/` is read.
4. Otherwise the reader gets the `machinery/` location, so a file created there is in the new directory.

Only "no such file" counts as absent. If the entry in `machinery/` cannot be checked (a directory
that cannot be searched, for example) or is a broken link, the reader meets that error. It never
quietly takes the old copy.

Two files always use `$HOME/.config`, never `$XDG_CONFIG_HOME`, as they did before the rename:
`model-pause.json` with `model-roles.json`, and `cto-seat/safe-mode.json`. A process that runs with
a private config root still sees the operator's pauses, role bans and the CTO seat's safe mode.

The reporter unit cannot choose one file, so it reads both: the unit starts if either
`machinery.env` exists. It loads the old file first and the new one second, so a value set in both
comes from the new file.

## Files

`claude_accounts.json`, `claude-default-account`, `codex_accounts.json`, `agy_accounts.json`,
`subscription_ends.json`, `budget_pools.json`, `dispatch-admission.env`, `disk-census.json`,
`driver-lanes.local.json`, `driver-scope.env`, `opsec-needles.json`, `model-pause.json`,
`model-roles.json`, `cto-seat/safe-mode.json`, `agent-github-app/` and the reporter's `machinery.env`
(the Monitor unit's optional `monitor.env` is commented out in the template).

The AGY write sandbox hides both directories from the provider.

## Moving a host

After a release with the resolver is installed, move each file into `machinery/` with its mode and
owner unchanged, then remove the old copy. A host can move file by file: each one is found wherever
it is. Do not leave a different copy in both places; the new one wins, and the old one is ignored.

Anything outside this repository that writes into the old directory must be pointed at the new one
before the next release removes the fallback.
