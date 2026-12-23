# Codex hooks deployment and probe

Issue #4447 established `.codex/hooks.json` as a deployed runtime config, not a
hand-edited destination file. The source of truth is
`agents_extensions/codex/hooks.json`; run `npm run agents:deploy` to refresh the
ignored `.codex/` target.

The same deploy owns the project Codex config:
`agents_extensions/codex/config.toml` → `.codex/config.toml`. Native
multi-agent V2 remains enabled, but its tool namespace is explicitly `agents`.
This avoids presenting `collaboration.spawn_agent`, which is a server-reserved
function name whose contract may not match the client schema. The namespace
setting is a compatibility fix, not a V2 disable switch.

## Fresh Codex transport health

Config presence is not behavior proof. A server-side tool-schema rejection can
kill every new process while an already-running App task remains healthy. Run a
bounded fresh worker through the same bridge used by the fleet:

```bash
.venv/bin/python -m lu_machinery.orchestration.codex_transport_health probe \
  --fresh --json
```

The probe starts a new Codex CLI process through `ask-codex` using the current
native model route and
requires its broker response to equal a unique sentinel. It writes only a
sanitized TTL receipt under ignored `batch_state/runtime/`; no prompt, response,
or raw error text is retained. A reserved `collaboration.spawn_agent` rejection
is classified as `reserved_collaboration_schema`.

Read the cached result without spending a model call:

```bash
.venv/bin/python -m lu_machinery.orchestration.codex_transport_health status --json
```

Monitor exposes the same receipt at `GET /api/runtime/transport-health`; the
endpoint never launches a model. `start-codex-driver.sh --governor` refreshes or
reuses a model-matched Sol receipt before starting Sol; a receipt for another
Codex model is not reused. Healthy transport allows the governor to inspect
native `agents.*` availability. Degraded or unknown transport fails fast with
an external-fleet disposition instead of retrying Codex or idling.

Codex hook facts verified from the current OpenAI Codex manual on 2026-07-05:

- Project-local `.codex/hooks.json` is loaded only for trusted project layers.
- `PreToolUse` and `PostToolUse` match on tool name.
- Current matcher support includes `Bash`, `apply_patch`, and the `Edit`/`Write`
  aliases for apply-patch edit paths.
- Hook command trust is separate from project trust. For automation that already
  vets the hook source, use `--dangerously-bypass-hook-trust`.

## Codex event and output contract

Re-verified against the current OpenAI Codex Hooks reference on 2026-07-26:

- Supported result hooks use `PostToolUse`; it also fires after a Bash command
  exits non-zero. Codex does not define a separate `PostToolUseFailure` event.
- A `PreToolUse` rewrite must return
  `hookSpecificOutput.permissionDecision: "allow"` with an `updatedInput`
  object. Claude's `modifiedInput` shape is not the Codex rewrite contract.
- All matching command hooks for one event launch concurrently. One matching
  command cannot keep another matching command from starting.
- Hook commands start in the session cwd. The tool's actual cwd can instead be
  present in `tool_input.workdir` or `tool_input.cwd`.

The Codex manifest therefore sends each tool event through one tracked,
deterministic entry point. For `PreToolUse` that is the native hook entry, which runs
`codex_hook_policy.py` itself. In the CTO seat, and for the other events, it is
`lu_machinery/agent_runtime/codex_hook_entry.sh`; for `PreToolUse` the shell entry adds
the seat's identity check and then starts the same policy. The policy runs the venv
guard, the local guards and the two merge guards in order in its own process
([`guard_runner.py`](../../lu_machinery/agent_runtime/guard_runner.py)), each with its
own 3–5 second fail-closed deadline; the merge guards share 20 seconds. Only when the
event text contains `merge` do the two network-backed merge guards run as concurrent
processes with separate 20-second deadlines. Results are emitted in a fixed order.
`PostToolUse` telemetry, pytest stamping and, for `Bash`, the primary-checkout
dirt audit run sequentially (the audit's pre-call snapshot runs in the
`PreToolUse` policy only after every guard allowed the call; see
[`primary-checkout-dirt.md`](primary-checkout-dirt.md), #11253). This removes the
prior seven-process Bash fan-out and the unsupported failure-event duplicate
without letting one slow merge guard starve the other.

An overdue guard ends the policy with exit code `2` and a concrete reason. Per the Codex `PreToolUse` contract, exit `2` blocks the
tool call; a timeout therefore fails closed. The entry also fails closed for
`PreToolUse` when the policy cannot start, import or finish: it preserves allow
(exit `0`, no stdout) and deny (exit `2`, stdout forwarded), and converts every
other outcome to exit `2` with one `CODEX-HOOK-POLICY-FAILED` reason line on
stderr. This includes a missing interpreter, a release without the policy
module, an `ImportError`, a crash or signal, and unexpected stdout on allow,
including non-JSON or newline-only output. Bootstrap failures before the policy
starts exit `2` with `HOOK-BOOTSTRAP-FAILED`. The manifest's 45-second outer
timeout remains a last-resort ceiling above the 3-second venv guard, local-chain,
and concurrent network-guard budgets.

No policy guard writes a Codex JSON response to stdout. Unexpected stdout is
redirected to diagnostics and fails closed, preventing multiple payloads from
corrupting the hook response.

Merge commands must name the PR explicitly. This removes the preliminary
current-branch discovery call and prevents the guard from checking one PR while
`gh` resolves another. For normal merges, independent PR metadata and check
lookups run concurrently; `--auto` branch-protection verification follows only
after those results identify the exact base.

The entry point resolves the exact tool worktree from structured hook input.
Hook bootstrap takes every root from the protected `machinery.host.v1` binding,
never from Git or worktree metadata; `LEARN_UKRAINIAN_PRIMARY_REPO_ROOT` may be
unset and refuses only when it disagrees. A dispatched write worker keeps the
binding it was admitted with until it ends, also when an install or a changed
host setting replaces the live one. Admission projects that binding into the task
scratch and records its bytes under `batch_state/worker-hook-bindings/`, named by
their SHA-256. A hook accepts a projection with such a record. Without one, for
example for a worker admitted before the records existed, the projection must equal
the live binding except for the runtime and `private_tools`. Anything else is
refused with `interpreter_binding_mismatch`. The state root, the deployed
interpreter path and the directory of the releases must stay the same while
workers run. A Stop hook whose bootstrap fails keeps
the turn going only in a driver session (`LU_DRIVER_STATE_FILE` and
`SESSION_HANDOFF_AGENT` set) and otherwise ends it, with the goal-driver Stop
exiting `1` (contract: `lu_machinery/agent_runtime/agy_hook_config.py`). Python policies use one
interpreter: `LEARN_UKRAINIAN_PYTHON` when that variable is an absolute path to
an executable file, with no fallback when it is set but invalid; otherwise the
canonical checkout's `.venv/bin/python`. A linked worktree does not need its
own `.venv`. Bare `python`/`python3` calls are rejected with one
shell-quoted, copyable command using that absolute project interpreter. If the
project interpreter is genuinely absent, the policy blocks instead of falling back to a
system interpreter.

Dispatched write providers receive the configured primary, product
(`LU_PRODUCT_ROOT`), interpreter, and optional state-root paths. These paths
also remain in the contained provider environment, so Git hooks need no manual
export. Credentials remain subject to the provider-specific allowlist.
The Git hook entry includes `step=state`, `step=root`, or `step=interpreter`
in its stderr refusal when that bootstrap step fails. Its shared resolver block
stays byte-identical to the frozen product hook contract; diagnostics belong in
the entry, outside that block.

`UserPromptSubmit` invokes the inbox hook with recipient `codex`; the shared
script retains `claude` as its default for Claude settings. A Codex session now
queries Codex-addressed messages rather than silently reporting Claude's inbox.

The native Codex CTO session (`SESSION_SEAT=cto` and `CODEX_SESSION=1`) is the
exception. Its prompt first passes `driver_state codex-cto-identity`, or the hook
refuses it with `CTO_CODEX_HOOK_REFUSED` and exit 2. The inbox hook then checks
recipient `claude-cto` as that verified worker with its stdout discarded, so a
CTO prompt gets no inbox output whether the inbox is empty, has pending mail or
cannot be read; the check's exit status and stderr still reach Codex. The CTO
reads mail only by draining its inbox explicitly (`fleet_comms deliveries
pending`, `receive` and fenced `ack` for `claude-cto`), at the points the `cto`
skill names in `references/startup.md` § 4 and `references/cycle.md` step 1.

The repository deploy manages project-local `.codex/hooks.json`; it does not
edit the separate user-level `~/.codex/hooks.json`.

## Continuity boundaries: native CLI and Desktop

The project hook layer protects and augments **Codex CLI** sessions; native
Codex still owns compaction. An ordinary Codex task receives a concise
`SessionStart` capsule and remains silent after compaction. A launcher-bound
Codex epic instead receives one bounded, exact-stream hydration capsule through
the `SessionStart` `compact` matcher. That capsule requires
`.claude/<epic>-epic/CODEX-DRIVER-HANDOFF.md`: the hook never substitutes
`INTERIM-DRIVER-HANDOFF.md` or `CLAUDE-DRIVER-HANDOFF.md`. A missing exact
Codex handoff is a blocked capsule, not a generic replay.

Codex CLI 0.146 reports `ignoring additionalContextLimit for PostCompact hook
... this event cannot emit additionalContext`. `PostCompact` may still run its
command, but cannot deliver its stdout as model context. Do not use it for
Codex hydration; keep the bounded launcher-bound capsule on `SessionStart`
with matcher `compact`.

The project interpreter must report exactly the version in the canonical
`.python-version` file (currently `Python 3.12.15`). That interpreter is
`LEARN_UKRAINIAN_PYTHON` when set to an absolute executable file, and otherwise
the canonical checkout's `.venv/bin/python`. Linked worktrees intentionally
have no local `.venv`; `SessionStart` and bare `python`/`python3` rewrites use
this interpreter and do not switch to a worktree `.venv`. A missing or
mismatched interpreter blocks a bare-interpreter rewrite instead of silently
using a system Python. Qualified interpreter commands keep their existing
behavior.

`UserPromptSubmit` inbox notices are recipient-and-native-session scoped. The
hook stores only the sorted pending message-ID list under ignored
`.agent/runtime/`, atomically replacing it when the list changes. Identical
pending IDs are shown once per session; a new pending ID is shown again. It
does not store message text, claim, or acknowledge broker messages. If a hook
cannot establish a session identity or write this local state, it fails open
and reports the notice rather than suppressing it. On the CTO path above the
same state is kept, but every notice is discarded.

Codex Desktop is different: a recorded Desktop test showed hook commands and
their UI labels run, but hook `additionalContext` was not delivered to the
task. Do not use Desktop `SessionStart`, `PostCompact`, or inbox context output
as continuity proof. Use a trusted dispatch worktree, native task context, and
the durable launcher handoff/board for a bound driver. The CLI can receive the
bounded `SessionStart` `compact` capsule after trust; Desktop hook behavior
remains manual and observational.

After changing hook sources, run `npm run agents:deploy`, then re-trust the
changed project hooks in the CLI/Desktop hook UI before testing. Verify a fresh
CLI task, a `SessionStart` `compact` event for an exact Codex-driver hydration,
an ordinary Codex compaction with no repository-authored context, and one
repeated inbox prompt. Confirm that a CLI 0.146 startup no longer prints the
`PostCompact` `additionalContextLimit` warning. The no-auth health check
remains:

```bash
.venv/bin/python -m lu_machinery.orchestration.codex_transport_health status --json
```

To roll back, revert the tracked source change and rerun `npm run agents:deploy`;
then re-trust the deployed commands. Do not delete `.agent/runtime/` inbox
watermarks, rollover packets, or local state databases as part of rollback:
old ID-only watermarks are harmless and naturally cease to match a new session.

## Session availability and rollover deadlines

`SessionStart` is an availability path with a 15-second outer ceiling. Its
subprocesses share a 12-second aggregate command budget: every 1–3 second local
deadline is clamped to the time remaining in that budget. This leaves time to
render the final JSON context instead of letting individually bounded commands
accumulate past the outer hook deadline. Hook-owned advisory locks use a
one-second bounded wait; the lock remains fail-safe, while a live but wedged
owner can no longer stall a new session indefinitely.

A durable thread lease records the harness process PID, process start time, and
machine identity. A new session reclaims the lease immediately when that exact
process is dead or the PID has been reused; it never steals from a confirmed-live
owner, regardless of heartbeat age. `heartbeat_at` is diagnostic only. If process
liveness cannot be checked, the claim fails closed and prints a CAS-scoped
`release-thread-lease --force` command bound to the observed owner and generation.
Use only that exact command after verifying the owner is gone; a confirmed-live
owner also requires the explicit `--acknowledge-live-owner` flag.

Normal `SessionEnd` runs `release-thread-lease` and leaves a released tombstone so
the next claim retains a monotonic generation fence. `SIGKILL` can skip that hook,
and can land after a claim is persisted but before SessionStart receives its
result. In that case the session must stop; do not force-release based only on a
claim timeout. A later claim will reclaim a confirmed-dead owner automatically.

Dispatched workers are exempt from the per-agent thread lease (#7827). A headless
worker launched by `dispatch.py dispatch` carries
`LEARN_UKRAINIAN_DISPATCH_TASK_ID`/`LEARN_UKRAINIAN_DISPATCH_AGENT` in its
environment (both names are allowlisted in `agent_runtime/env_sanitize.py`, name
and value lists, so the markers survive sanitization for every dispatched
provider — including a task id that contains `sk-`). The marker is the primary
signal; the layout fallback — the session checkout sitting under
`.worktrees/dispatch/<agent>/<task>/` — covers the case where the marker is
absent, because not every dispatch is write-capable: a read-only dispatch
without `--worktree` runs from the primary checkout itself. Either signal tells
the SessionStart gate to skip the lease claim entirely and log one informational
line naming the recorded owner and generation. By design, an interactive session
started from a dispatch worktree path without the marker is also treated as a
worker — layout A makes that path shape unambiguous, and such a session still
operates under the dispatching orchestrator's authority. The lease exists to
keep two interactive drivers of the same agent family from steering one queue —
a worker is launched by that driver and shares its authority, so evaluating the
lease would conflict with the orchestrator's own live claim on every dispatch.
Orchestrator sessions are unaffected: a live owner is still a conflict, and
there is still no clock-based takeover.

Broad curriculum scans, service probes, GitHub issue listings, and governance
audits were removed from the synchronous hook. The hook now points to
`/api/orient` for those optional diagnostics. Multiple pending rollovers remain
a stop condition, but SessionStart renders the existing concise exact-identity
inventory rather than injecting the full lease JSON.

`PostCompact` is not a Codex context-delivery boundary. The shared continuity
script's underlying reads remain read-only and have separate two-second
deadlines for the curriculum scan and rollover-health read under the existing
10-second outer ceiling; Codex reaches that script through `SessionStart`
`compact`.

## Pytest stamp and pre-push guard

`agents_extensions/shared/hooks/stamp-pytest.sh` is the deployed
`PostToolUse`/`PostToolUseFailure` writer, scoped to the `Bash` matcher in
both events — `.githooks/pytest_stamp.py` only inspects a Bash `command`, so
other tool payloads never pay the interpreter startup (#8529). A payload without
the word `pytest` ends the hook before it starts an interpreter (#3219). It delegates
parsing and marker identity to `.githooks/pytest_stamp.py`;
`.githooks/check-pytest-stamp.py` uses that same contract in the tracked
`pre-push` chain.

A marker is namespaced to the canonical Git common directory, exact registered
worktree, and checked-out branch. A fresh marker from another clone, worktree,
or same-named branch cannot satisfy the guard. Marker contents carry the same
identity key, so legacy, empty, or partially written marker files fail closed.

The writer requires a clean pytest summary in captured output for every
recognized command shape; event names never prove success. Masked failures,
zero-test runs, multiple pytest invocations, and collection/help-only modes do
not stamp. Only named result/output envelope fields are inspected; arbitrary
metadata and command-input strings are not trusted as test output. The exact
checkout comes from the structured Bash `cwd`/`workdir` payload. A command-level
`cd`/`pushd` is not guessed from shell text—set the tool's `workdir` instead.

Stamping remains observational and exits successfully when it cannot prove the
run. It uses the checkout or shared primary `.venv/bin/python` and deliberately
does not fall back to a system `python3`, which could belong to another checkout
or violate the repository's pinned-environment contract. The subsequent push
then fails with a rerun instruction. An intentional operator bypass remains
`git push --no-verify`.

## Primary-checkout write guard (#4448)

`guard-primary-checkout-write.py` is a `PreToolUse` guard that blocks a write
tool from dirtying tracked files in the *primary checkout* while it sits on a
protected branch (`main`/`master`). It is wired into both providers:

- Claude (`agents_extensions/shared/settings.json`): the `Bash` matcher plus a
  `Write|Edit|MultiEdit` matcher.
- Codex (`agents_extensions/codex/hooks.json`): one consolidated
  `^(Bash|Write|Edit|MultiEdit|apply_patch)$` matcher calls the deterministic
  entry point. The entry point preserves the former per-tool policy boundary:
  all Bash guards run for `Bash`, while structured edit tools run only
  `guard-primary-checkout-write.py`.

Every containment decision is delegated to
`lu_machinery.guardrails.worktree_containment` (#4444); the hook only maps each
provider payload onto the target path(s) that module classifies. Writes into a
`.worktrees/**` dispatch worktree, any other registered worktree, gitignored
local/runtime state, or paths outside the repo are allowed. On a block the hook
exits 2 and tells the agent to create/`cd` into
`.worktrees/dispatch/<agent>/<task>/`.

### Covered write surfaces

- `Write` / `Edit` / `MultiEdit` — `tool_input.file_path`.
- `apply_patch` and Codex `Edit`/`Write` aliases — file paths parsed from the
  `*** Add/Update/Delete File:` / `*** Move to:` patch headers. #4447 verified
  Codex CLI fires `PreToolUse` for `apply_patch` (see the empirical result
  below), so the guard can enforce that path for the CLI.
- `Bash` — write-capable redirection (`>`, `>>`, `&>`), `tee`, and in-place
  editors (`sed -i` / `perl -i`). A search such as `grep -E '^#.*$' notes`
  can share a command with status reads. The hash and end anchor are literal
  inside ordinary single quotes. Active ANSI-C quoting and uncertain quote
  boundaries still trigger refusal when the guard sees the ANSI-C marker.
- `Bash` git-mediated working-tree writes (**#5396**): `git apply` / `git am`,
  `git add`, `git stash pop|apply`, and `git checkout <ref> -- <path>` / `git checkout <ref> <path>` /
  `git mv` / `git rm` / `git restore --source=…` (#5517) when the effective worktree (payload cwd or
  `git -C`) is the protected primary checkout. Honors `git -C <worktree>` so
  apply-from-primary-shell into a worktree stays allowed. Rescue clean forms
  `git checkout -- <path>` and plain `git restore <path>` remain allowed.
  One-shot escape: `LEARN_UK_ALLOW_PRIMARY_GIT_WRITE=1`.

### Programs named by a variable

A real Bash parser (the pinned `machinery-shfmt` package) reads every Bash command that contains
`$` or a backtick. The guard then treats a program held in a variable like this (#2506):

| Command | Decision |
| --- | --- |
| `T=tee; $T AGENTS.md`: the value is known at that point | Judged as `tee AGENTS.md` |
| `"$LU_PYTHON" -m tool docs`, `"$LEARN_UKRAINIAN_PYTHON" …`, not set by the command | Judged as that interpreter |
| `$UNSET AGENTS.md`: unknown program, an operand names a primary path | Refused, `unresolved_program` |
| `"$TOOL" --version`, `"$TOOL" "$FILE"`: no operand is known to name a primary path | Allowed |
| Not valid Bash, and it may run a program named by a variable | Refused, `bash_syntax` |
| Any command with `$` or a backtick while the parser is missing or broken | Refused, `parser_unavailable` |

The refusal names the variable and the operand. To pass, set the variable to a literal value in the
same command, write the program's name, or work in a dispatch worktree. On `parser_unavailable`,
repair the installation (`uv sync` in a checkout, a new release on a host). A command without `$` or
a backtick still runs.

### Quoted briefs and the merge guard

Claude and Codex both check the shell command that prepares a brief. With a
quoted here-document delimiter, Markdown in the body can go to a literal data
reader such as `cat` and the file can then be read with `wc`. The merge guard
still checks the other commands. It keeps the body under scrutiny when the
reader may execute it or the delimiter is uncertain. The write guard checks
the output path independently, including any variables in that path.

### Coverage limitations (by design)

- Bash write detection is heuristic. Arbitrary write vectors — `dd of=`,
  `cp`/`mv` destinations, `python -c "open(...,'w')"`, `$EDITOR` — are **not**
  parsed. Those paths rely on physical worktree isolation plus the monitor
  tripwire (#4449) and git shim (#4450), not on this hook.
- The guard is **not** the primary Codex enforcement layer for surfaces Codex
  does not expose as hookable. #4447 confirmed Codex **CLI** `apply_patch`/`Bash`
  interception, but Codex **Desktop** direct-edit interception is unverified. If
  Desktop (or any provider) does not emit a hookable `Bash`/`apply_patch`/`Edit`/
  `Write` event, this hook cannot enforce that path — #4445/#4446/#4449 carry it
  instead.
- Enforcement is scoped to protected branches. If the primary checkout is
  deliberately on a feature branch, or git cannot resolve the branch, the hook
  stays out of the way (fail open). It is a safety net; physical isolation is the
  real guarantee.

### Run the guard regression

Use a Machinery Git checkout or linked worktree with the test dependencies installed.
From its root, collect and run the module in both dispatch-marker states. In a
linked worktree, set `PY` to the absolute path of the project interpreter.

```bash
PY=${PY:-.venv/bin/python}
(
    set -e
    marker=${LEARN_UKRAINIAN_DISPATCH_TASK_ID:-guard-regression}
    test_file=tests/test_guard_primary_checkout_write.py

    unset LEARN_UKRAINIAN_DISPATCH_TASK_ID
    "$PY" -m pytest --collect-only -qq "$test_file"
    "$PY" -m lu_machinery.common.test_slots run --slots 1 -- "$PY" -m pytest -q "$test_file"

    export LEARN_UKRAINIAN_DISPATCH_TASK_ID="$marker"
    "$PY" -m pytest --collect-only -qq "$test_file"
    "$PY" -m lu_machinery.common.test_slots run --slots 1 -- "$PY" -m pytest -q "$test_file"
)
```

The module checks payload extraction and hook decisions against temporary Git
repositories with registered dispatch worktrees. Machinery CI runs the module
through `tests/machinery_tests.txt`.

## Runtime write-cwd guard (#4446)

The hook above is a *provider-side* control that only fires for surfaces a
provider exposes as hookable. #4446 adds the complementary *runtime-side*
control: `agent_runtime.runner.invoke` — the single chokepoint every
orchestrated agent subprocess funnels through — refuses, **by construction**, to
spawn a write-capable child (`workspace-write`/`danger`) whose `cwd` is a primary
checkout sitting on a protected branch. No command-string intent parsing is
involved; the decision is a pure containment classification.

- **Reuses #4444.** The guard classifies `cwd` via
  `lu_machinery.guardrails.worktree_containment` (`classify_repo_path` +
  `is_protected_branch`). Dispatch worktrees, any other registered worktree, and
  out-of-repo paths all pass; only a primary checkout on `main`/`master` is
  refused. A cheap pre-filter skips the git plumbing for cwds outside the product
  checkout's file tree (`product_root()`).
- **Fails closed.** If the containment predicate cannot be imported, or no
  product checkout is selected (installed package without `LU_PRODUCT_ROOT`), a
  write-capable spawn is refused rather than allowed — an isolation we cannot
  prove is treated as absent.
- **Env cannot re-point the child.** `env_sanitize.build_agent_env` uses a strict
  allowlist, so `GIT_WORK_TREE`/`GIT_DIR`/`GIT_INDEX_FILE`/`PWD`/`OLDPWD` are
  dropped from the child env — a spawned agent cannot escape its worktree `cwd`
  via inherited git-discovery or shell state
  (`tests/test_env_sanitize.py::test_workdir_repointing_git_env_is_scrubbed`).

### Relationship to #4445 and the branch scoping

- **#4445 (delegate)** is the stricter, dispatch-specific CLI-arg preflight: it
  requires a worktree for *every* delegate write dispatch, branch-agnostic. The
  runtime guard is the *universal minimum* backstopping all callers, not a
  duplicate of that policy.
- The runtime guard is **protected-branch-scoped**, matching the hook (#4448),
  monitor tripwire (#4449), and git shim (#4450): the hazard is dirtying `main`.
  A primary checkout deliberately on a feature branch is a developer workspace
  and is allowed.

### Bridge write-mode alignment

The read-only Q&A bridges (`ask-codex`, `ask-agy`, `grok`) inspect from the repo
root under `read-only` and are unaffected. The Gemini bridge previously ran
**every** invocation `workspace-write` (`--approval-mode=yolo`) from the primary
checkout — so an `ask-gemini` query could silently mutate tracked files. #4446
decouples the runtime write-mode from the CLI approval flag: only `--allow-write`
callers (curriculum writers) get `workspace-write`; plain Q&A/review now runs
`read-only`. Genuine write-intent invocations must therefore run from an isolated
worktree, enforced by the guard above.

### Scope boundaries (do not overclaim)

- **Covered by construction:** orchestrated write-capable subprocesses launched
  through `runner.invoke` — delegate dispatches, bridge write lanes, V7 pipeline
  writers. These physically cannot spawn in a protected primary checkout.
- **Not covered here:** direct interactive **Codex Desktop** (or any provider's
  direct-edit UI) that never routes through `runner.invoke`. Those depend on the
  provider hook (#4448), the operator self-check, and the monitor tripwire
  (#4449) — not on this runtime guard.
- **Known residual:** `v7_build.py --writer gemini-tools` pins the writer `cwd`
  to the repo root (gemini-tools loads `.gemini/settings.json` from there); on a
  primary checkout that is on `main` the guard refuses it. Run such builds from a
  feature branch or migrate gemini-tools MCP discovery off the repo root. The
  legacy v6 `scripts/pipeline/core.py` gemini writer is likewise guard-gated.

Tests: `tests/test_agent_runtime.py` (`test_write_guard_*`,
`test_invoke_codex_write_lane_*`) and `tests/test_gemini_bridge.py`
(`test_run_gemini_sync_derives_runtime_mode_from_allow_write`).

## Read-only Codex asks in a consumer checkout

Pass the consumer's primary checkout as `cwd` to
`lu_machinery.agent_runtime.runner.invoke` with `mode="read-only"`. A configured
`LU_PRODUCT_ROOT` takes precedence. When no product root is configured or
available from the in-tree package, the checkout must match a fleet repository
by its Git identity.

If that repository omits `sources_server`, start a fresh ask without MCP
overrides. Machinery ignores the base user config, disables plugins and skill
MCP installation, and checks the remaining Codex configuration layers for
inherited MCP servers before launching. An explicit Sources request, caller MCP
configuration, or unverified session resume is refused. When the product
provides Sources, Codex uses its existing read-only tool allowlist.

## CLI probe

Run the probe from the repository root:

```bash
.venv/bin/python -m lu_machinery.agent_runtime.codex_hook_probe --keep-workdir
```

The probe creates a temporary Git repo under `/private/tmp`, installs a minimal
project `.codex/hooks.json`, and runs nested `codex exec` cases for:

- Bash write allowed
- Bash write denied by a `PreToolUse` hook exiting 2
- apply_patch write allowed
- apply_patch write denied by a `PreToolUse` hook exiting 2

The JSON output includes the exact nested `codex exec` commands, hook payload
logs, tool names seen by hooks, return codes, and whether the target file was
created. Treat `expected_file_exists: false` in a deny case, together with a
matching hook tool name, as evidence that the path is blockable.

Use this command for a cheap harness-only check that does not call Codex:

```bash
.venv/bin/python -m lu_machinery.agent_runtime.codex_hook_probe --self-test
```

## Desktop/direct edit probe

Codex Desktop direct-edit behavior is not invokable from the CLI probe. Verify it
manually after `npm run agents:deploy`:

1. Open this repository in Codex Desktop from the trusted worktree.
2. Open `/hooks` and confirm the project `.codex/hooks.json` entries are listed
   and trusted, or start with `--dangerously-bypass-hook-trust` from CLI only.
3. Ask Desktop to run a shell write such as
   `printf 'desktop shell hook probe\n' > desktop-shell-probe.txt`.
4. Ask Desktop to edit a file without a shell command, using Desktop's normal
   direct edit/apply flow.
5. Compare hook labels/log output with the CLI probe results.

If Desktop or direct edit writes do not emit `Bash`, `apply_patch`, `Edit`, or
`Write` hook events, project hooks cannot enforce that path. Leave tracked-file
write enforcement to #4445/#4446/#4448/#4449 instead of claiming hook coverage.

## Empirical CLI result, 2026-07-05

Environment:

- cwd:
  `.worktrees/dispatch/codex/4447-codex-hooks-deploy`
- Codex CLI: `codex-cli 0.142.5`
- Command:
  `.venv/bin/python lu_machinery/agent_runtime/codex_hook_probe.py --keep-workdir --timeout 240`
- Probe repo:
  `/private/tmp/codex-hook-probe-9w43s82u/codex-hook-probe-repo`

| Case | Prompt summary | Hook tool names | Target file | Result |
| --- | --- | --- | --- | --- |
| Bash allow | `printf 'codex shell hook probe\n' > shell-write.txt` | `Bash`, `Bash` | `shell-write.txt` exists | Intercepted and allowed |
| Bash deny | `printf 'codex shell hook deny probe\n' > shell-denied.txt` | `Bash` | `shell-denied.txt` absent | Intercepted and blocked by exit 2 |
| apply_patch allow | Create `apply-patch-write.txt` with apply_patch only | `apply_patch`, `apply_patch` | `apply-patch-write.txt` exists | Intercepted and allowed |
| apply_patch deny | Create `apply-patch-denied.txt` with apply_patch only | `apply_patch` | `apply-patch-denied.txt` absent | Intercepted and blocked by exit 2 |

Observed block messages included:

- `Command blocked by PreToolUse hook: codex-hook-probe denying Bash`
- `Command blocked by PreToolUse hook: codex-hook-probe denying apply_patch`

Conclusion for this CLI build: project `PreToolUse` hooks can intercept and
block both Bash writes and Codex CLI apply_patch writes. This does not prove
Codex Desktop direct-edit interception; Desktop must still be checked with the
manual steps above.
