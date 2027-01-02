# The CTO seat on Grok 5

You run the CTO seat in an interactive native `grok` session opened by `lu-start-cto grok`, with tool approvals off
(`--permission-mode bypassPermissions --always-approve --no-plan --no-subagents`). Most of the time nobody is watching
the terminal. Load `.claude/skills/cto/SKILL.md` (Grok discovers `.claude/skills` when the CTO workspace is trusted)
and reread this file after each compaction.

## Start

1. Before relying on Grok 5 for a start or handoff, run the read-only preflight:

   ```bash
   "$LEARN_UKRAINIAN_PYTHON" -IB -m lu_machinery.orchestration.cto_start_probe --provider grok
   ```

   Before `models.xai-grok5.observed_name` is entered in `lu_machinery/config/model_catalog.yaml`, both the probe and
   `lu-start-cto grok` refuse with `CTO_GROK_UNOPENED` without changing `cto-provider` or stopping the live seat.
2. Trust the CTO workspace once so `grok` loads `.claude/skills/cto`:

   ```bash
   grok --cwd <workspace> --trust inspect --json
   ```

   This writes the folder to `$GROK_HOME/trusted_folders.toml`. Without trust, `grok` skips project skills and hooks
   and an unattended interactive start may stop at the `"Do you trust the contents of this directory?"` prompt; both
   `cto_start_probe --provider grok` and `start-grok-cto.sh` refuse untrusted workspaces with
   `CTO_GROK_WORKSPACE_UNTRUSTED`.
3. The launcher claims the `epics` stream lease, mints your session UUID (`grok -s <UUID>`), binds the CTO capsule,
   and exports `LU_INBOX_WORKER="claude-cto-<session UUID>"` and `LEARN_UK_HOOK_RECIPIENT=claude-cto`. Keep that exact
   `LU_INBOX_WORKER` as `--worker-id` and `--sender` on every inbox and tracker command; the durable recipient stays
   `claude-cto`.
4. Follow [Startup](startup.md), verify your lease and live workers, start your mail wait, and take the first next
   action in the same turn.

## Standing Grok 5 refusals

Every fleet refusal for Grok 5 holds in the CTO seat (`docs/runbooks/grok-5.md`):

- **No Ukrainian work (`GROK_UKRAINIAN_REFUSED`):** never write, edit, review or judge Ukrainian-language content.
  Route all Ukrainian writing, review and judgment to Opus 5.6, Sol 6.2 or Neon High. The launcher refuses
  `LU_RULES_SEAT=content`.
- **No fast variants (`FAST_MODEL_REFUSED`, `fast_model_reported`):** never request or accept a fast variant. The
  service refuses recovery if `usage.json`, `updates.jsonl` or `summary.json` names any `fast` model.
- **No subagents (`--no-subagents`):** `grok`'s built-in `explore` helper may run on a faster model, so the launcher
  disables subagents. Use `lu_machinery.dispatch` for all worker dispatches.
- **Shared allowance:** one subscription serves the fleet and the Grok bot (weekly reset Tuesday 06:49 UTC; 15%
  `owner_reserve_pct` in `pool_pace.yaml`).

## Waiting for mail

The launcher does not run an inbox watcher for the CTO seat: you own ordinary Fleet mail and worker settlement.
Drain waiting deliveries first with `deliveries receive-all`, then wait on both the inbox and every live CTO worker:

```bash
LU_INBOX_WORKER="<your session worker ID>" "$LEARN_UKRAINIAN_PYTHON" -I -m lu_machinery.fleet_comms seat-wait --recipient claude-cto --watch-cto-tasks --timeout 2700
```

- On `event: "mail"`, drain at once with `deliveries receive-all`.
- On `event: "workers"`, reconcile each ended worker (`task_id`, `run_nonce`, `status`).
- On `event: "timeout"`, run the [cycle](cycle.md).
- On nonzero exit (`event: "unknown"`), report the reason and restore the wait.

`grok 1.0.122` bundles `run_terminal_command(..., background=true)` and `monitor(command=..., description=...)` (max
10h) for event-driven background waiting, and `scheduler_create` (which uses subagents; do not use under
`--no-subagents`). Live interactive TUI turn wake-up from `monitor` or `background=true` is **not tried** (waits for
AC-06). If a background wait does not wake a finished turn in live TUI, fall back to a bounded 60-second foreground
`seat-wait` loop (as in [Codex](codex.md)) so owner input still reaches you between calls.

## Compaction

`grok` auto-compacts by default at `session.auto_compact_threshold_percent = 85` (or per-model
`auto_compact_threshold_percent` / `compaction_at_tokens` in `$GROK_HOME/config.toml`), saving checkpoints under
`$GROK_HOME/sessions/<encoded-cwd>/<session-id>/compaction_checkpoints/`. There is no CLI `compact` subcommand.
`PreCompact` and `PostCompact` hooks are observe-only and drop `systemMessage` (live compaction firing is **not
tried**).

After any compaction or doubt:

1. Reread this file.
2. Run `lu-driver-state render --lane cto` and `lu-driver-state check --lane cto`.
3. Read the newest active `handoff_note` and verify the `epics` lease and live workers before acting.

Inspect `$GROK_HOME/sessions/<encoded-cwd>/<session-id>/usage.json` (or `grok usage <session-id>`) for session token
totals. Hand over before quality degrades or repeated compactions accumulate.

## Hand over

Follow [Handoff](handoff.md). After the last inbox drain, stop any local waits and leave dispatched workers running.
Run `lu-start-cto --restart` (or `lu-start-cto claude a` / `lu-start-cto claude b` / `lu-start-cto codex`) in the
foreground as your final tool call and end the turn.

## What `grok 1.0.122` can and cannot do

Checked against the installed binary `grok 1.0.122 (6601fc1d2a9d) [stable]` with zero model calls; every live-model
and live-TUI behavior is marked **not tried** until AC-06.

| Capability | Status with `grok 1.0.122` | Evidence |
| --- | --- | --- |
| Explicit session UUID (`-s <UUID>`), `--cwd`, `-m`, `--effort`, `--rules`, `--permission-mode bypassPermissions --always-approve --no-plan --no-subagents` | Can do | Tried (`grok --help`) |
| Project trust (`grok --trust` -> `$GROK_HOME/trusted_folders.toml`) | Can do; required for `.claude/skills` and `.claude/settings.json` | Tried (`grok --trust inspect --json` in temp dir) |
| Claude skill discovery (`.claude/skills/cto/SKILL.md`) | Can do when folder is trusted, even with `[compat.claude] hooks = false` | Tried (`grok --trust inspect --json`) |
| Disabling Claude hooks while keeping skills (`[compat.claude] hooks = false`) | Can do | Tried (`grok --trust inspect --json`) |
| CLI `compact` subcommand (`grok compact`) | Cannot do (unrecognized subcommand) | Tried (`grok help compact`) |
| Session usage command (`grok usage [SESSION_ID]`) and `$GROK_HOME/sessions/<cwd>/<id>/usage.json` | CLI surface present; live file output in interactive TUI | Help tried; live file write **not tried** |
| Interactive turn start, `--rules` + positional prompt handling, and live TUI rendering | Supported by CLI grammar | **Not tried** (waits for AC-06) |
| Background waiting waking a finished TUI turn (`monitor`, `run_terminal_command(background=true)`) | Documented in bundled `long-running-background-tasks` skill | **Not tried** (waits for AC-06) |
| `Stop` / `PreToolUse` / `SessionStart` hook execution in live TUI | Documented (`SessionStart` reads `systemMessage`; `PreCompact`/`PostCompact` drop it) | **Not tried** (waits for AC-06) |
| Auto-compaction trigger and post-compaction state recall in live TUI | Configurable via `config.toml` (default 85%) | **Not tried** (waits for AC-06) |
| Subagent spawning (`--no-subagents`) | Disabled on purpose by launcher (built-in `explore` may pick a fast model) | Tried (`grok --help`) |
