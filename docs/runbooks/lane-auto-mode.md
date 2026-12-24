# A driver lane in auto mode

One lane, `kube-dojo`, runs Claude Code in auto mode for a week (#3456 AC-07). The other Claude lanes keep
`--dangerously-skip-permissions`. In auto mode a second model, the classifier, judges each action before it runs.
Our guard hooks run as before.

## How it is set up

| Part | Where | What it does |
| --- | --- | --- |
| Mode | `provider_args` of the lane in `lu_machinery/config/driver_lanes.json` | `--permission-mode auto` |
| Settings | `launcher_auto_mode_settings` in `lu_machinery/launchers/claude.sh` | Added by the launcher to every Claude lane in auto mode. A caller still cannot pass `--settings` |
| Watch | `lu_machinery/ops/context_guard.py` | Tells `claude-cto` about an open question |

The settings hold two things:

- `permissions.denyInsteadOfPrompting`: Claude refuses an action instead of asking a question that nobody answers.
- One `autoMode.allow` entry: `lu_machinery.publish pr-merge` with `--match-head`, for our two repositories. Without it
  auto mode blocks every merge, because no person approved the pull request. `gh pr merge`, `--admin` and other
  repositories stay blocked.

Dispatching a worker needed no entry. A normal allow rule such as `Bash(.venv/bin/python -m lu_machinery.publish *)`
does not work: auto mode drops wildcard rules for an interpreter.

## What happens after repeated blocks

From the [official page](https://code.claude.com/docs/en/permission-modes#when-auto-mode-falls-back), read on
2026-12-24, and tried on Claude Code 2.1.357:

- After 3 blocks in a row or 20 in total, a session with a screen asks a question. These numbers cannot be changed.
- The first question after three blocks in a row closes itself after two minutes and counts as a refusal. The next one
  in that run waits until somebody answers.
- With `denyInsteadOfPrompting` there is no such question. Claude reads the refusal and goes on.

Some dialogs can still open, for example the one that asks whether to trust a folder. The watch runs every 5 minutes. It
sends `claude-cto` a `CTO-ALERT ... waits for an answer` on the first run that sees a dialog, then every hour. It types
nothing while a dialog is open, because Enter would choose "Yes".

## Start

The mode, the settings and the watch are all part of a release. The lane must wait for the first release that contains
them: the host settings cannot change `provider_args`, and an older watch would type into an open question.

1. Check that the host's `driver-lanes.local.json` names no `wrapper` for `kube-dojo`. A wrapper replaces the launch
   command, and with it the mode.
2. Claude adds the `autoMode` rules of the account to ours. Run `claude auto-mode config` with the lane's
   `CLAUDE_CONFIG_DIR` and compare it with `claude auto-mode defaults`. If `allow` holds more than the defaults, ask
   `claude-cto` before you start.
3. Start the lane as usual. The bottom of its screen must show `⏵⏵ auto mode on`.
4. If it asks whether to trust the folder, answer once by hand. "No, exit" is preselected.

## Switch back

Set the lane's `provider_args` in `driver_lanes.json` to `["--dangerously-skip-permissions"]`. That is the only change.
It takes effect at the next start of the lane after the release that contains it.

To switch back before that release, stop the lane and start it by hand. An automatic relaunch goes back to auto mode
until the release is installed.

```bash
lu_machinery/start-kube-dojo-driver.sh -- --dangerously-skip-permissions
```

## The table after a week

Run it on the host of the lanes, with the config directory of their Claude account:

```bash
.venv/bin/python -m lu_machinery.ops.auto_mode_report --projects "$CLAUDE_CONFIG_DIR/projects" \
  --lane kube-dojo --lane practice --since 2027-01-04 --until 2027-01-11
```

`--since` is the first day and `--until` the day after the last. Give the lane in auto mode first. For a comparison with
the same lane before, run it again with earlier dates.

| Column | Meaning |
| --- | --- |
| Judged | Actions the classifier decided or should have decided |
| Blocked | Actions it refused. Each is listed below the table |
| Wrongly blocked | Read the list, count the ones the lane was right to try, and pass `--wrong <count>` |
| No verdict | The classifier failed, so the action did not run |
| Refused by our hooks | Our own guards said no. This must not fall to zero because of auto mode |
| Minutes still | Sum of all pauses over 10 minutes in the lane's session. Waiting for workers counts too, so compare lanes |
| Work landed | Merged pull requests of the lane's repository. Pass `--landed` once for each lane |

```bash
gh pr list --repo kube-dojo/kube-dojo.github.io --state merged --limit 500 \
  --search "merged:2027-01-04..2027-01-10" --json number --jq length
```

The transcripts do not say why a pause happened. The alerts of the watch name the pauses caused by a dialog.
