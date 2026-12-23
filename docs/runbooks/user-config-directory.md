# Machinery user config directory (#2405)

Machinery reads its private per-user configuration from the `machinery` directory under the user
config root: `$XDG_CONFIG_HOME` when it is an absolute path, else `$HOME/.config`. The old directory
name, `learn-ukrainian`, is a read fallback for one release. The next release drops it.

The Python readers and the launcher's `driver-scope.env` reader share
`lu_machinery/common/user_config.py` (invoked via `LU_PYTHON` from
`lu_machinery/lib/driver_scope.sh`), and the project-state reporter unit clears
any inherited `LEARN_UKRAINIAN_PYTHON` and loads `learn-ukrainian/` then
`machinery/` with native optional systemd `EnvironmentFile=-` directives
(merging variables across both files, with `machinery/` winning per variable).
Sandbox masking of the `machinery/` directory in the AGY and native worker
boundaries lands separately.

## How a file is found

Each resolver-backed file (Python readers and `driver-scope.env`) is looked up on its own:

1. An override variable, where the reader has one (`LU_CLAUDE_ACCOUNTS_FILE`, `LU_AGY_ACCOUNTS_FILE`,
   `LU_OPSEC_NEEDLES_FILE` and so on), wins. No fallback applies to it.
2. A file present in `machinery/` is read, even when the old directory holds one too.
3. Otherwise a file present in `learn-ukrainian/` is read.
4. Otherwise the reader gets the `machinery/` location, so a file created there is in the new directory.

The project-state reporter's `machinery.env` is loaded directly by systemd with two optional
`EnvironmentFile=-` directives (`learn-ukrainian/` first, then `machinery/`), so systemd merges
variables from both files and assignments present only in the legacy file stay active until removed
from both or dropped in the next release.

Only "no such file" counts as absent. If the entry in `machinery/` cannot be checked (a directory
that cannot be searched, for example) or is a broken link, the reader meets that error. It never
takes the old copy. Dispatch admission refuses unreadable settings, and AGY account b stays configured
and reports its binding error.

A reader whose missing file means "off" (scanner needles, the CTO safe mode, model pauses and role
bans) that finds the old entry gone between finding and reading it reads the `machinery/` entry
instead, so a host move cannot switch it off. A pause or role policy entry that is present but cannot
be read (a broken link too) refuses dispatch.

## Model pauses and preferences

`model-pause.json` is the one source of model pauses, headroom stops and reviewer preferences:

```json
{
  "pauses": [{"pattern": "claude-opus-*", "until": "2026-10-12T07:00:00Z", "reason": "weekly reset"}],
  "headroom": [{"lane": "claude", "pattern": "claude-*", "max_weekly_used_pct": 87}],
  "prefers": [{"pattern": "gpt-6.2-sol", "until": "2026-10-12T07:00:00Z", "reason": "spend this pool first"}]
}
```

- Every pause and preference needs an `until` in UTC and stops applying at that time.
- A preference puts a matching reviewer first among eligible candidates of equal fit and quality tier. It
  never makes a candidate eligible. The resolver names an applied one with `MODEL_PREFERRED`, and an applied
  pause with `MODEL_PAUSED`.
- A malformed file keeps the last good policy in force and sends one Fleet Comms alert per rejected version.
  With no last good policy, dispatch and review selection refuse with `MODEL_PAUSE_POLICY_INVALID`. Removing the
  file lifts every entry.

`python -m lu_machinery.agent_runtime.model_pause` prints the policy in force and marks the entries that apply
now. Run it after each edit.

Three files always use `$HOME/.config`, never `$XDG_CONFIG_HOME`, as they did before the rename:
`model-pause.json`, `model-roles.json`, and `cto-seat/safe-mode.json`. A process that runs with
a private config root still sees the operator's pauses, role bans and the CTO seat's safe mode.

## Files

`claude_accounts.json`, `claude-default-account`, `codex_accounts.json`, `agy_accounts.json`,
`gemini_api_accounts.json`, `openai_api_accounts.json`,
`subscription_ends.json`, `budget_pools.json`, `dispatch-admission.env`, `disk-census.json`,
`driver-lanes.local.json`, `driver-scope.env`, `opsec-needles.json`, `model-pause.json`,
`model-roles.json`, `cto-seat/safe-mode.json`, `agent-github-app/` and the reporter's `machinery.env`
(the Monitor unit's optional `monitor.env` is commented out in the template).

## Moving a host

Wait for a release that includes both these changes and the separate sandbox
masking of `machinery/` before placing private files in `machinery/`. The CTO
owns the host move.

Copy each file into `machinery/` as follows.

1. Copy the file (or the `agent-github-app/` directory) into `machinery/` under a temporary name, with
   its mode and owner unchanged (`cp -p`, `cp -pR` for a directory).
2. Rename the copy to its real name. A rename is atomic, so no reader sees a partly written file;
   from this point the new copy wins.
3. Keep the old copy until the next release removes the fallback, then delete it. A process that
   found the old copy just before the rename still reads it, so no reader falls back to built-in
   defaults or treats a policy as off during the move.

A host can move file by file: each one is found wherever it is. For resolver-backed files
(everything read through `lu_machinery/common/user_config.py`), edit only the new copy after the
move: the new file wins as a whole and the old copy is ignored. The project-state reporter's
`machinery.env` is an exception: systemd merges both optional `EnvironmentFile=-` directives in
order (`learn-ukrainian/` first, then `machinery/`), so any assignment present only in the legacy
file stays active during the fallback release. Retiring a reporter variable before the next release
drops the legacy directive requires removing it from both copies.

Do not copy `cto-seat/safe-mode.json` until the supervisor that writes it writes the new path. Once a
new copy exists, the supervisor's updates to the old path are ignored, and the CTO seat would not see
safe mode.

Anything outside this repository that writes into the old directory must be pointed at the new one
before the next release removes the fallback.
