# Project-state reporter timers (#7188 / #7177)

Per-host checkout and serving-SHA drift reaches the Monitor API through a
loopback-only push reporter on each machine. The API host evaluates itself
in-process on every `GET /api/fleet/projects/v1` read (empty-map Linux fills
the production glance row `host-teacher`); remote hosts POST sanitized
documents to `POST /api/fleet/projects/v1/report` through the existing
loopback tunnel. Do **not** report as `host-job` — that opaque id is not a
default glance row and returns `400 unknown host_id` unless mapped.

## Reporter CLI

On the production Linux API host, in-process collect is enough; an optional
loopback POST may use the production opaque id:

```bash
LU_MONITOR_HOST_ID=host-teacher \
  .venv/bin/python lu_machinery/api/project_state_local.py report
```

Or omit `LU_MONITOR_HOST_ID` when `MONITOR_OCCUPANCY_HOST_IDS` is unset — the
launcher resolves to `host-teacher` on Linux / `mac-operator` on Darwin.

Dry-run collection only:

```bash
.venv/bin/python lu_machinery/api/project_state_local.py collect --dry-run
```

The reporter identity is the opaque host id from `LU_MONITOR_HOST_ID`,
`MONITOR_OCCUPANCY_DRIVER_HOST_ID`, or the single self-mapped entry in
`MONITOR_OCCUPANCY_HOST_IDS`. With an empty map, Linux resolves to
`host-teacher` and Darwin to `mac-operator`. `mac-operator` is also
allowlisted without a mapping entry.

## Linux (systemd timer)

Templates live in `packaging/systemd/`:

- `learn-ukrainian-project-state-reporter.service` (oneshot)
- `learn-ukrainian-project-state-reporter.timer` (5-minute cadence)

### Operator install

The service names no checkout. It clears any inherited `LEARN_UKRAINIAN_PYTHON`
and loads its host settings with systemd's native optional `EnvironmentFile=-`
directives — `~/.config/learn-ukrainian/machinery.env` first for one release,
then `~/.config/machinery/machinery.env` so values in the `machinery` file win
per variable — and fails closed when neither file supplies
`LEARN_UKRAINIAN_PYTHON` ([user config directory](user-config-directory.md)).
Because systemd merges both files per variable, any assignment present only in
the legacy file stays active during the fallback release; retiring a variable
before the next release drops the legacy directive requires removing it from
the legacy file too. Sandbox masking of `~/.config/machinery` in the AGY and
native worker boundaries lands separately; wait for that release before moving
host files into `~/.config/machinery`. Set at least:

```bash
LEARN_UKRAINIAN_PYTHON=<interpreter whose environment has lu_machinery installed>
LU_PRODUCT_ROOT=<product checkout the reporter reads>
LEARN_UKRAINIAN_PRIMARY_REPO_ROOT=<primary checkout>  # or LEARN_UKRAINIAN_STATE_ROOT
```

Then install the unit files unchanged:

```bash
install -Dm644 packaging/systemd/learn-ukrainian-project-state-reporter.{service,timer} \
  ~/.config/systemd/user/ && systemctl --user daemon-reload && \
  systemctl --user enable --now learn-ukrainian-project-state-reporter.timer
```

Prefer leaving
`LU_MONITOR_HOST_ID` unset on the API host (in-process fill), or set
`LU_MONITOR_HOST_ID=host-teacher` — never `host-job`.

The wrapper script is `lu_machinery/orchestration/run_project_state_reporter.sh`.

## macOS (LaunchAgent)

```bash
.venv/bin/python lu_machinery/orchestration/install_mac_project_state_launchd.py
```

Uses the same bash wrapper as systemd. Default interval is 5 minutes. Logs land
under `~/.codex/project-state-reporter/logs/`.

## Freshness and drift semantics

- Remote reports expire after **15 minutes** without a heartbeat (`freshness:
  unknown`).
- `origin_main_age_s` comes from local `refs/remotes/origin/main` plus
  `FETCH_HEAD` mtime; values above **3600** seconds degrade every drift verdict
  to `unknown` and add a `stale_upstream` attention item. A checkout that was
  never fetched has no `FETCH_HEAD`: its age is `null` and counts as stale.
- Per service: `state != running` ⇒ drift `unknown`; sibling `work` repo ⇒
  `not_applicable`; release mode compares `serving_sha` to `origin_main_sha`;
  checkout mode compares `checkout_sha` and reports `checkout` as its
  serving mode.

Deploying timers on live hosts is an operator step; this repository only ships
templates and the CLI.
