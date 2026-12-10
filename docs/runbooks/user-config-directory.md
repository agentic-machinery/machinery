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
quietly takes the old copy, and it never treats that entry as missing: the launcher's driver limits
(`DRIVER_SCOPE_REFUSED reason=config-unreadable`) and dispatch admission refuse instead of applying
built-in limits, and AGY account b stays configured and refuses with its typed reason.

A reader whose missing file means "off" (scanner needles, the CTO safe mode, model pauses and role
bans) that finds the old entry gone between finding and reading it reads the `machinery/` entry
instead, so a host move cannot switch it off. A pause or role policy entry that is present but cannot
be read (a broken link too) refuses dispatch; a pause file that reads but is not valid JSON still
means no pauses, as before this change.

Two files always use `$HOME/.config`, never `$XDG_CONFIG_HOME`, as they did before the rename:
`model-pause.json` with `model-roles.json`, and `cto-seat/safe-mode.json`. A process that runs with
a private config root still sees the operator's pauses, role bans and the CTO seat's safe mode.

The reporter unit cannot choose one file, so it reads both: the unit starts if either
`machinery.env` exists. It loads the old file first and the new one second, so a value set in both
comes from the new file. The start itself, on the configured interpreter and before it hands over to
the reporter, applies the resolver's rule to both files and then checks the effect in the environment
the reporter gets: each file must be absent ("no such file") or a readable regular UTF-8 file without a
byte order mark or a NUL byte, and every `KEY=VALUE` line in them (the new file's over the old one's)
must be in that environment, as written or as systemd unquotes it (`KEY="a value"`). A file that cannot
be looked up (a directory without search permission, for example), a broken link, an unreadable file,
or a setting systemd dropped stops the start, rather than being skipped. A line continued with a
backslash also stops it.

## Files

`claude_accounts.json`, `claude-default-account`, `codex_accounts.json`, `agy_accounts.json`,
`subscription_ends.json`, `budget_pools.json`, `dispatch-admission.env`, `disk-census.json`,
`driver-lanes.local.json`, `driver-scope.env`, `opsec-needles.json`, `model-pause.json`,
`model-roles.json`, `cto-seat/safe-mode.json`, `agent-github-app/` and the reporter's `machinery.env`
(the Monitor unit's optional `monitor.env` is commented out in the template).

The AGY write sandbox hides both directories from the provider, and AGY read-only inputs are refused
from both, under a custom `$XDG_CONFIG_HOME` as well as under `$HOME/.config`. Native read-only
workers hide both directories where they resolve (a linked directory at its target), not their
root, which may hold a checkout. The dispatcher creates a missing one (mode 0700) before the worker
starts, so a file a host move or an account setup puts there later stays hidden; a path the worker
must read inside one refuses the launch.

## Moving a host

After a release with the resolver is installed, copy each file into `machinery/`:

1. Copy the file (or the `agent-github-app/` directory) into `machinery/` under a temporary name, with
   its mode and owner unchanged (`cp -p`, `cp -pR` for a directory).
2. Rename the copy to its real name. A rename is atomic, so no reader sees a partly written file;
   from this point the new copy wins.
3. Keep the old copy until the next release removes the fallback, then delete it. A process that
   found the old copy just before the rename still reads it, so no reader falls back to built-in
   defaults or treats a policy as off during the move.

A host can move file by file: each one is found wherever it is. Edit only the new copy after the move;
the new one wins and the old one is ignored.

Do not copy `cto-seat/safe-mode.json` until the supervisor that writes it writes the new path. Once a
new copy exists, the supervisor's updates to the old path are ignored, and the CTO seat would not see
safe mode.

Anything outside this repository that writes into the old directory must be pointed at the new one
before the next release removes the fallback.
