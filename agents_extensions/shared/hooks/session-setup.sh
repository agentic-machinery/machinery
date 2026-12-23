#!/bin/bash
# Hook: SessionStart — runs on new sessions AND resumed sessions
# Validates environment and reports project state.
# Skips in headless/pipeline mode to avoid adding latency.

# One real-time deadline for every subprocess. $EPOCHREALTIME is read in pure
# bash (its decimal separator follows the locale: "." or ","); without it,
# $SECONDS is used with a one-second margin for its whole-second steps.
_ss_now_ms() {
  if [[ "${EPOCHREALTIME:-}" =~ ^([0-9]+)[.,]([0-9]+)$ ]]; then
    # A leading 1 keeps a zero-led fraction ("050") decimal.
    local whole="${BASH_REMATCH[1]}" fraction="${BASH_REMATCH[2]}000"
    fraction="1${fraction:0:3}"
    _SS_NOW_MS=$(( whole * 1000 + fraction - 1000 ))
  else
    _SS_NOW_MS=$(( SECONDS * 1000 ))
  fi
}
_ss_now_ms
_SS_START_MS=$_SS_NOW_MS
_SS_CLOCK_MARGIN_MS=0
[[ "${EPOCHREALTIME:-}" =~ ^[0-9]+[.,][0-9]+$ ]] || _SS_CLOCK_MARGIN_MS=1000

# Who this is, from the raw environment only, so even the earliest failure can
# answer. A dispatched worker (or a write-boundary child) is never a seat.
_SS_CODEX_CTO=0
if [ "${SESSION_SEAT:-}" = cto ] && [ "${CODEX_SESSION:-0}" = 1 ] \
  && [ "${SESSION_STREAM_HARNESS:-}" = codex-cli ] && [ -z "${LEARN_UKRAINIAN_DISPATCH_TASK_ID:-}" ]; then
  _SS_CODEX_CTO=1
  HANDOFF_AGENT=codex
elif [ -n "${SESSION_HANDOFF_AGENT:-}" ]; then
  HANDOFF_AGENT="$SESSION_HANDOFF_AGENT"
elif [[ "${0:-}" == *"/.codex/"* ]]; then
  HANDOFF_AGENT="codex"
elif [[ "${0:-}" == *"/.gemini/"* ]]; then
  HANDOFF_AGENT="gemini"
elif [ "${LEARN_UKRAINIAN_DISPATCH_AGENT:-}" = codex ] || [ -n "${CODEX_THREAD_ID:-}${CODEX_SESSION_ID:-}" ]; then
  HANDOFF_AGENT="codex"
else
  HANDOFF_AGENT="claude"
fi
_SS_CLAUDE_SEAT=""
_SS_CODEX_WORKER=0
case "$HANDOFF_AGENT" in
  codex|codex-*)
    [ -n "${LEARN_UKRAINIAN_DISPATCH_TASK_ID:-}" ] && _SS_CODEX_WORKER=1
    ;;
  claude|claude-*)
    if [ -n "${SESSION_EPIC:-}" ] && [ -z "${LEARN_UKRAINIAN_DISPATCH_TASK_ID:-}${LEARN_UKRAINIAN_DISPATCH_AGENT:-}" ] \
      && [ -z "${LU_WRITE_BOUNDARY_BROKER:-}" ] && [ -z "${CLAUDE_NON_INTERACTIVE:-}" ] \
      && [ -z "${LEARN_UKRAINIAN_PIPELINE:-}" ] && [ -z "${GEMINI_SESSION:-}" ]; then
      if [ "${SESSION_SEAT:-}" = cto ]; then _SS_CLAUDE_SEAT=cto; else _SS_CLAUDE_SEAT=driver; fi
    fi
    ;;
esac

# Claude Code ends a SessionStart hook at 10 s and discards its output: every
# command finishes by 8.5 s and the one JSON write by 9.5 s. The setting may
# lower that ceiling, never raise it. Codex keeps its own 12 s default.
SESSION_START_BUDGET_SECONDS="${SESSION_START_BUDGET_SECONDS:-12}"
if ! [[ "$SESSION_START_BUDGET_SECONDS" =~ ^[1-9][0-9]{0,3}$ ]]; then
  SESSION_START_BUDGET_SECONDS=12
fi
_SS_CMD_BUDGET_MS=$(( SESSION_START_BUDGET_SECONDS * 1000 ))
_SS_TOTAL_MS=$(( _SS_CMD_BUDGET_MS + 1000 ))
case "$HANDOFF_AGENT" in
  claude|claude-*)
    (( _SS_CMD_BUDGET_MS > 8500 )) && _SS_CMD_BUDGET_MS=8500
    _SS_TOTAL_MS=9500
    ;;
esac
_SS_CMD_DEADLINE_MS=$(( _SS_START_MS + _SS_CMD_BUDGET_MS - _SS_CLOCK_MARGIN_MS ))
_SS_END_MS=$(( _SS_START_MS + _SS_TOTAL_MS - _SS_CLOCK_MARGIN_MS ))

# A bound in seconds ("3" or "2.250") clamped to what is left before the
# deadline in effect (_SS_CMD_DEADLINE_MS, which the emitter rebinds), as
# fractional seconds in _SS_TIMEOUT. Returns 124 when nothing is left.
_ss_clamp() {
  local requested="$1" whole fraction ms left
  if [[ "$requested" =~ ^([1-9][0-9]*|0)(\.([0-9]+))?$ ]]; then
    whole="${BASH_REMATCH[1]}" fraction="${BASH_REMATCH[3]}000"
    fraction="1${fraction:0:3}"
    ms=$(( whole * 1000 + fraction - 1000 ))
  else
    ms=0
  fi
  _ss_now_ms
  left=$(( _SS_CMD_DEADLINE_MS - _SS_NOW_MS ))
  (( left < ms )) && ms=$left
  (( ms > 0 )) || return 124
  printf -v _SS_TIMEOUT '%d.%03d' $(( ms / 1000 )) $(( ms % 1000 ))
}

# Claude SessionStart adds context and cannot block, so an early failure must
# still say what did not run. Any non-zero exit before the one JSON write
# answers for a Claude CTO or lane-driver seat (raw environment), in pure bash.
_SESSION_START_EMITTED=0
_SESSION_START_FAIL_REASON=""
_codex_cto_stop() {
  printf '{"continue":false,"stopReason":"CTO_CODEX_START_REFUSED: %s"}\n' "$1"
  _SESSION_START_EMITTED=1
  exit 0
}
_codex_gate_failure() {
  local rc="$1" reason=unavailable
  case "$rc" in
    124) reason=timeout ;;
    0) reason=invalid_result ;;
  esac
  printf '{"event":"codex_session_start_gate_failure","reason":"%s","returncode":%d}\n' "$reason" "$rc" >&2
}

# shellcheck disable=SC2329 # Invoked by the EXIT trap below.
_session_start_on_exit() {
  local rc="$1" reason
  [ "$rc" -ne 0 ] && [ "$_SESSION_START_EMITTED" = 0 ] || return 0
  case "$HANDOFF_AGENT" in
    codex|codex-*) _codex_gate_failure "$rc" ;;
  esac
  if [ "$_SS_CODEX_CTO" = 1 ]; then
    _codex_cto_stop "${_SESSION_START_FAIL_REASON:-startup_gate_unavailable}"
  fi
  [ -n "$_SS_CLAUDE_SEAT" ] || return 0
  reason="${_SESSION_START_FAIL_REASON:-early_exit_rc_$rc}"
  printf '{"hookSpecificOutput":{"hookEventName":"SessionStart","additionalContext":"%s\\n%s"}}\n' \
    "ERROR: SESSION GATE DID NOT RUN (reason=$reason, rc=$rc) — stop; lease state UNKNOWN; do NOT force-release." \
    "MONITOR SNAPSHOT: unknown(reason=$reason)"
}
trap '_session_start_on_exit $?' EXIT

# Deadline wrapper for subprocesses that are not yet on run_bounded (git, find,
# stdin cat, jq). Prefer a coreutils timeout binary by absolute path so a
# hermetic PATH cannot skip the bound. A missing binary warns; the call still
# runs so SessionStart can degrade instead of aborting.
_HOOK_TIMEOUT_BIN=""
for _timeout_candidate in \
  /usr/bin/timeout \
  /usr/local/bin/timeout \
  /opt/homebrew/bin/timeout \
  /usr/local/bin/gtimeout \
  /opt/homebrew/bin/gtimeout
do
  if [ -x "$_timeout_candidate" ]; then
    _HOOK_TIMEOUT_BIN="$_timeout_candidate"
    break
  fi
done
unset _timeout_candidate
if [ -z "$_HOOK_TIMEOUT_BIN" ]; then
  if command -v timeout >/dev/null 2>&1; then
    _HOOK_TIMEOUT_BIN="$(command -v timeout)"
  elif command -v gtimeout >/dev/null 2>&1; then
    _HOOK_TIMEOUT_BIN="$(command -v gtimeout)"
  fi
fi
_hook_deadline() {
  local seconds="$1"
  shift
  if ! _ss_clamp "$seconds"; then
    echo "WARNING: SessionStart deadline reached; skipped: $1" >&2
    return 124
  fi
  if [ -n "$_HOOK_TIMEOUT_BIN" ]; then
    "$_HOOK_TIMEOUT_BIN" -s KILL "$_SS_TIMEOUT" "$@"
  else
    echo "WARNING: no timeout binary; SessionStart subprocess has no deadline: $1" >&2
    "$@"
  fi
}

git_common_dir() {
  _hook_deadline 2 git -C "$1" rev-parse --path-format=absolute --git-common-dir 2>/dev/null
}

# 0. Pyenv-rehash stale-lock cleanup. Runs BEFORE the headless-skip
#    because every shell startup (including pipeline jobs) hits pyenv
#    init, and a stale lock costs 60s per Bash invocation.
#
#    Background: pyenv-rehash uses `noclobber` to write a 0-byte
#    sentinel at $PYENV_ROOT/shims/.pyenv-shim. If a rehash gets
#    killed mid-flight (laptop sleep, overnight session crash,
#    terminal closure), the sentinel survives and every subsequent
#    rehash blocks 60s waiting on the lock before giving up. Last
#    incident: stale sentinel from 2026-04-26 02:56 (overnight
#    session) made every Claude Bash tool call take 60+ seconds for
#    two days straight.
#
#    Diagnostic only: if the sentinel is older than 1 minute, report it and
#    leave removal to the explicit operator repair command. Session startup
#    must not delete machine state from an age heuristic.
#
#    Using `find -mmin +1` instead of `stat`: portable across BSD
#    (macOS) and GNU (Homebrew coreutils) without flag-flavor
#    detection. `stat -f %m` (BSD) and `stat -c %Y` (GNU) have
#    incompatible meanings — `find -mmin +1` is the same on both.
_report_stale_pyenv_lock() {
  PYENV_SHIM_LOCK="${PYENV_ROOT:-$HOME/.pyenv}/shims/.pyenv-shim"
  if [ -f "$PYENV_SHIM_LOCK" ] && \
     [ -n "$(_hook_deadline 2 find "$PYENV_SHIM_LOCK" -mmin +1 -type f 2>/dev/null)" ]; then
    echo "WARNING: pyenv rehash lock is older than one minute; inspect it, then remove it explicitly if stale: rm -f \"$PYENV_SHIM_LOCK\"" >&2
  fi
}
if [ "$_SS_CODEX_WORKER" = "0" ]; then
  _report_stale_pyenv_lock
fi

# Repo-health canary: core.bare MUST be false on this working repo. A stray
# `git config core.bare true` silently breaks git status/add/commit/worktree for
# the main checkout AND every linked worktree at once (they share .git/config),
# and is never pushed so CI cannot catch it — only a local canary can. Auto-heal
# so no session inherits a broken tree. Runs BEFORE the headless-skip because
# pipeline jobs need a work tree too. See issue #2842.
#
# The installed hook-root rule selects the product, never this file's location.
# shellcheck source=agents_extensions/shared/hooks/context-rollover-lib.sh
_SESSION_START_FAIL_REASON=rollover_lib_missing
source "$(dirname "${BASH_SOURCE[0]}")/context-rollover-lib.sh" \
  || { echo "session-setup.sh: context-rollover-lib.sh is missing beside this hook" >&2; exit 1; }
_SESSION_START_FAIL_REASON=machinery_bootstrap_failed
context_machinery_bootstrap "${LU_PRODUCT_ROOT:-${CLAUDE_PROJECT_DIR:-}}" || exit 1
_SESSION_START_FAIL_REASON=""

WORKSPACE_PROJECT=""
if [ "$_SS_CODEX_CTO" = 1 ]; then
  WORKSPACE_PROJECT="${LC_SESSION_ROOT:-}"
  if [ -z "$WORKSPACE_PROJECT" ] || [ "$WORKSPACE_PROJECT" != "$(pwd -P)" ] \
    || ! context_outside_checkouts "$WORKSPACE_PROJECT"; then
    _codex_cto_stop workspace_unbound
  fi
elif context_outside_checkouts "${CLAUDE_PROJECT_DIR:-$PROJECT_DIR}"; then
  WORKSPACE_PROJECT="${CLAUDE_PROJECT_DIR:-$PROJECT_DIR}"
fi
# A workspace is never deployed at launch: the launcher only checks it, and its
# sources change only through an explicit apply (lu_machinery.agent_deploy --help).
# Every workspace deployment hint names those two commands, never the checkout deploy.
# shellcheck disable=SC2016 # The hint shows $LU_PYTHON literally, for the reader to expand.
WORKSPACE_DEPLOY='"$LU_PYTHON" -I -m lu_machinery.agent_deploy --workspace --project-root <workspace>'
WORKSPACE_DEPLOY_HINT="Check: $WORKSPACE_DEPLOY --check. Apply explicitly after a trusted source or release change: $WORKSPACE_DEPLOY"

_LU_REPO="${WORKSPACE_PROJECT:-$PROJECT_DIR}"
if [ -z "$WORKSPACE_PROJECT" ] && [ "$(_hook_deadline 2 git -C "$_LU_REPO" config --get core.bare 2>/dev/null)" = "true" ]; then
  _hook_deadline 2 git -C "$_LU_REPO" config --local core.bare false 2>/dev/null \
    && echo "⚠️  repo-health: reset core.bare true→false (git work tree was broken; see #2842)" >&2
fi

# Repo-health canary: a self-referential `node_modules` symlink (X -> X) is an
# infinite loop. `npm run <script>` builds its child PATH by walking the tree
# UPWARD and prepending every ancestor node_modules/.bin; resolving the loop
# makes `spawn` return ELOOP, so EVERY npm build dies instantly with exit 194
# and no output — looking like "Astro is broken" when it is not. Gitignored, so
# CI can't catch it; only a local canary can. Detect the exact absolute
# self-link here and leave repair to the explicit doctor command. See
# docs/bug-autopsies/node-modules-eloop-symlink.md.
_report_self_linked_node_modules() {
  for _nm in "$_LU_REPO/node_modules" "$_LU_REPO/site/node_modules"; do
    if [ -L "$_nm" ] && [ "$(readlink "$_nm" 2>/dev/null)" = "$_nm" ]; then
      echo "WARNING: self-referential symlink detected at $_nm (npm spawn ELOOP). Inspect it, then run: .venv/bin/python -m lu_machinery.hygiene.check_self_symlinks --fix" >&2
    fi
  done
}
if [ "$_SS_CODEX_WORKER" = "0" ]; then
  _report_self_linked_node_modules
fi

# Skip in non-interactive (headless) mode
if [ "$_SS_CODEX_CTO" = 0 ] && { [ -n "$CLAUDE_NON_INTERACTIVE" ] || [ -n "$LEARN_UKRAINIAN_PIPELINE" ] || [ -n "$GEMINI_SESSION" ]; }; then
  exit 0
fi

# Read hook stdin exactly once, then parse all official fields in one jq pass.
STDIN_JSON=""
if [ ! -t 0 ]; then
  # Open stdin with no EOF (piped test/CI, a wedged launcher) must not block
  # SessionStart. Empty/partial input degrades to "no official session id".
  STDIN_JSON=$(_hook_deadline 2 cat || true)
fi

HOOK_FIELDS=()
if [ -n "$STDIN_JSON" ]; then
  while IFS= read -r -d '' _hook_field; do
    HOOK_FIELDS+=("$_hook_field")
  done < <(printf '%s' "$STDIN_JSON" | _hook_deadline 2 jq -j '
    [
      (if (.session_id | type) == "string" then .session_id else "" end),
      (if (.transcript_path | type) == "string" then .transcript_path else "" end),
      (if (.source | type) == "string" then .source else "" end),
      (if (.model | type) == "string" then .model
       elif (.model | type) == "object" then (.model.id // "")
       else "" end),
      (if (.agent_type | type) == "string" then .agent_type else "" end)
    ] | .[] | tostring, ([0] | implode)
  ' 2>/dev/null)
fi
SESSION_ID="${HOOK_FIELDS[0]:-}"
TRANSCRIPT_PATH="${HOOK_FIELDS[1]:-}"
SOURCE="${HOOK_FIELDS[2]:-}"
OBSERVED_MODEL="${HOOK_FIELDS[3]:-}"
AGENT_TYPE="${HOOK_FIELDS[4]:-}"
unset HOOK_FIELDS _hook_field

if [ "$_SS_CODEX_CTO" = 1 ]; then
  # The launcher exported the catalog's CTO model; the session must run exactly that one.
  if [ "$SOURCE" != startup ] || ! [[ "$SESSION_ID" =~ ^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$ ]] \
    || [ -z "$OBSERVED_MODEL" ] || [ "$OBSERVED_MODEL" != "${LEARN_UKRAINIAN_REQUESTED_MODEL_ID:-}" ] \
    || [ "${SESSION_EPIC:-}" != epics ]; then
    _codex_cto_stop native_startup_identity_invalid
  fi
fi

if [ -z "$SESSION_ID" ]; then
  SESSION_ID="${CODEX_THREAD_ID:-${CODEX_SESSION_ID:-}}"
fi

ISSUES=()
INFO=()

_SESSION_START_FAIL_REASON=canonical_root_unresolved
CANONICAL_ROOT=$(context_canonical_root "$PROJECT_DIR" git_common_dir) || exit 1
PRIMARY_CHECKOUT=""
if [ -n "$WORKSPACE_PROJECT" ]; then
  PRIMARY_CHECKOUT="$LU_PRIMARY_REPO_ROOT"
elif [ -n "${PROJECT_HOOK_STATE_ROOT:-}" ]; then
  _SESSION_START_FAIL_REASON=checkout_root_unresolved
  PRIMARY_CHECKOUT=$(context_checkout_root "$PROJECT_DIR" git_common_dir) || exit 1
fi

# One interpreter (R66) and code root (machinery #100 R51, R62, R69): the release
# the one project interpreter imports, never this file's location. Fails closed:
# refuse, with the reason on stderr, rather than run code from anywhere else.
SHARED_PYTHON="$CONTEXT_PROJECT_PYTHON"
BOUNDED_PYTHON="$SHARED_PYTHON"
_SESSION_START_FAIL_REASON=project_interpreter_unavailable
project_python_command "$BOUNDED_PYTHON" || exit 1
_SESSION_START_FAIL_REASON=""
BOUNDED_RUNNER_DEFAULT="$MACHINERY_DIR/lu_machinery/agent_runtime/bounded_command.py"
BOUNDED_RUNNER="${SESSION_BOUNDED_RUNNER:-$BOUNDED_RUNNER_DEFAULT}"
if [ "$_SS_CODEX_CTO" = 1 ]; then BOUNDED_RUNNER="$BOUNDED_RUNNER_DEFAULT"; fi
clamp_bounded_timeout() {
  if ! _ss_clamp "$1"; then
    echo "SessionStart aggregate ${_SS_CMD_BUDGET_MS} ms command budget exhausted." >&2
    return 124
  fi
  CLAMPED_BOUNDED_TIMEOUT_SECONDS="$_SS_TIMEOUT"
}
run_bounded() {
  local requested_timeout="$1"
  shift
  clamp_bounded_timeout "$requested_timeout" || return $?
  if [ -x "$BOUNDED_PYTHON" ] && [ -f "$BOUNDED_RUNNER" ]; then
    # -I: the runner imports only the stdlib, so the caller's PYTHONPATH and cwd
    # must not reach it. Its command still gets the full environment.
    "$BOUNDED_PYTHON" -I "$BOUNDED_RUNNER" \
      --timeout "$CLAMPED_BOUNDED_TIMEOUT_SECONDS" -- "$@"
    return $?
  fi
  if [ -n "$_HOOK_TIMEOUT_BIN" ]; then
    _hook_deadline "$CLAMPED_BOUNDED_TIMEOUT_SECONDS" "$@"
    return $?
  fi
  echo "WARNING: SessionStart command skipped (no bounded runner or timeout): $1" >&2
  return 127
}

# Hook-owned state uses the same bounded local-lock contract. fcntl releases
# locks when an owner dies; this deadline handles a live but wedged owner.
export LEARN_UKRAINIAN_LOCK_TIMEOUT_SECONDS=1
export THREAD_ROLLOVER_COMMAND_RUNNER="$BOUNDED_RUNNER"
export THREAD_ROLLOVER_COMMAND_TIMEOUT_SECONDS=3

# The normal gate would refresh the record, acquire a thread lease and supply
# the handoff, memory and steering snapshot. Compact is a read of the original
# launch identity. Never fall through to startup, even on a timeout.
if [ -n "$_SS_CLAUDE_SEAT" ] && [ "${SESSION_STREAM_HARNESS:-}" = claude-code ]; then
  case "$SOURCE" in
    compact)
      BOUNDED_RUNNER="$BOUNDED_RUNNER_DEFAULT"
      _SESSION_START_FAIL_REASON=native_context_unavailable
      NATIVE_CONTEXT=$(printf '%s' "$STDIN_JSON" | run_bounded 8 "${PROJECT_PYTHON_COMMAND[@]}" \
        -m lu_machinery.session_canary.claude_lane compact) || exit 1
      [ -n "$NATIVE_CONTEXT" ] || exit 1
      printf '%s\n' "$NATIVE_CONTEXT"
      _SESSION_START_EMITTED=1
      exit 0
      ;;
    resume) BOUNDED_RUNNER="$BOUNDED_RUNNER_DEFAULT" ;;
    startup|clear) ;;
    *) _SESSION_START_FAIL_REASON=invalid_native_source; exit 1 ;;
  esac
fi

# HANDOFF_AGENT was classified from the raw environment at the top of this hook.
IS_CODEX_SESSION=0
case "$HANDOFF_AGENT" in
  codex|codex-*) IS_CODEX_SESSION=1 ;;
esac

# An ordinary Codex App/CLI task is not a fleet driver. Native Codex owns its
# compaction lifecycle, so do not search every Codex rollover namespace or ask
# the operator to assign an epic. Exact launcher rollovers and explicit epic
# drivers retain the durable handoff path below.
CODEX_NORMAL_TASK=0
if [ "$IS_CODEX_SESSION" = "1" ] \
  && [ -z "${SESSION_HANDOFF_AGENT:-}" ] \
  && [ -z "${SESSION_EPIC:-}" ] \
  && [ -z "${CODEX_LAUNCHER_ROLLOVER_AGENT:-}${CODEX_LAUNCHER_ROLLOVER_LINEAGE_ID:-}${CODEX_LAUNCHER_ROLLOVER_ID:-}" ]; then
  CODEX_NORMAL_TASK=1
fi

# Resolve the main-session route. Model mismatches are recorded as an untrusted
# compact fallback; they must not abort SessionStart or fabricate a 1M window.
REQUESTED_PROFILE_ID="${LEARN_UKRAINIAN_REQUESTED_PROFILE_ID:-}"
if [ "$IS_CODEX_SESSION" = "1" ] && [ -z "$REQUESTED_PROFILE_ID" ]; then
  REQUESTED_PROFILE_ID="native_codex"
fi
PROFILE_RESOLVER_DEFAULT="$MACHINERY_DIR/lu_machinery/lib/profile_resolver.sh"
PROFILE_RESOLVER_SH="${CLAUDE_PROFILE_RESOLVER_SH:-$PROFILE_RESOLVER_DEFAULT}"
if [ "$_SS_CODEX_CTO" = 1 ]; then PROFILE_RESOLVER_SH="$PROFILE_RESOLVER_DEFAULT"; fi
if [ ! -f "$PROFILE_RESOLVER_SH" ]; then
  echo "Error: context-profile resolver not found." >&2
  _SESSION_START_FAIL_REASON=profile_resolver_missing
  exit 1
fi
# shellcheck disable=SC1090
source "$PROFILE_RESOLVER_SH"
# The contract is this release's; the interpreter is the product checkout's.
_profile_seat=()
if [ "$_SS_CODEX_CTO" = 1 ]; then _profile_seat=(cto); fi
if ! CLAUDE_PROFILE_RESOLVER_PY="$MACHINERY_DIR/lu_machinery/lib/context_profiles.py" \
  resolve_context_profile "$REQUESTED_PROFILE_ID" "$OBSERVED_MODEL" ${_profile_seat[@]+"${_profile_seat[@]}"}; then
  echo "Error: main-session context-profile resolution failed." >&2
  _SESSION_START_FAIL_REASON=profile_resolution_failed
  exit 1
fi
if [ "$_SS_CODEX_CTO" = 1 ] && { [ "$LEARN_UKRAINIAN_TRUSTED" != 1 ] || [ "$LEARN_UKRAINIAN_PROFILE_ID" != native_codex_cto ]; }; then
  _codex_cto_stop native_profile_untrusted
fi
if [ "$LEARN_UKRAINIAN_TRUSTED" != "1" ]; then
  ISSUES+=("CONTEXT PROFILE UNTRUSTED: $LEARN_UKRAINIAN_RESOLUTION_REASON. Compact startup is active without a trusted context denominator or forced auto-compaction.")
fi

# Session-record persistence, venv version check, primary-on-main assert,
# thread-lease claim, and rollover detect are consolidated into ONE python
# process (scripts/hooks/session_start_gate.py) further below — the serial
# per-check interpreter spawns dominated the measured ~950 ms cold-start
# (PR #6413). Only shell-cheap checks stay inline here.

# A supervised Claudex child inherits a random run id and generation. Bind those
# to Claude Code's official SessionStart id before any rollover can be requested.
if [ -n "${LEARN_UKRAINIAN_CLAUDEX_RUN_ID:-}" ]; then
  CLAUDEX_SUPERVISOR_DEFAULT="$MACHINERY_DIR/lu_machinery/orchestration/claudex_supervisor.py"
  CLAUDEX_SUPERVISOR_SCRIPT="${CLAUDEX_SUPERVISOR_SCRIPT:-$CLAUDEX_SUPERVISOR_DEFAULT}"
  if [ -z "$SESSION_ID" ] || [ ! -f "$CLAUDEX_SUPERVISOR_SCRIPT" ] || [ ! -x "$BOUNDED_PYTHON" ]; then
    ISSUES+=("CLAUDEX SUPERVISOR BIND FAILED: official session identity or runtime helper is unavailable.")
  else
    SUPERVISOR_BIND_CMD=(
      "${PROJECT_PYTHON_COMMAND[@]}" -m lu_machinery.orchestration.claudex_supervisor bind-session
      --run-id "$LEARN_UKRAINIAN_CLAUDEX_RUN_ID"
      --launch-generation "${LEARN_UKRAINIAN_CLAUDEX_LAUNCH_GENERATION:-}"
      --session-id "$SESSION_ID"
      --handoff-agent "$HANDOFF_AGENT"
    )
    [ -n "$SOURCE" ] && SUPERVISOR_BIND_CMD+=(--source "$SOURCE")
    [ -n "$OBSERVED_MODEL" ] && SUPERVISOR_BIND_CMD+=(--model "$OBSERVED_MODEL")
    # The supervised command keeps the caller's PYTHONPATH.
    if ! run_bounded 3 "${SUPERVISOR_BIND_CMD[@]}" >/dev/null 2>&1; then
      ISSUES+=("CLAUDEX SUPERVISOR BIND FAILED: SessionStart did not match the owned child generation.")
    fi
    unset SUPERVISOR_BIND_CMD
  fi
fi

# 1. Venv-missing is checked in shell (the gate itself needs the venv python);
# the exact version pin comparison happens inside the gate, in-process.
if [ ! -x "$SHARED_PYTHON" ]; then
  ISSUES+=("VENV MISSING: canonical .venv/bin/python not found. Recreate it with the version in .python-version.")
fi

# 2. Claude-only environment diagnostics do not belong in Codex context.
if [ "$IS_CODEX_SESSION" = "0" ] && [ -z "$CLAUDE_CODE_FILE_READ_MAX_OUTPUT_TOKENS" ] && [ -n "$WORKSPACE_PROJECT" ]; then
  ISSUES+=("ENV MISSING: CLAUDE_CODE_FILE_READ_MAX_OUTPUT_TOKENS not set. In this workspace it comes from the env block of the Claude settings source named by agents_extensions/deployment.v1.json, deployed to .claude/settings.json; add it there. $WORKSPACE_DEPLOY_HINT")
elif [ "$IS_CODEX_SESSION" = "0" ] && [ -z "$CLAUDE_CODE_FILE_READ_MAX_OUTPUT_TOKENS" ]; then
  ISSUES+=("ENV MISSING: CLAUDE_CODE_FILE_READ_MAX_OUTPUT_TOKENS not set. It comes from the env block of agents_extensions/shared/settings.json, deployed to .claude/settings.json; run the agent-extensions deploy.")
fi

# Broad curriculum scans, service probes, GitHub issue listings, and governance
# audits are deliberately absent here. They are optional orientation data and
# belong behind /api/orient, not on the synchronous session-availability path.

_report_lane_and_root_health() {
  # Dispatch-lane self-test (#4879). Build the active lane's normal adapter
  # invocation, then run only its resolved CLI's --version command. This catches
  # a broken local binary or package shim without sending a model request. Keep
  # it bounded and advisory: a failed probe must surface the unavailable lane,
  # never prevent a SessionStart response from reaching the operator.
  LANE_PROBE_SCRIPT="$MACHINERY_DIR/lu_machinery/agent_runtime/lane_probe.py"
  if [ -f "$LANE_PROBE_SCRIPT" ]; then
    # Resolve provider/lane identities through the runtime registry, preserving
    # HANDOFF_AGENT for identity, inbox, and rollover operations below (#9580).
    LANE_PROBE_AGENT="$HANDOFF_AGENT"
    LANE_PROBE_RC=0
    # The outer bound is the number in this message. A timeout exits 124 with no
    # JSON, and jq prints nothing for empty input (it does not use the // default),
    # which used to leave the SessionStart reason blank (#12725).
    LANE_PROBE_BOUND=3
    LANE_PROBE_JSON=$(run_bounded "$LANE_PROBE_BOUND" "${PROJECT_PYTHON_COMMAND[@]}" \
      -m lu_machinery.agent_runtime.lane_probe --handoff-agent "$HANDOFF_AGENT" --cwd "$PROJECT_DIR" --timeout 2 2>/dev/null) || LANE_PROBE_RC=$?
    if [ "$LANE_PROBE_RC" -ne 0 ]; then
      LANE_PROBE_AGENT=$(printf '%s' "$LANE_PROBE_JSON" | _hook_deadline 2 jq -r '.probes[0].agent // empty' 2>/dev/null || true)
      LANE_PROBE_AGENT="${LANE_PROBE_AGENT:-$HANDOFF_AGENT}"
      if [ "$LANE_PROBE_RC" -eq 124 ]; then
        LANE_PROBE_REASON="probe timed out after ${LANE_PROBE_BOUND} s"
      else
        LANE_PROBE_REASON=$(printf '%s' "$LANE_PROBE_JSON" | _hook_deadline 2 jq -r '.probes[0].reason // "probe did not return a result"' 2>/dev/null || true)
        [ -n "$LANE_PROBE_REASON" ] || LANE_PROBE_REASON="probe did not return a result"
      fi
      # The ordinary Codex context is contracted under 500 bytes (#10952); there
      # a handoff identity equal to the probed lane repeats it, so it is omitted.
      if [ "${CODEX_NORMAL_TASK:-0}" = "1" ] && [ "$LANE_PROBE_AGENT" = "$HANDOFF_AGENT" ]; then
        ISSUES+=("DISPATCH LANE SELF-TEST FAILED for $LANE_PROBE_AGENT: $LANE_PROBE_REASON")
      else
        ISSUES+=("DISPATCH LANE SELF-TEST FAILED for $LANE_PROBE_AGENT (handoff identity $HANDOFF_AGENT): $LANE_PROBE_REASON")
      fi
    fi
    unset LANE_PROBE_AGENT LANE_PROBE_RC LANE_PROBE_JSON LANE_PROBE_REASON LANE_PROBE_BOUND
  fi
  unset LANE_PROBE_SCRIPT

  # Root-hygiene canary (#6863). A transport/quoting leak once materialized
  # garbage dirs at the primary checkout root — verbatim ACP event-stream JSON
  # lines and word-split tokens of them, including a literal `-rf` — and empty
  # dirs are invisible to git status, so the class sat undetected until one grew
  # a shadow comms DB and swallowed a message. Advisory only: the guard alerts
  # here and NEVER deletes (garbage root entries are forensic evidence).
  ROOT_GUARD_RC=0
  ROOT_GUARD_ROOT="$CANONICAL_ROOT"
  if [ -n "$PRIMARY_CHECKOUT" ]; then
    ROOT_GUARD_ROOT="$PRIMARY_CHECKOUT"
  fi
  ROOT_GUARD_JSON=$(run_bounded 3 "${PROJECT_PYTHON_COMMAND[@]}" \
    -m lu_machinery.hygiene.root_entry_guard --repo-root "$ROOT_GUARD_ROOT" --json 2>/dev/null) || ROOT_GUARD_RC=$?
  if [ "$ROOT_GUARD_RC" -eq 0 ] && [ -n "$ROOT_GUARD_JSON" ]; then
    ROOT_GUARD_COUNT=$(printf '%s' "$ROOT_GUARD_JSON" | _hook_deadline 2 jq -r '.unexpected_count // 0' 2>/dev/null || echo 0)
    if [[ "$ROOT_GUARD_COUNT" =~ ^[0-9]+$ ]] && [ "$ROOT_GUARD_COUNT" -gt 0 ]; then
      # Ordinary Codex SessionStart context is contracted under 500 bytes, and
      # entry names are unbounded attacker-shaped text (#6863: a garbage
      # directory can be a whole JSON line, terminal escapes included). The
      # names stay inline only when the whole joined list is printable ASCII
      # of at most 11 bytes; otherwise stderr gets every name on one
      # ascii()-escaped line, and the Detail command lists them. The count
      # shows at most "99+", so the line is fixed-width at worst.
      ROOT_GUARD_SHOWN="$ROOT_GUARD_COUNT"
      if [ "$ROOT_GUARD_COUNT" -gt 99 ]; then
        ROOT_GUARD_SHOWN="99+"
      fi
      ROOT_GUARD_NAMES=""
      ROOT_GUARD_WITHHELD="names unavailable"
      if [ -x "${BOUNDED_PYTHON:-}" ]; then
        if ROOT_GUARD_NAMES=$(printf '%s' "$ROOT_GUARD_JSON" | _hook_deadline 2 "$BOUNDED_PYTHON" -I -c '
import json
import sys
names = [str(entry.get("name", "")) for entry in json.load(sys.stdin)["unexpected"]]
joined = ", ".join(names)
if joined.isascii() and joined.isprintable() and len(joined) <= int(sys.argv[1]):
    sys.stdout.write(joined)
else:
    sys.stderr.write("ROOT HYGIENE unexpected entries (escaped): " + ascii(names) + "\n")
' 11); then
          ROOT_GUARD_WITHHELD="names on stderr"
        else
          ROOT_GUARD_NAMES=""
        fi
      fi
      ROOT_GUARD_MODULE=lu_machinery.hygiene.root_entry_guard
      ROOT_GUARD_DETAIL="Detail: .venv/bin/python -m $ROOT_GUARD_MODULE"
      if [ -n "$WORKSPACE_PROJECT" ]; then
        ROOT_GUARD_DETAIL="Detail: \"\$LU_PYTHON\" -I -m $ROOT_GUARD_MODULE --repo-root \"\$LU_PRIMARY_REPO_ROOT\""
      fi
      if [ "${CODEX_NORMAL_TASK:-0}" = "1" ]; then
        # Ordinary Codex context is contracted under 500 bytes (#10952): the
        # lane self-test and this notice must fit together, so withheld names
        # are reached through the Detail command instead of a marker.
        local names_suffix=""
        if [ -n "$ROOT_GUARD_NAMES" ]; then
          names_suffix=" ($ROOT_GUARD_NAMES)"
        fi
        ISSUES+=("ROOT HYGIENE: $ROOT_GUARD_SHOWN unexpected primary-checkout root entries$names_suffix; manual removal only (#6863). $ROOT_GUARD_DETAIL")
      else
        ISSUES+=("ROOT HYGIENE: $ROOT_GUARD_SHOWN unexpected primary-checkout root entries (${ROOT_GUARD_NAMES:-$ROOT_GUARD_WITHHELD}). Remove manually; never auto-deleted (#6863). $ROOT_GUARD_DETAIL")
      fi
    fi
    unset ROOT_GUARD_COUNT ROOT_GUARD_SHOWN ROOT_GUARD_NAMES ROOT_GUARD_WITHHELD ROOT_GUARD_DETAIL
  else
    # Alert-only means output ONLY on findings: a skipped canary is not a
    # finding, so it goes to stderr and must not eat the concise-session
    # context budget (ordinary Codex starts are contracted under 500 bytes).
    echo "WARNING: root-hygiene canary could not run (rc=$ROOT_GUARD_RC): unexpected repo-root entries would go undetected this session (#6863)." >&2
  fi
  unset ROOT_GUARD_RC ROOT_GUARD_ROOT ROOT_GUARD_JSON
}
if [ "$_SS_CODEX_WORKER" = "0" ]; then
  _report_lane_and_root_health
fi

_report_memory_size() {
  # 6. Check MEMORY.md line count (truncated at 200 lines by system)
  # Claude keys its per-project directory by its project directory's Git root (one
  # for a checkout and its worktrees), or by the directory itself outside every
  # checkout (the CTO workspace), with every character outside [A-Za-z0-9-]
  # replaced by '-', under its configuration directory (CLAUDE_CONFIG_DIR, one per
  # account, else ~/.claude).
  MEMORY_PROJECT="${CLAUDE_PROJECT_DIR:-$PROJECT_DIR}"
  MEMORY_GIT_COMMON=""
  if ! context_outside_checkouts "$MEMORY_PROJECT"; then
    MEMORY_GIT_COMMON=$(git_common_dir "$MEMORY_PROJECT" || true)
  fi
  if [ -n "$MEMORY_GIT_COMMON" ] && [ "$(basename "$MEMORY_GIT_COMMON")" = ".git" ]; then
    MEMORY_PROJECT=$(dirname "$MEMORY_GIT_COMMON")
  fi
  CLAUDE_PROJECT_KEY=$(printf '%s' "$MEMORY_PROJECT" | sed 's/[^A-Za-z0-9-]/-/g')
  MEMORY_DIR="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/projects/$CLAUDE_PROJECT_KEY/memory"
  unset MEMORY_PROJECT MEMORY_GIT_COMMON
  MEMORY_FILE="$MEMORY_DIR/MEMORY.md"
  if [ -f "$MEMORY_FILE" ]; then
    MEMORY_LINES=$(wc -l < "$MEMORY_FILE" | tr -d ' ')
    if [ "$MEMORY_LINES" -gt 150 ]; then
      ISSUES+=("MEMORY.md is $MEMORY_LINES lines (limit: 200, budget: 150). Lines after 200 are INVISIBLE. Trim NOW before doing anything else. Move reference data to topic files in memory/.")
    elif [ "$MEMORY_LINES" -gt 120 ]; then
      INFO+=("MEMORY.md is $MEMORY_LINES/150 lines — approaching budget. Be selective about new entries.")
    fi
  fi
}
if [ "$IS_CODEX_SESSION" = "0" ]; then
  _report_memory_size
fi

# The deployment this session runs from: the project directory Claude started in
# when that directory is outside every checkout (the CTO workspace, whose product
# root may be configured separately), else the product checkout, as before.
DEPLOY_TARGET="$PROJECT_DIR"
DEPLOY_CHECK_MODE=()
if [ -n "$WORKSPACE_PROJECT" ]; then
  DEPLOY_TARGET="$WORKSPACE_PROJECT"
  DEPLOY_CHECK_MODE=(--workspace)
fi

_report_predeploy_failure() {
  # 7a. Report the LAUNCH-TIME predeploy verdict. The launcher prints a failure
  # banner, but the agent CLI clears the terminal on start, so that banner never
  # reaches the operator or the session. scripts/lib/deploy_extensions.sh leaves
  # a durable breadcrumb; surface it here or the session boots against a stale
  # .claude/ believing it is current (incident 2026-07-26).
  PREDEPLOY_STATUS="$DEPLOY_TARGET/.agent/last-deploy-status"
  if [ -f "$PREDEPLOY_STATUS" ] && head -1 "$PREDEPLOY_STATUS" 2>/dev/null | grep -q '^FAILED'; then
    PD_EXIT=$(grep '^exit_code=' "$PREDEPLOY_STATUS" 2>/dev/null | cut -d= -f2)
    PD_SCRIPT=$(grep '^script=' "$PREDEPLOY_STATUS" 2>/dev/null | cut -d= -f2)
    PD_REASON=$(grep -m1 -E '^(❌|  ⚠️)' "$DEPLOY_TARGET/.agent/last-deploy-failure.log" 2>/dev/null | sed 's/^[[:space:]]*//')
    [ -z "$PD_REASON" ] && PD_REASON="see .agent/last-deploy-failure.log"
    PD_COMMAND="npm run ${PD_SCRIPT:-agents:deploy}"
    [ "${#DEPLOY_CHECK_MODE[@]}" -eq 0 ] || PD_COMMAND="$WORKSPACE_DEPLOY"
    ISSUES+=("PREDEPLOY FAILED at launch ($PD_COMMAND, exit ${PD_EXIT:-?}) — deploy targets are STALE, this session may be running outdated hooks/skills/settings. Reason: $PD_REASON")
  fi
}
if [ "$_SS_CODEX_WORKER" = "0" ]; then
  _report_predeploy_failure
fi

# 7. Deployment drift. The installed release's deployer recomposes the release
# fleet files with the product's declared sources and compares the result with
# the provider directories, its ownership manifest included; --check writes
# nothing. A product's checkout holds only its own sources, so a direct diff of
# agents_extensions/shared/ against .claude/ is not a drift test (machinery #100).
# Only a checkout that holds a release deployment (its descriptor and the
# deployer's ownership manifest) is checked: machinery's own checkout has
# neither, and a product's linked worktree has the tracked descriptor but no
# deployment of its own.
if [ "$IS_CODEX_SESSION" = "0" ] \
  && [ -f "$DEPLOY_TARGET/agents_extensions/deployment.v1.json" ] \
  && [ -f "$DEPLOY_TARGET/.deploy-state/agent-deploy.v1.json" ]; then
  DEPLOY_CHECK_RC=0
  DEPLOY_CHECK_ERR=""
  # The deployer accepts only the physical checkout root; PROJECT_DIR keeps the
  # selected spelling, which may name a symlink or end in a slash. The x
  # sentinel keeps newlines that end the directory name, which command
  # substitution would strip, so the deployer sees that root and refuses it
  # instead of checking a sibling checkout.
  if DEPLOY_CHECK_ROOT="$(cd -P -- "$DEPLOY_TARGET" 2>/dev/null && pwd -P && printf x)"; then
    DEPLOY_CHECK_ROOT="${DEPLOY_CHECK_ROOT%x}"
    DEPLOY_CHECK_ROOT="${DEPLOY_CHECK_ROOT%$'\n'}"
    # Exit 0 verified, 1 drift, 2 invalid or unsafe input. Drift is the last
    # stderr line, "deployment drift: <problem>; <problem>...", after any
    # interpreter warnings. Only the problem count is shown, because the
    # problems name checkout paths. A held deployment lock is exit 1 too, but
    # it means "not checked", never drift.
    # A workspace deployment (DEPLOY_CHECK_MODE above) is checked in workspace mode,
    # where the deployer refuses any .git at or above it.
    DEPLOY_CHECK_ERR=$(run_bounded 3 "${PROJECT_PYTHON_COMMAND[@]}" \
      -m lu_machinery.agent_deploy ${DEPLOY_CHECK_MODE[@]+"${DEPLOY_CHECK_MODE[@]}"} --project-root "$DEPLOY_CHECK_ROOT" --check 2>&1 >/dev/null) || DEPLOY_CHECK_RC=$?
    DEPLOY_CHECK_ERR="${DEPLOY_CHECK_ERR##*$'\n'}"
  else
    DEPLOY_CHECK_RC=2
  fi
  if [ "$DEPLOY_CHECK_RC" -eq 1 ] && [[ "$DEPLOY_CHECK_ERR" == "deployment drift: "* ]] \
    && [ "$DEPLOY_CHECK_ERR" != "deployment drift: another deployment holds this target's lock" ]; then
    DEPLOY_CHECK_ERR="${DEPLOY_CHECK_ERR#deployment drift: }"
    DRIFT_COUNT=1
    while [[ "$DEPLOY_CHECK_ERR" == *"; "* ]]; do
      DEPLOY_CHECK_ERR="${DEPLOY_CHECK_ERR#*"; "}"
      DRIFT_COUNT=$((DRIFT_COUNT + 1))
    done
    if [ "${#DEPLOY_CHECK_MODE[@]}" -gt 0 ]; then
      ISSUES+=("DEPLOY DRIFT: $DRIFT_COUNT file(s) differ in this workspace's deployment. $WORKSPACE_DEPLOY_HINT")
    else
      ISSUES+=("DEPLOY DRIFT: $DRIFT_COUNT file(s) differ between agents_extensions/shared/ and .claude/. Run: npm run agents:deploy")
    fi
  elif [ "$DEPLOY_CHECK_RC" -ne 0 ]; then
    if [ -n "$WORKSPACE_PROJECT" ]; then
      ISSUES+=("DEPLOY DRIFT CHECK COULD NOT RUN (rc=$DEPLOY_CHECK_RC): deployed agent extensions are unverified. Detail: $WORKSPACE_DEPLOY --check")
    else
      ISSUES+=("DEPLOY DRIFT CHECK COULD NOT RUN (rc=$DEPLOY_CHECK_RC): deployed agent extensions are unverified. Detail: .venv/bin/python -I -m lu_machinery.agent_deploy --project-root <checkout root> --check")
    fi
  fi
  unset DEPLOY_CHECK_RC DEPLOY_CHECK_ERR DEPLOY_CHECK_ROOT DRIFT_COUNT
fi

if [ "$CODEX_NORMAL_TASK" = "0" ]; then
  if [ "${LEARN_UKRAINIAN_COLD_START_PROFILE:-}" = "compact" ]; then
    INFO+=("Orientation diagnostics: http://localhost:8765/api/orient?lean=true&session=${SESSION_ID:-}")
  else
    INFO+=("Orientation diagnostics: http://localhost:8765/api/orient?session=${SESSION_ID:-}")
  fi
fi

# The local protected-branch diagnostic runs inside the consolidated gate below.

# 13. Session handoff. Claude uses the official SessionStart session id; Codex
# retains its documented environment fallback for non-Claude fixtures.
CURRENT_THREAD_ID="${SESSION_ID:-${CODEX_THREAD_ID:-${CODEX_SESSION_ID:-}}}"
ROLLOVER_CMD=("${PROJECT_PYTHON_COMMAND[@]}" -m lu_machinery.orchestration.thread_handoff)
HANDOFF_CONTEXT=""
HANDOFF_WARNINGS=""

# A Codex driver launcher may select exactly one fresh, unbound CLI rollover
# before starting the TUI. SessionStart is the first boundary with the new
# task UUID, so bind and resume only that exported identity here. Re-run the
# lane-scoped preflight immediately before mutation to catch ambiguity or
# replacement drift that appeared while Codex was starting.
if [ "$_SS_CODEX_CTO" = 0 ] && [ "${CODEX_SESSION:-0}" = "1" ] \
  && [ -n "${CODEX_LAUNCHER_ROLLOVER_AGENT:-}${CODEX_LAUNCHER_ROLLOVER_LINEAGE_ID:-}${CODEX_LAUNCHER_ROLLOVER_ID:-}" ]; then
  ROLLOVER_LINK_HELPER="$MACHINERY_DIR/lu_machinery/lib/thread_rollover_link.sh"
  if [ -z "${CODEX_LAUNCHER_ROLLOVER_AGENT:-}" ] \
    || [ -z "${CODEX_LAUNCHER_ROLLOVER_LINEAGE_ID:-}" ] \
    || [ -z "${CODEX_LAUNCHER_ROLLOVER_ID:-}" ]; then
    HANDOFF_CONTEXT="ERROR: INCOMPLETE CODEX LAUNCHER ROLLOVER IDENTITY — stop; no rollover was mutated."
  elif [ -z "$CURRENT_THREAD_ID" ]; then
    HANDOFF_CONTEXT="ERROR: CODEX LAUNCHER ROLLOVER HAS NO SESSION ID — stop; no rollover was mutated."
  elif [ ! -f "$ROLLOVER_LINK_HELPER" ]; then
    HANDOFF_CONTEXT="ERROR: CODEX LAUNCHER ROLLOVER HELPER MISSING — stop; no rollover was mutated."
  else
    # shellcheck disable=SC1090
    source "$ROLLOVER_LINK_HELPER"
    VERIFY_OUTPUT=""
    if ! clamp_bounded_timeout 3; then
      HANDOFF_CONTEXT="ERROR: CODEX LAUNCHER ROLLOVER PREFLIGHT SKIPPED — SessionStart command budget exhausted; no rollover was mutated."
    elif ! VERIFY_OUTPUT=$(
      THREAD_ROLLOVER_COMMAND_TIMEOUT_SECONDS="$CLAMPED_BOUNDED_TIMEOUT_SECONDS" \
        verify_codex_pending_rollover \
          "$CANONICAL_ROOT" \
          "$HANDOFF_AGENT" \
          "$CODEX_LAUNCHER_ROLLOVER_AGENT" \
          "$CODEX_LAUNCHER_ROLLOVER_LINEAGE_ID" \
          "$CODEX_LAUNCHER_ROLLOVER_ID" 2>&1
    ); then
      HANDOFF_CONTEXT="ERROR: CODEX LAUNCHER ROLLOVER PREFLIGHT CHANGED — stop; no rollover was mutated.
Output:
$VERIFY_OUTPUT"
    else
      EXACT_ROLLOVER_COMMON=(
        --agent "$CODEX_LAUNCHER_ROLLOVER_AGENT"
        --lineage-id "$CODEX_LAUNCHER_ROLLOVER_LINEAGE_ID"
        --rollover-id "$CODEX_LAUNCHER_ROLLOVER_ID"
      )
      BIND_OUTPUT=""
      if ! BIND_OUTPUT=$(run_bounded 3 "${ROLLOVER_CMD[@]}" --repo-root "$CANONICAL_ROOT" \
        bind-replacement "${EXACT_ROLLOVER_COMMON[@]}" \
        --replacement-task-id "$CURRENT_THREAD_ID" \
        --evidence "Codex launcher SessionStart bound the exact fresh CLI task ID" 2>&1); then
        HANDOFF_CONTEXT="ERROR: CODEX LAUNCHER EXACT ROLLOVER BIND FAILED — stop.
Output:
$BIND_OUTPUT"
      else
        RESUME_OUTPUT=""
        if ! RESUME_OUTPUT=$(run_bounded 3 "${ROLLOVER_CMD[@]}" --repo-root "$CANONICAL_ROOT" \
          resume "${EXACT_ROLLOVER_COMMON[@]}" \
          --replacement-thread-id "$CURRENT_THREAD_ID" 2>&1); then
          HANDOFF_CONTEXT="ERROR: CODEX LAUNCHER EXACT ROLLOVER RESUME FAILED — stop.
Output:
$RESUME_OUTPUT"
        elif ! HANDOFF_CONTEXT=$(run_bounded 3 "${ROLLOVER_CMD[@]}" --repo-root "$CANONICAL_ROOT" \
          detect --agent "$CODEX_LAUNCHER_ROLLOVER_AGENT" \
          --current-thread-id "$CURRENT_THREAD_ID" --format session-start 2>&1); then
          HANDOFF_CONTEXT="ERROR: CODEX LAUNCHER EXACT ROLLOVER READBACK FAILED — stop.
Output:
$HANDOFF_CONTEXT"
        fi
        unset RESUME_OUTPUT
      fi
      unset BIND_OUTPUT EXACT_ROLLOVER_COMMON
    fi
    unset VERIFY_OUTPUT
  fi
  unset ROLLOVER_LINK_HELPER
fi

# Rollover packets are lineage-scoped and may legitimately coexist. A driver
# cold-start is different: only one live Claude session may own a handoff slot
# at a time. The lease claim (plus session-record, venv-pin, primary-on-main,
# and rollover detect) runs inside the consolidated one-process gate below —
# see GATE INVOCATION. Generation-sidecar rationale (formal CF F001 round 3 on
# #5896) and takeover-banner duty (#5759) are unchanged and live in the gate's
# result mapping.

build_handoff_pointer() {
  local brief_path="$1"
  cat <<EOF
PREVIOUS-SESSION HANDOFF — read this brief first, then orient via Monitor API.

Brief: $brief_path
Read with: Read tool. The target is the current agent handoff or a compact brief.
Cold-start protocol: agents_extensions/shared/rules/workflow.md § "Two-tier handoffs"

---
EOF
}

build_local_handoff_pointer() {
  local handoff_path="$1" bootstrap_path="$2"
  cat <<EOF
PREVIOUS-SESSION HANDOFF — read the local thread rollover packet first.

Agent: $HANDOFF_AGENT
Thread handoff: $handoff_path
Bootstrap prompt: $bootstrap_path
Read with: Read tool. These files are gitignored local state and must not be committed.
Cold-start protocol: docs/best-practices/codex-thread-handoff.md

---
EOF
}

build_handoff_fallback() {
  local warning_text="$1"
  local prefix="" interpreter=.venv/bin/python
  if [ -n "$WORKSPACE_PROJECT" ]; then
    interpreter='"$LU_PYTHON" -I'
  fi

  if [ -n "$warning_text" ]; then
    prefix="$warning_text

"
  fi

  cat <<EOF
${prefix}PREVIOUS-SESSION HANDOFF — legacy git router opt-in could not locate a compact handoff.

Do not dump or rewrite docs/session-state/current.md. For thread rollover, run:
$interpreter -m lu_machinery.orchestration.thread_handoff prepare --agent $HANDOFF_AGENT

---
EOF
}

# Validate SESSION_EPIC if set against fleet taxonomy selectors.
HANDOFF_IDENTITY_DEFAULT="$MACHINERY_DIR/lu_machinery/lib/handoff_identity.sh"
HANDOFF_IDENTITY_SH="${CLAUDE_HANDOFF_IDENTITY_SH:-$HANDOFF_IDENTITY_DEFAULT}"
if [ "$_SS_CODEX_CTO" = 1 ]; then HANDOFF_IDENTITY_SH="$HANDOFF_IDENTITY_DEFAULT"; fi
if [ -f "$HANDOFF_IDENTITY_SH" ]; then
  # shellcheck disable=SC1090
  source "$HANDOFF_IDENTITY_SH"
fi

SESSION_EPIC_VALID=1  # not-a-parameter: a true/false flag, not an issue number
if [ -n "${SESSION_EPIC:-}" ]; then
  if declare -f launcher_selector_resolve >/dev/null 2>&1 \
     && ! launcher_selector_resolve "$SESSION_EPIC" >/dev/null 2>&1; then
    SESSION_EPIC_VALID=0
  fi
fi
# A launcher-bound lane's handoff content is its DB note (#511); empty otherwise.
HANDOFF_NOTE_LANE=""
if [ "$SESSION_EPIC_VALID" = "1" ]; then
  HANDOFF_NOTE_LANE="$(context_handoff_note_lane)"
fi

# Optional disambiguation hint from the launcher epic (#5398). Packet families
# need not equal the epic name; detect keeps candidates when no family matches.
TASK_FAMILY_ARGS=()
if [ -n "${SESSION_EPIC:-}" ] && [ "$SESSION_EPIC_VALID" = "1" ]; then
  case "${SESSION_EPIC}" in
    harness|infra) : ;; # do not over-filter infra packets
    *) TASK_FAMILY_ARGS=(--task-family "$SESSION_EPIC") ;;
  esac
fi

# Additive remote epic hydration for a bound driver.  The API is already a
# sanitized projection, so render only the typed holder/lease fields and the
# latest state/next_action bodies.  A missing Monitor, non-200 response, bad
# JSON, or an exhausted startup budget is fail-open and leaves the existing
# local thread-rollover flow untouched.
REMOTE_EPIC_CONTEXT=""
build_remote_epic_context() {
  local stream_id="$1"
  local monitor_base="${LU_MONITOR_LOOPBACK:-http://127.0.0.1:8765}"
  local authority=""
  local port=""
  local response=""
  local http_status=""
  local payload=""
  local field=""
  local -a fields=()

  [ -n "$monitor_base" ] || return 0
  case "$monitor_base" in
    http://*) ;;
    *) return 0 ;;
  esac
  authority="${monitor_base#http://}"
  case "$authority" in
    */) authority="${authority%/}" ;;
  esac
  case "$authority" in
    localhost|127.0.0.1) ;;
    localhost:*|127.0.0.1:*)
      port="${authority#*:}"
      case "$port" in
        ''|*[!0-9]*) return 0 ;;
      esac
      ;;
    *) return 0 ;;
  esac
  command -v curl >/dev/null 2>&1 || return 0
  response="$(_hook_deadline 3 curl -sS --max-time 2 -w '\n%{http_code}' \
    "${monitor_base%/}/api/epics/v1/${stream_id}" 2>/dev/null)" || return 0
  http_status="${response##*$'\n'}"
  [ "$http_status" = "200" ] || return 0
  payload="${response%$'\n'*}"
  [ -n "$payload" ] || return 0

  while IFS= read -r -d '' field; do
    fields+=("$field")
  done < <(printf '%s' "$payload" | _hook_deadline 2 jq -j --arg stream_id "$stream_id" '
    def latest_body($kind):
      ([((.digest.pinned // []) + (.digest.recent // []))[]
        | select(.type == $kind)]
       | sort_by(.entry_id // 0)
       | last
       | (.body // "none"));
    select(
      .schema == "remote-epic-lifecycle.v1"
      and .stream_id == $stream_id
      and (.digest | type == "object")
      and (.digest.pinned | type == "array")
      and (.digest.recent | type == "array")
      and ((.lease == null)
        or ((.lease | type == "object")
          and (.lease.state | type == "string")
          and (.lease.holder | type == "object")))
    ) |
    [
      (.stream_id // $stream_id),
      (.lease.holder.agent // "none"),
      (.lease.holder.harness // "none"),
      (.lease.holder.host_id // "none"),
      (.lease.state // "unclaimed"),
      latest_body("state"),
      latest_body("next_action")
    ] | .[] | tostring, ([0] | implode)
  ' 2>/dev/null)
  [ "${#fields[@]}" -eq 7 ] || return 0

  REMOTE_EPIC_CONTEXT="REMOTE EPIC STATE (Monitor API)
Stream: ${fields[0]}
Holder: ${fields[1]} · ${fields[2]} · ${fields[3]}
Lease: ${fields[4]}
Latest state: ${fields[5]}
Latest next action: ${fields[6]}"
}

# --- GATE INVOCATION: one python process for record/venv/primary/lease/detect.
# Crash honesty (issue #6411): a crashed helper maps to "could not determine",
# never to a business verdict such as a lease conflict.
# --session-id is the durable thread-lease/rollover identity (CURRENT_THREAD_ID,
# with the Codex env fallback); --record-session-id is the official hook
# session id that context-monitor.sh reads the session record back by. Keep
# these two args separate even though they usually coincide for Claude
# sessions (CF review on #6414 finding 1).
GATE_AGENT="$HANDOFF_AGENT"
if [ "$_SS_CODEX_CTO" = 1 ]; then
  # Bind the native session to this launcher claim before the startup gate.
  if ! CTO_INBOX_WORKER=$(printf '%s' "$STDIN_JSON" | run_bounded 3 "${PROJECT_PYTHON_COMMAND[@]}" \
    -m lu_machinery.driver_state codex-cto-identity SessionStart --bind); then
    _codex_cto_stop native_identity_or_lease_unverified
  fi
  GATE_AGENT=codex-epics
fi
GATE_ARGS=(
  --repo-root "$CANONICAL_ROOT" --project-dir "$(pwd -P)"
  --agent "$GATE_AGENT" --session-id "$CURRENT_THREAD_ID"
  --record-session-id "$SESSION_ID"
)
if [ -n "$PRIMARY_CHECKOUT" ]; then
  GATE_ARGS+=(--primary-checkout "$PRIMARY_CHECKOUT")
fi
[ -n "$TRANSCRIPT_PATH" ] && GATE_ARGS+=(--transcript-path "$TRANSCRIPT_PATH")
[ -n "$SOURCE" ] && GATE_ARGS+=(--source "$SOURCE")
[ -n "$OBSERVED_MODEL" ] && GATE_ARGS+=(--observed-model "$OBSERVED_MODEL")
[ -n "$AGENT_TYPE" ] && GATE_ARGS+=(--agent-type "$AGENT_TYPE")
[ -n "$REQUESTED_PROFILE_ID" ] && GATE_ARGS+=(--profile-id "$REQUESTED_PROFILE_ID")
# The launcher holds the CTO stream. Its native identity binds to the
# launcher capsule, independently of other lanes' rollover state.
if [ "$_SS_CODEX_CTO" != 1 ] && ! { [ "${SESSION_SEAT:-}" = cto ] && [ "${SESSION_STREAM_HARNESS:-}" = claude-code ] \
  && [ -n "$WORKSPACE_PROJECT" ]; }; then
  case "$GATE_AGENT" in
    claude|claude-*) GATE_ARGS+=(--claim-lease) ;;
  esac
  if [ "$CODEX_NORMAL_TASK" = "0" ] && [ -z "$HANDOFF_CONTEXT" ]; then GATE_ARGS+=(--detect); fi
fi
if [ ${#TASK_FAMILY_ARGS[@]} -gt 0 ]; then
  GATE_ARGS+=("${TASK_FAMILY_ARGS[@]}")
fi
ROLLOVER_BUNDLE_STREAM="${SESSION_STREAM_ID:-}"
if [ -z "$ROLLOVER_BUNDLE_STREAM" ] && [ -n "${SESSION_EPIC:-}" ] && [ "$SESSION_EPIC_VALID" = "1" ] \
  && declare -f launcher_selector_stream >/dev/null 2>&1; then
  ROLLOVER_BUNDLE_STREAM="$(launcher_selector_stream "$SESSION_EPIC" 2>/dev/null || true)"
fi
ROLLOVER_STREAM_ARGS=()
if [ -n "$ROLLOVER_BUNDLE_STREAM" ]; then
  ROLLOVER_STREAM_ARGS=(--stream "$ROLLOVER_BUNDLE_STREAM")
  GATE_ARGS+=("${ROLLOVER_STREAM_ARGS[@]}")
fi

GATE_RC=0
# Reserve 300 ms to parse the gate's result inside the shared deadline.
_SS_GATE_SAVED_DEADLINE_MS=$_SS_CMD_DEADLINE_MS
_SS_CMD_DEADLINE_MS=$(( _SS_CMD_DEADLINE_MS - 300 ))
GATE_JSON=$(run_bounded 9 "${PROJECT_PYTHON_COMMAND[@]}" \
  -m lu_machinery.hooks.session_start_gate "${GATE_ARGS[@]}" 2>/dev/null) || GATE_RC=$?
_SS_CMD_DEADLINE_MS=$_SS_GATE_SAVED_DEADLINE_MS
unset GATE_ARGS _SS_GATE_SAVED_DEADLINE_MS

GATE_FIELDS=()
if [ "$GATE_RC" -eq 0 ] && [ -n "$GATE_JSON" ]; then
  while IFS= read -r -d '' _gate_field; do
    GATE_FIELDS+=("$_gate_field")
  done < <(printf '%s' "$GATE_JSON" | _hook_deadline 2 jq -j '
    [ (.session_record.status // ""), (.session_record.verdict // .session_record.error // ""),
      (.python_version.status // ""), (.python_version.verdict // .python_version.error // ""),
      (.primary_main.status // ""), (.primary_main.verdict // .primary_main.error // ""),
      (.thread_lease.status // ""), (.thread_lease.context // ""),
      (.thread_lease.generation // ""), (.thread_lease.takeover_banner // ""),
      (.rollover_detect.status // ""), (.rollover_detect.context // ""),
      (.rollover_detect.detect_status // "")
    ] | .[] | tostring, ([0] | implode)' 2>/dev/null)
  unset _gate_field
fi

if [ "$_SS_CODEX_CTO" = 1 ]; then
  if [ "$GATE_RC" -ne 0 ] || [ "${GATE_FIELDS[0]:-}" != ok ] || [ "${GATE_FIELDS[2]:-}" != ok ] \
    || [ "${GATE_FIELDS[4]:-}" != ok ] || [ "${GATE_FIELDS[6]:-}" != skipped ] \
    || [ "${GATE_FIELDS[10]:-}" != skipped ] || [ "$SESSION_EPIC_VALID" != 1 ]; then
    _codex_cto_stop startup_gate_unverified
  fi
fi

GATE_DETECT_STATUS=""
GATE_DETECT_CONTEXT=""
if [ "$GATE_RC" -ne 0 ] || [ ${#GATE_FIELDS[@]} -lt 13 ]; then
  ISSUES+=("SESSION GATE COULD NOT RUN (rc=$GATE_RC): session-record, venv-pin, and primary-on-main checks did not run.")
  case "$HANDOFF_AGENT" in
    codex|codex-*) _codex_gate_failure "$GATE_RC" ;;
    claude|claude-*)
      if [ -z "$HANDOFF_CONTEXT" ]; then
        # The raw output is bounded; the stop line above it is never cut.
        GATE_OUTPUT="${GATE_JSON:0:512}"
        HANDOFF_CONTEXT="ERROR: SESSION GATE COULD NOT RUN (timeout/budget/runner missing) — stop; lease state UNKNOWN; do NOT force-release.
Output (first 512 characters):
${GATE_OUTPUT:-no output}"
        unset GATE_OUTPUT
      fi
      ;;
  esac
else
  case "${GATE_FIELDS[0]}" in
    ok|skipped) ;;
    issue) ISSUES+=("${GATE_FIELDS[1]}") ;;
    *) ISSUES+=("SESSION RECORD CHECK CRASHED (state unknown): ${GATE_FIELDS[1]:-unknown error}") ;;
  esac
  case "${GATE_FIELDS[2]}" in
    ok|skipped) ;;
    issue) ISSUES+=("${GATE_FIELDS[3]}") ;;
    *) ISSUES+=("VENV PIN CHECK CRASHED (state unknown): ${GATE_FIELDS[3]:-unknown error}") ;;
  esac
  case "${GATE_FIELDS[4]}" in
    ok|skipped) ;;
    issue) ISSUES+=("${GATE_FIELDS[5]}") ;;
    *) ISSUES+=("PRIMARY-ON-MAIN CHECK CRASHED (branch state unknown): ${GATE_FIELDS[5]:-unknown error}") ;;
  esac
  case "${GATE_FIELDS[6]}" in
    ok)
      # Generation reaches only the process-scoped env file (no session-keyed
      # sidecar — formal CF F001 round 3 on #5896). Takeover/heal is never
      # silent (#5759).
      if [ -n "${GATE_FIELDS[8]}" ] && [ -n "${CLAUDE_ENV_FILE:-}" ]; then
        printf 'export LEARN_UKRAINIAN_THREAD_LEASE_GENERATION=%s\n' "${GATE_FIELDS[8]}" >> "$CLAUDE_ENV_FILE" 2>/dev/null || true
      fi
      [ -n "${GATE_FIELDS[9]}" ] && INFO+=("${GATE_FIELDS[9]}")
      ;;
    skipped) ;;
    *)
      if [ -z "$HANDOFF_CONTEXT" ]; then
        HANDOFF_CONTEXT="${GATE_FIELDS[7]:-ERROR: LEASE CLAIM HELPER CRASHED — stop; lease state UNKNOWN; do NOT force-release.}"
      fi
      ;;
  esac
  case "${GATE_FIELDS[10]}" in
    ok|skipped)
      GATE_DETECT_STATUS="${GATE_FIELDS[12]}"
      GATE_DETECT_CONTEXT="${GATE_FIELDS[11]}"
      [ -n "$GATE_DETECT_CONTEXT" ] && INFO+=("$GATE_DETECT_CONTEXT")
      ;;
    *)
      if [ -z "$HANDOFF_CONTEXT" ]; then
        HANDOFF_CONTEXT="${GATE_FIELDS[11]:-ERROR: thread_handoff.py detect crashed. Stop.}"
      fi
      ;;
  esac
fi
unset GATE_JSON GATE_FIELDS

# Notebook observer marker: this is local discovery state only.  Use the
# harness owner (the hook's parent), never this short-lived hook process, so a
# live session is not swept as a dead PID.  Marker writes are bounded and
# fail-open; the existing SessionStart gate remains authoritative.
SESSION_MARKER_AGENT=""
case "$HANDOFF_AGENT" in
  claude|claude-*) SESSION_MARKER_AGENT="claude" ;;
  codex|codex-*) SESSION_MARKER_AGENT="codex" ;;
  cursor|cursor-*) SESSION_MARKER_AGENT="cursor" ;;
esac
SESSION_MARKER_PID="${SESSION_PID:-$PPID}"
if [ "$GATE_RC" -eq 0 ] && [ -n "$SESSION_MARKER_AGENT" ] && [ -n "$SESSION_ID" ] \
  && [[ "$SESSION_MARKER_PID" =~ ^[1-9][0-9]*$ ]]; then
  SESSION_MARKER_ARGS=(
    write --agent "$SESSION_MARKER_AGENT"
    --harness "${SOURCE:-$HANDOFF_AGENT}"
    --instance-id "$SESSION_ID"
    --pid "$SESSION_MARKER_PID"
  )
  [ -n "${SESSION_EPIC:-}" ] && SESSION_MARKER_ARGS+=(--epic "$SESSION_EPIC")
  [ -n "${SESSION_TASK_ID:-${SESSION_STREAM_TASK_ID:-}}" ] \
    && SESSION_MARKER_ARGS+=(--task-id "${SESSION_TASK_ID:-${SESSION_STREAM_TASK_ID:-}}")
  run_bounded 2 "${PROJECT_PYTHON_COMMAND[@]}" \
    -m lu_machinery.orchestration.session_markers "${SESSION_MARKER_ARGS[@]}" \
    >/dev/null 2>&1 || true
  unset SESSION_MARKER_ARGS
fi
unset SESSION_MARKER_AGENT SESSION_MARKER_PID
unset GATE_RC

# Advisory work gets the remaining budget after the required gate has returned.
# A slow diagnostic cannot shrink the time available to the dispatched worker's gate.
if [ "$_SS_CODEX_WORKER" = "1" ]; then
  _report_lane_and_root_health
  _report_stale_pyenv_lock
  _report_self_linked_node_modules
  _report_predeploy_failure
fi

if [ -z "$HANDOFF_CONTEXT" ] && [ "$GATE_DETECT_STATUS" = "none" ]; then
  HANDOFF_FILE="$PROJECT_DIR/docs/session-state/current.md"
  LOCAL_HANDOFF_PREFIX="${PROJECT_HOOK_STATE_ROOT:+$PROJECT_HOOK_STATE_ROOT/}.agent/${HANDOFF_AGENT}"

  if [ -n "$HANDOFF_NOTE_LANE" ]; then
    : # The lane banner names the DB note; no markdown handoff pointer competes with it.
  elif [ -f "${PROJECT_HOOK_STATE_ROOT:-$PROJECT_DIR}/.agent/${HANDOFF_AGENT}-thread-handoff.md" ]; then
    HANDOFF_CONTEXT=$(build_local_handoff_pointer "$LOCAL_HANDOFF_PREFIX-thread-handoff.md" "$LOCAL_HANDOFF_PREFIX-thread-bootstrap.md")
  elif [ "${SESSION_HANDOFF_ALLOW_GIT_ROUTER:-0}" = "1" ] && [ -f "$HANDOFF_FILE" ]; then
    AGENT_HANDOFF=$(sed -n "s/^[[:space:]]*-[[:space:]]*${HANDOFF_AGENT}:[[:space:]]*//p" "$HANDOFF_FILE" 2>/dev/null | head -1 | sed 's/[[:space:]]*$//')

    if [ -n "$AGENT_HANDOFF" ]; then
      if [ -f "$PROJECT_DIR/$AGENT_HANDOFF" ]; then
        HANDOFF_CONTEXT=$(build_handoff_pointer "$AGENT_HANDOFF")
      else
        HANDOFF_WARNINGS="WARN: Agent-Handoff for $HANDOFF_AGENT pointed to $AGENT_HANDOFF but file missing on disk."
      fi
    fi

    MARKER_BRIEF=$(grep -m1 '^Latest-Brief:' "$HANDOFF_FILE" 2>/dev/null | sed 's/^Latest-Brief:[[:space:]]*//; s/[[:space:]]*$//')

    if [ -z "$HANDOFF_CONTEXT" ] && [ -n "$MARKER_BRIEF" ]; then
      if [ -f "$PROJECT_DIR/$MARKER_BRIEF" ]; then
        HANDOFF_CONTEXT=$(build_handoff_pointer "$MARKER_BRIEF")
      else
        HANDOFF_WARNINGS="WARN: Latest-Brief pointed to $MARKER_BRIEF but file missing on disk."
      fi
    fi

    if [ -z "$HANDOFF_CONTEXT" ]; then
      # shellcheck disable=SC2016
      TABLE_BRIEF=$(sed -n 's/.*\*\*Brief (read first):\*\* `\([^`]*\)`.*/\1/p' "$HANDOFF_FILE" 2>/dev/null | head -1)

      if [ -n "$TABLE_BRIEF" ]; then
        if [ -f "$PROJECT_DIR/$TABLE_BRIEF" ]; then
          if [ -z "$MARKER_BRIEF" ]; then
            HANDOFF_WARNINGS="${HANDOFF_WARNINGS:+$HANDOFF_WARNINGS
}WARN: Latest-Brief marker missing in current.md — fell back to table regex. Add the marker to fix."
          fi
          HANDOFF_CONTEXT="${HANDOFF_WARNINGS:+$HANDOFF_WARNINGS

}$(build_handoff_pointer "$TABLE_BRIEF")"
        else
          HANDOFF_WARNINGS="${HANDOFF_WARNINGS:+$HANDOFF_WARNINGS
}WARN: Latest-Brief pointed to $TABLE_BRIEF but file missing on disk."
        fi
      fi
    fi

    if [ -z "$HANDOFF_CONTEXT" ]; then
      HANDOFF_WARNINGS="${HANDOFF_WARNINGS:+$HANDOFF_WARNINGS
}WARN: Could not locate latest brief in current.md under legacy router opt-in. Not dumping git-tracked router contents."
      HANDOFF_CONTEXT=$(build_handoff_fallback "$HANDOFF_WARNINGS")
    fi
  fi

  if [ -z "$HANDOFF_CONTEXT" ] && [ -z "$GATE_DETECT_CONTEXT" ]; then
    if ! HANDOFF_CONTEXT=$(run_bounded 3 "${ROLLOVER_CMD[@]}" \
      --repo-root "$CANONICAL_ROOT" detect --agent "$HANDOFF_AGENT" \
      --current-thread-id "$CURRENT_THREAD_ID" "${TASK_FAMILY_ARGS[@]}" \
      "${ROLLOVER_STREAM_ARGS[@]}" --format session-start 2>&1); then
      HANDOFF_CONTEXT="ERROR: thread_handoff.py detect failed. Stop.
Output:
$HANDOFF_CONTEXT"
    fi
  fi
fi

# Hydrate the remote lease after the existing gate and local rollover read have
# had their chance to run.  This keeps the additive GET from starving the
# established thread-handoff path under the aggregate startup budget.
# The CTO seat reads its state from the driver-state database (lane cto), not
# from the epics lane's remote digest.
if [ -n "${SESSION_EPIC:-}" ] && [ "$SESSION_EPIC_VALID" = "1" ] && [ "${SESSION_SEAT:-}" != cto ] \
  && declare -f launcher_selector_stream >/dev/null 2>&1; then
  REMOTE_EPIC_STREAM="$ROLLOVER_BUNDLE_STREAM"
  case "$REMOTE_EPIC_STREAM" in
    epic:*)
      REMOTE_EPIC_NUMBER="${REMOTE_EPIC_STREAM#epic:}"
      case "$REMOTE_EPIC_NUMBER" in
        ''|0*|*[!0-9]*) ;;
        *) build_remote_epic_context "$REMOTE_EPIC_STREAM" ;;
      esac
      unset REMOTE_EPIC_NUMBER
      ;;
  esac
  unset REMOTE_EPIC_STREAM
fi
unset ROLLOVER_BUNDLE_STREAM

# Epic assignment banner
EPIC_BANNER=""
if [ -n "${SESSION_EPIC:-}" ] && [ "$SESSION_EPIC_VALID" = "1" ] && [ "${SESSION_SEAT:-}" = cto ]; then
  # start-claude-cto.sh: the combined CTO and cross-epic lead holds the
  # epics lease, but it is not that lane's driver (#12496).
  EPIC_BANNER="CTO SEAT: combined CTO and cross-epic lead on the ${SESSION_EPIC} lease (binding — from the launch command).
The cto skill governs service restarts. State: lu-driver-state render --lane cto
and lu-driver-state check --lane cto (the driver-state database is the CTO state).
$(context_handoff_authority "$HANDOFF_NOTE_LANE")"
elif [ -n "${SESSION_EPIC:-}" ] && [ "$SESSION_EPIC_VALID" = "1" ]; then
  EPIC_BANNER="ASSIGNED EPIC: ${SESSION_EPIC}.epic (binding — from the launch command).
You are the ${SESSION_EPIC} lane, NOT the main orchestrator. Do not claim or work
other lanes' queues. Rollover namespace: ${HANDOFF_AGENT}.
$(context_handoff_authority "$HANDOFF_NOTE_LANE")"
elif [ -n "${SESSION_EPIC:-}" ] && [ "$SESSION_EPIC_VALID" = "0" ]; then
  VALID_SELECTORS_HELP=""
  if declare -f launcher_selector_help >/dev/null 2>&1; then
    VALID_SELECTORS_HELP="$(launcher_selector_help)"
  fi
  EPIC_BANNER="ERROR: unknown SESSION_EPIC '${SESSION_EPIC}' — epic binding STOPPED.
${VALID_SELECTORS_HELP:+$VALID_SELECTORS_HELP
}NO EPIC ASSIGNED (unknown SESSION_EPIC fell back to unassigned mode).
Do NOT default to 'main orchestrator'. Resolve your lane in this order:
1. The user's first message names the epic → that binds.
2. .agent/lane-assignments.md maps this agent type to exactly ONE epic → that binds.
3. Otherwise ASK THE USER one question ('which epic is this session?') BEFORE
   claiming any lane, reading any thread handoff as your own, or touching queues."
elif [ "$IS_CODEX_SESSION" = "1" ]; then
  EPIC_BANNER=""
else
  EPIC_BANNER="NO EPIC ASSIGNED (launcher had no --epic flag).
Do NOT default to 'main orchestrator'. Resolve your lane in this order:
1. The user's first message names the epic → that binds.
2. .agent/lane-assignments.md maps this agent type to exactly ONE epic → that binds.
3. Otherwise ASK THE USER one question ('which epic is this session?') BEFORE
   claiming any lane, reading any thread handoff as your own, or touching queues."
fi

# The Codex driver board is generated only after the launcher owns its exact
# stream lease and has completed rollover preflight. Inject it into the actual
# SessionStart context so the operator never has to paste or re-request it.
CODEX_COLD_START_BOARD=""
case "$HANDOFF_AGENT" in
  codex|codex-*)
    if [ "$_SS_CODEX_CTO" = 0 ] && [ -n "${SESSION_EPIC:-}" ] && [ "$SESSION_EPIC_VALID" = "1" ]; then
      CODEX_COLD_START_PATH="$PROJECT_DIR/.claude/${SESSION_EPIC}-epic/CODEX-COLD-START.md"
      if [ -f "$CODEX_COLD_START_PATH" ]; then
        CODEX_COLD_START_BOARD=$(<"$CODEX_COLD_START_PATH")
      else
        ISSUES+=("CODEX COLD-START BOARD MISSING: launcher must bootstrap and inject $CODEX_COLD_START_PATH before driving.")
      fi
      unset CODEX_COLD_START_PATH
    fi
    ;;
esac

# Build Profile Capsule
CAPSULE_ORIENTATION_URL="http://localhost:8765/api/orient?session=${SESSION_ID:-}"
if [ "${LEARN_UKRAINIAN_COLD_START_PROFILE:-}" = "compact" ]; then
  CAPSULE_ORIENTATION_URL="http://localhost:8765/api/orient?lean=true&session=${SESSION_ID:-}"
fi

if [ "$IS_CODEX_SESSION" = "1" ]; then
  # An ordinary task binds no fleet hydration, and its 500-byte context
  # (#10952) must keep room for the notices below, so it states none.
  CODEX_HYDRATION=""
  if [ "$CODEX_NORMAL_TASK" != "1" ]; then
    CODEX_HYDRATION=" Fleet hydration is ${SESSION_EPIC:+bound to ${SESSION_EPIC}; }${SESSION_EPIC:-unbound for this ordinary task}."
  fi
  CAPSULE="CODEX SESSION: profile=${LEARN_UKRAINIAN_PROFILE_ID:-fallback}; model=${OBSERVED_MODEL:-${LEARN_UKRAINIAN_MAIN_MODEL_ID:-unknown}}; context=${LEARN_UKRAINIAN_MAIN_CONTEXT_WINDOW_TOKENS:-0}; trusted=${LEARN_UKRAINIAN_TRUSTED:-0}.
Native compaction is runtime-owned.${CODEX_HYDRATION}
Orientation (on demand): ${CAPSULE_ORIENTATION_URL#http://localhost:8765}"
  unset CODEX_HYDRATION
else
  CAPSULE="--- SESSION PROFILE CAPSULE ---
Profile: ${LEARN_UKRAINIAN_PROFILE_ID:-fallback}
Requested Profile: ${LEARN_UKRAINIAN_REQUESTED_PROFILE_ID:-None}
Declared Model: ${LEARN_UKRAINIAN_EXPECTED_MAIN_MODEL_ID:-${LEARN_UKRAINIAN_MAIN_MODEL_ID:-unknown}}
Declared Window: ${LEARN_UKRAINIAN_EXPECTED_MAIN_CONTEXT_WINDOW_TOKENS:-0}
Effective Window: ${LEARN_UKRAINIAN_MAIN_CONTEXT_WINDOW_TOKENS:-0}
Observed Model: ${OBSERVED_MODEL:-None}
Cold Start: ${LEARN_UKRAINIAN_COLD_START_PROFILE:-compact}
Budget: ${LEARN_UKRAINIAN_COLD_START_BUDGET_TOKENS:-0}
Auto-Compact Capacity: ${LEARN_UKRAINIAN_AUTO_COMPACT_CAPACITY_TOKENS:-None}
Trusted: ${LEARN_UKRAINIAN_TRUSTED:-0} (${LEARN_UKRAINIAN_RESOLUTION_REASON:-missing-profile})
Session ID: ${SESSION_ID:-None}
Orientation URL: $CAPSULE_ORIENTATION_URL
--------------------------------"
fi

# Build output
CONTEXT="$CAPSULE"
if [ -n "$EPIC_BANNER" ]; then
  CONTEXT="$CONTEXT

$EPIC_BANNER"
fi
if [ -n "$REMOTE_EPIC_CONTEXT" ]; then
  CONTEXT="$CONTEXT

$REMOTE_EPIC_CONTEXT"
fi
if [ -n "$HANDOFF_CONTEXT" ]; then
  CONTEXT="$CONTEXT

$HANDOFF_CONTEXT"
fi
if [ -n "$CODEX_COLD_START_BOARD" ]; then
  CONTEXT="$CONTEXT

CODEX COLD-START BOARD (launcher-injected)
$CODEX_COLD_START_BOARD"
fi

# The ordinary Codex context is contracted under 500 bytes (#10952), so it
# lists the same notices without the section banner and indentation.
SETUP_CHECK_HEADER="

SESSION SETUP CHECK:"
SETUP_CHECK_BULLET="  - "
if [ "$CODEX_NORMAL_TASK" = "1" ]; then
  SETUP_CHECK_HEADER=""
  SETUP_CHECK_BULLET="- "
fi

if [ ${#ISSUES[@]} -gt 0 ]; then
  CONTEXT="$CONTEXT$SETUP_CHECK_HEADER
ISSUES:"
  for issue in "${ISSUES[@]}"; do
    CONTEXT="$CONTEXT
$SETUP_CHECK_BULLET$issue"
  done
fi

if [ ${#INFO[@]} -gt 0 ]; then
  if [ ${#ISSUES[@]} -eq 0 ]; then
    CONTEXT="$CONTEXT$SETUP_CHECK_HEADER"
  fi
  CONTEXT="$CONTEXT
INFO:"
  for info in "${INFO[@]}"; do
    CONTEXT="$CONTEXT
$SETUP_CHECK_BULLET$info"
  done
fi
unset SETUP_CHECK_HEADER SETUP_CHECK_BULLET

# UTF-8 byte length of $1, in pure bash.
_ss_bytes() {
  local LC_ALL=C
  _SS_BYTES=${#1}
}

# The Monitor steering snapshot for a Claude CTO or lane-driver seat (machinery
# #2119): the last command, so it never takes time from the gate, and the only
# one whose failure is shown as "unknown" instead of dropping the session's text.
# Budgets are UTF-8 bytes. The snapshot add-on (its blank-line separator
# included) is at most 3000 (CTO) or 1500 (driver), and the whole context at
# most 6000 or 4500 (LU_SESSION_START_MAX_BYTES may lower it) whenever the
# existing text leaves the 64-byte fallback reserve. Existing gate and
# hydration text is never cut: past that allowance only the fallback line is
# added, and past 8000 bytes it goes first with the gate's stop line, inside
# Claude's 2000-character preview.
_session_start_add_snapshot() {
  local seat="$1" codex_cto="${2:-0}" combined addon allowance cap text="" rc=0 stop=""
  if [ "$seat" = cto ]; then combined=6000 addon=3000; else combined=4500 addon=1500; fi
  if [ "$codex_cto" = 1 ]; then combined=2750 addon=2000; fi
  if [[ "${LU_SESSION_START_MAX_BYTES:-}" =~ ^[1-9][0-9]{0,5}$ ]] && (( LU_SESSION_START_MAX_BYTES < combined )); then
    combined=$LU_SESSION_START_MAX_BYTES
    (( addon > combined )) && addon=$combined
  fi
  allowance=$(( combined - 64 ))
  _ss_bytes "$CONTEXT"
  if (( _SS_BYTES > allowance )); then
    text="MONITOR SNAPSHOT: unknown(reason=context_over_budget)"
    if [ "$codex_cto" = 1 ] || (( _SS_BYTES > 8000 )); then
      [[ "${HANDOFF_CONTEXT:-}" == ERROR:* ]] && stop="${HANDOFF_CONTEXT%%$'\n'*}
"
      CONTEXT="$stop$text

$CONTEXT"
    else
      CONTEXT="$CONTEXT

$text"
    fi
    return 0
  fi
  cap=$(( combined - _SS_BYTES ))
  (( cap > addon )) && cap=$addon
  cap=$(( cap - 2 ))
  # At most 1.5 s, and never started with under 150 ms left.
  if ! _ss_clamp 1.5 || [[ "$_SS_TIMEOUT" == 0.0[0-9][0-9] || "$_SS_TIMEOUT" == 0.1[0-4][0-9] ]]; then
    text="MONITOR SNAPSHOT: unknown(reason=budget_exhausted)"
  elif [ -z "$_HOOK_TIMEOUT_BIN" ]; then
    text="MONITOR SNAPSHOT: unknown(reason=no_timeout_binary)"
  else
    # The command's own HTTP timeout ends 100 ms before the kill, so it can still print its typed line.
    local kill_whole="${_SS_TIMEOUT%%.*}" kill_fraction="1${_SS_TIMEOUT#*.}" kill_ms http
    kill_ms=$(( kill_whole * 1000 + kill_fraction - 1000 ))
    printf -v http '%d.%03d' $(( (kill_ms - 100) / 1000 )) $(( (kill_ms - 100) % 1000 ))
    text=$("$_HOOK_TIMEOUT_BIN" -s KILL "$_SS_TIMEOUT" "${PROJECT_PYTHON_COMMAND[@]}" \
      -m lu_machinery.api.orient_steering --seat "$seat" --max-bytes "$cap" --timeout "$http" 2>/dev/null) || rc=$?
    _ss_bytes "$text"
    if [ "$rc" -eq 124 ] || [ "$rc" -eq 137 ]; then
      text="MONITOR SNAPSHOT: unknown(reason=timeout)"
    elif [ "$rc" -ne 0 ] || [ -z "$text" ]; then
      text="MONITOR SNAPSHOT: unknown(reason=snapshot_command_failed)"
    elif (( _SS_BYTES > cap )); then
      text="MONITOR SNAPSHOT: unknown(reason=over_budget)"
    fi
  fi
  if [ "$codex_cto" = 1 ] && [[ "$text" == 'MONITOR SNAPSHOT: unknown'* ]]; then
    CONTEXT="$text

$CONTEXT"
  else
    CONTEXT="$CONTEXT

$text"
  fi
}

# JSON string body for $1 in pure bash, no subprocess: escapes backslash,
# quote, newline, carriage return and tab, and drops other control bytes.
_json_escape_bash() {
  local LC_ALL=C value="$1"
  value="${value//\\/\\\\}"
  value="${value//\"/\\\"}"
  value="${value//$'\n'/\\n}"
  value="${value//$'\r'/\\r}"
  value="${value//$'\t'/\\t}"
  value="${value//[$'\x01'-$'\x1f']/}"
  _JSON_ESCAPED="$value"
}

# One SessionStart JSON write. Each serializer's output is held in a variable
# and stdout is written exactly once, so a serializer killed half-way can never
# leave a partial object in front of the next. jq first, then the project
# interpreter, then pure bash, which cannot fail and keeps the whole message,
# its gate stop text included. The emit owns one shared 1 s reserve, ending by
# 9.5 s after the hook started.
_emit_session_start_json() {
  local msg="$1" out="" emit_deadline
  _ss_now_ms
  emit_deadline=$(( _SS_NOW_MS + 1000 ))
  (( emit_deadline > _SS_END_MS )) && emit_deadline=$_SS_END_MS
  local _SS_CMD_DEADLINE_MS="$emit_deadline"
  if command -v jq >/dev/null 2>&1 && _ss_clamp 0.5 && [[ "$_SS_TIMEOUT" != 0.0[0-4][0-9] ]]; then
    out=$(_hook_deadline "$_SS_TIMEOUT" jq -c -n --arg msg "$msg" \
      '{"hookSpecificOutput":{"hookEventName":"SessionStart","additionalContext":$msg}}' 2>/dev/null) || out=""
    [ -n "$out" ] || echo "WARNING: jq failed emitting SessionStart JSON; trying the next serializer." >&2
  fi
  if [ -z "$out" ] && [ -x "${BOUNDED_PYTHON:-}" ] && _ss_clamp 1 && [[ "$_SS_TIMEOUT" != 0.[01][0-9][0-9] ]]; then
    out=$(printf '%s' "$msg" | _hook_deadline "$_SS_TIMEOUT" "$BOUNDED_PYTHON" -I -c \
      'import json,sys; print(json.dumps({"hookSpecificOutput":{"hookEventName":"SessionStart","additionalContext":sys.stdin.read()}}))' \
      2>/dev/null) || out=""
  fi
  if [ -z "$out" ]; then
    _json_escape_bash "$msg"
    out='{"hookSpecificOutput":{"hookEventName":"SessionStart","additionalContext":"'"$_JSON_ESCAPED"'"}}'
  fi
  printf '%s\n' "$out" && _SESSION_START_EMITTED=1
}

if [ "$_SS_CODEX_CTO" = 1 ]; then
  CONTEXT="CODEX CTO STARTUP VERIFIED
Native SessionStart ID $SESSION_ID. Profile native_codex_cto. Lease $SESSION_STREAM_ID generation $SESSION_STREAM_GENERATION.
Fleet recipient claude-cto. Set LU_INBOX_WORKER=$CTO_INBOX_WORKER for each registered inbox or tracker invocation.
Load .agents/skills/cto/SKILL.md. Run lu-driver-state render --lane cto, check --lane cto and show the newest handoff_note if present. List all live and just-settled CTO tasks. Read the CTO board and Fleet plane. Check stream membership, Monitor projects and milestones, and GitHub issues and PRs as directed there."
  _session_start_add_snapshot cto "$_SS_CODEX_CTO"
elif [ -n "$_SS_CLAUDE_SEAT" ] && [ "${SESSION_EPIC_VALID:-0}" = "1" ]; then
  _session_start_add_snapshot "$_SS_CLAUDE_SEAT"
fi
_emit_session_start_json "$CONTEXT"
exit 0
