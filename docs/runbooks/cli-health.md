# Fleet Agent CLI Health Check

`lu_machinery.cli_health` reports, for every configured fleet agent CLI, the
installed version, the latest released version, whether it is behind, and
whether it is signed in. It emits JSON on stdout (and optionally `--json-out`)
and a Prometheus textfile (`--prom-out`) for a Prometheus textfile collector
so monitoring can alert before a stale or logged-out CLI breaks a
dispatched worker (machinery #1078).

## Command

```bash
.venv/bin/python -m lu_machinery.cli_health check
```

Write a Prometheus textfile atomically (for a host timer wired in
`infra-private`):

```bash
.venv/bin/python -m lu_machinery.cli_health check \
  --prom-out <textfile-dir>/lu_cli_health.prom \
  --quiet
```

Filter to specific CLIs:

```bash
.venv/bin/python -m lu_machinery.cli_health check --cli cursor-agent --cli claude
```

## Source Configuration

Fleet CLIs are declared in `lu_machinery/config/stack_pins.yaml` under each
agent CLI's `cli_health:` block. Adding a new CLI to `stack_pins.yaml` (or to a
custom YAML passed via `--config`) requires no code change.

Current fleet CLIs and their interfaces:

| CLI | Installed version | Latest release source | Sign-in status interface |
| --- | --- | --- | --- |
| `agy` | `agy --version` | Antigravity CLI release manifest (`url_json`) | `agy models` |
| `claude` | `claude --version` | npm `@anthropic-ai/claude-code` | `claude auth status --json` |
| `codex` | `codex --version` | npm `@openai/codex` | `codex login status` |
| `codexbar` | `codexbar --version` | GitHub `steipete/CodexBar` | none (`unknown`) |
| `cursor-agent` | `cursor-agent --version` (channels below) | legacy: `https://cursor.com/install`; unified: `https://x.ai/cli/unified/latest` | `cursor-agent status --format json` |
| `grok` | `grok --version` (channels below) | legacy: npm `@xai-official/grok`; unified: `https://x.ai/cli/unified/latest` | `grok models` |
| `opencode` | `opencode --version` | npm `opencode-ai` | `opencode auth list` |

### Build channels

One alias can name different builds. On 2026-12-01 a background update pointed
`cursor-agent` and `agent` at the unified Grok Build 2.x CLI (machinery-infra
#1777). That build prints `grok 2.0.6 (<commit>, public 1.0.97) [unified]`; the
legacy Cursor CLI prints a date-and-commit version such as `2026.12.01-2cce722`.
The legacy Grok CLI prints `grok 1.0.97 (<commit>) [stable]`. A `cli_health`
entry with `channels:` lists each build it may be: a `version_pattern` that must
match the whole banner, with one group for the version, and that build's own
`latest` source. The banner must match exactly one channel. That channel's latest
source applies, and the JSON row names it in `channel`. A banner that matches no
channel or several channels is `unknown_build` or `ambiguous_build`: `installed`,
`latest` and `behind` are `unknown` and `check_ok` is `0`. A unified install is
never compared with legacy releases (a false "behind"), and a legacy install is
never compared with unified releases (a false "current"). A current install keeps
`behind=0`. An entry has either `latest` or `channels`, never both.

The legacy channel of `cursor-agent` is the legacy probe for the legacy binary,
unchanged. The unified channel reads the official stable pointer. Sign-in uses
the entry's one `auth` command for both channels. If the unified build does not
keep the legacy `status --format json` contract, its sign-in state is `unknown`
and `check_ok` is `0`; it is never green. The qualification below captures that
output before any change to the status contract.

The dispatcher reads the same banner, from the executable it is about to start
(`lu_machinery/dispatcher/providers/cursor.py`, `cli_build`). It refuses an
unknown or ambiguous build for every task. It refuses a unified build for any run
that can become a review of record (read-only, with `--branch` or `--pr`; typed
`cursor_cli_build_unqualified`). The read-only write boundary records the build
it started in its receipt (`cli_build`: channel, version, banner, entry point,
SHA-256, and whether it was unchanged at exit). The Cursor contract-canary
receipt carries channel, version, banner and SHA-256.

## Grok Build 2.x qualification (machinery-infra #1777)

claude-cto runs this procedure before any change that admits the unified build
for formal review (phase 2). It produces evidence only. It changes no route,
alias or account. Stop at the first failed step and record which step failed.

1. **Isolated install.** Use an operator-approved runner. Download the release
   named by `https://x.ai/cli/unified/latest` from the official asset URL into a
   new private directory under `~/.local/lib/grok-build-qualification/<version>/`.
   The read-only write boundary restores `.local/lib` read-only. Check the
   download against the official `.sha256` before you run it. Save it as
   `agent-host`, the entry point name `cli_build` accepts, and create a
   `cursor-agent` symlink to it in the same directory. Never run the vendor installer, `update`,
   `cursor-agent update --channel ...` or a login. Never repoint
   `~/.local/bin/cursor-agent`, `agent` or `grok`.
2. **No background update.** Record the binary's SHA-256 before every step and
   after every step. If it changes, a background update ran: stop. Run the
   qualification only with an explicit `PATH` whose first entry is the isolated
   directory. Production dispatches keep their own `PATH`.
3. **Identify.** Run `cli_build` on the isolated `cursor-agent` and keep its
   output: channel `unified`, version, banner and SHA-256. Also capture the
   resolved alias chain, `--help`, the headless/print and permission help, and
   the `status --format json` and `whoami` output with values redacted. Never
   keep raw account values.
4. **Inputs.** Use only public throwaway inputs: a scratch clone of a public
   repository, and a synthetic prompt and fixture whose SHA-256 you freeze in
   advance. Use no private repository, secret or personal data.
5. **Canaries.** Run one workspace-write canary and one read-only canary at a
   pinned head with no `--branch` and no `--pr`. A canary is not a review of
   record, and only canaries may run on the unified build. The read-only canary
   receipt must show the unified `cli_build` with `stable: true`, a terminal
   success, a single runtime-reported model that maps to `grok-4.7` at high
   effort, positive per-run usage and an unchanged worktree.
6. **Evidence to capture.** Keep the binary SHA-256 before and after, the full
   banner, the entry point, the help and status shapes, both task records and
   receipts, the sanitized `system/init` and `result` stream frames, the
   per-run usage and a fresh pool reading labelled by account and window.
7. **Stop conditions.** Stop if any of these happens: the downloaded file does
   not match the checksum; the binary changes during the run; the build is
   `unknown` or `ambiguous`; the build has no Cursor-compatible print mode,
   stdin input or permission flags; it reports no executed model or variant,
   reports a variant other than high, or reports two models; the stream is not
   the legacy `system/init` contract; the status contract is unknown; the pool
   reading is unknown, stale or for the wrong account; any write lands outside
   the canary's owned path. Record the stop and do not admit the build.

A run that passes every step is evidence for the phase 2 admission. It admits
nothing on its own: admission is a reviewed code change, approved per
`model-assignment.md`.

## Prometheus Metrics

| Metric | Labels | Meaning |
| --- | --- | --- |
| `lu_cli_health_info` | `cli`, `installed`, `latest`, `signed_in` | Always `1`. `signed_in` is `"1"`, `"0"`, or `"unknown"`. |
| `lu_cli_health_behind` | `cli` | `1` when installed is older than latest, `0` when current. Omitted when version lookup fails or is incomparable (never emitted as `0` on error). |
| `lu_cli_health_signed_in` | `cli` | `1` when signed in, `0` when signed out. Omitted when sign-in status is unknown or unsupported. |
| `lu_cli_health_check_ok` | `cli` | `1` when all configured probes for that CLI succeeded, `0` otherwise. |
| `lu_cli_health_last_run_timestamp_seconds` | — | Unix epoch seconds when the check completed. |

Suggested PromQL alert expressions (configured in `infra-private`):

- Behind CLI: `lu_cli_health_behind == 1`
- Signed-out CLI: `lu_cli_health_signed_in == 0`
- Failing probe: `lu_cli_health_check_ok == 0`
- Stale collector output: `time() - lu_cli_health_last_run_timestamp_seconds > 25200` (`interval_s + margin_s` from `cli_health_schedule` in `lu_machinery/config/stack_pins.yaml`; `lu-cli-health.timer` runs every 6h)

## Security & Failure Semantics

- **No credential leakage**: sign-in probes use each CLI's own status command or
  a documented status file and extract only an allowlisted boolean or bounded
  state. Tokens, emails, account IDs, raw command output, and file contents are
  never emitted to JSON, metrics, or logs. `--json-out` is written atomically
  with mode `0600`; `--prom-out` (non-secret metrics only) is staged at `0600`
  and finalized at `0644` so a separate collector service user can scrape it.
- **Fail closed**: a failing or missing version command sets `check_ok=0` and
  `behind="unknown"` (omitted in Prometheus) rather than reporting `behind=0`.
  Non-HTTPS URLs, path-bearing executables, symlinks on status files or output
  destinations, and malformed configs are refused.
- **Non-goals**: this command is read-only. It never upgrades a CLI, never
  initiates sign-in, and never modifies credentials.
