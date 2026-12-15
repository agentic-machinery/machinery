#!/usr/bin/env bash
# Common session supervisor helper for non-Claude launchers (Grok, Kimi, ...).
#
# Launchers source this file and call claim_session_supervisor_env to open or
# resume an epic stream lease through the agent-agnostic session-stream
# supervisor (`scripts.session_supervisor`). The supervisor emits a JSON
# bootstrap capsule; this helper parses it, exports the full SESSION_STREAM_*
# envelope the hook surface expects, verifies the required subset, and writes a
# JSON capsule for later diagnostics.
#
# Usage:
#   source "${PROJECT_DIR}/scripts/lib/session_supervisor.sh"
#   claim_session_supervisor_env \
#       "epic:4707" "codex" "codex-tui" "5512-pr-j1-launchers" "codex-$$" \
#       "${PROJECT_DIR}" "start-codex.sh" "harness"
#
# The helper fails the launch closed (exit 1) if the supervisor returns an
# error or if the exported lease envelope is incomplete.

# The machinery package's name (its directory name in checkout paths and its
# import name), from this file's unresolved location (design-v1 amendment 1).
# Module names handed to Python are this name plus the package-relative suffix.
# SESSION_SUPERVISOR_PACKAGE_DIR is that package directory, which holds the lane
# wrappers a successor replays.
_session_supervisor_lib_dir="$(CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)" || _session_supervisor_lib_dir=''
SESSION_SUPERVISOR_PACKAGE_DIR="${_session_supervisor_lib_dir%/*}"
SESSION_SUPERVISOR_PACKAGE="${SESSION_SUPERVISOR_PACKAGE_DIR##*/}"
# Every Python child that runs this package starts through the shared module
# bootstrap (-I, the package loaded from this tree by spec; #100 R68).
# shellcheck source=scripts/lib/project_interpreter.sh
[ -z "$_session_supervisor_lib_dir" ] || source "$_session_supervisor_lib_dir/project_interpreter.sh"

# Load the selector SSOT when this helper is sourced independently.  The
# launcher normally sources handoff_identity.sh first; this guarded import also
# keeps stream resolution available to direct session-supervisor consumers.
if ! declare -F launcher_selector_stream >/dev/null 2>&1; then
  if [ -f "$_session_supervisor_lib_dir/handoff_identity.sh" ]; then
    # shellcheck disable=SC1091
    source "$_session_supervisor_lib_dir/handoff_identity.sh"
  fi
fi
unset _session_supervisor_lib_dir

# stream_id_for_epic <lane-or-lane.topic>
# Return the canonical session stream id.  The exact allowlist lives in
# launcher_selector_resolve in handoff_identity.sh; unknown selectors return
# empty and must be rejected by callers.
stream_id_for_epic() {
  if declare -F launcher_selector_stream >/dev/null 2>&1; then
    launcher_selector_stream "${1:-}"
  else
    return 1
  fi
}

# _iso_timestamp
# Print current UTC timestamp in ISO-8601 Z format.
_iso_timestamp() {
  date -u +"%Y-%m-%dT%H:%M:%SZ"
}

# _shell_json_string <value>
# Escape a string for inclusion in a JSON object (no surrounding quotes).
_shell_json_string() {
  local text="$1"
  text="${text//\\/\\\\}"
  text="${text//\"/\\\"}"
  text="${text//$'\n'/\\n}"
  text="${text//$'\r'/\\r}"
  text="${text//$'\t'/\\t}"
  printf '%s' "$text"
}

# claim_session_supervisor_env <stream> <agent> <harness> <task-id> <instance-id> <project-dir> <launcher> <epic>
#
# Calls the common supervisor to open the stream lease, parses the returned
# JSON capsule, exports SESSION_STREAM_* variables, and writes a capsule under
# <canonical-state-root>/.agent/session-capsules/<stream-safe>/<iso>-<pid>.json.
claim_session_supervisor_env() {
  if [ "$#" -lt 8 ]; then
    echo "Error: claim_session_supervisor_env requires 8 arguments." >&2
    return 1
  fi

  local stream="$1"
  local agent="$2"
  local harness="$3"
  local task_id="$4"
  local instance_id="${5:-${2}-$$}"
  local project_dir="$6"
  local launcher="$7"
  local epic="$8"

  project_host_context --directory "$project_dir" || return 1
  local state_root="$LU_STATE_ROOT" python_bin="$LU_PYTHON"

  local supervisor_tmp release_tmp
  supervisor_tmp="$(mktemp)"
  release_tmp="${supervisor_tmp}.release"
  # Ensure cleanup even on early return.
  # shellcheck disable=SC2064
  trap "rm -f '$supervisor_tmp' '$release_tmp'" RETURN

  local stream_normalized="${stream//:/-}"
  local lineage_id="lineage-${stream_normalized}-${agent}-${$}"
  # Remote v1 uses the design-note TTL; liveness is carried by the independent
  # launcher renew loop, never by a server-side PID probe.
  local ttl_seconds=900
  local host_id
  if [ "${LU_MONITOR_HOST_ID+x}" = x ]; then
    host_id="${LU_MONITOR_HOST_ID:-local}"
  else
    host_id="$(project_python_run "$python_bin" -m "$SESSION_SUPERVISOR_PACKAGE.api.occupancy_local" resolve-host-id 2>/dev/null)" || host_id="local"
    if [ -z "$host_id" ]; then
      host_id="local"
    fi
  fi
  export LU_MONITOR_HOST_ID="$host_id"
  local heartbeat_at
  heartbeat_at="$(_iso_timestamp)"

  local -a supervisor_args=(
    "-m" "$SESSION_SUPERVISOR_PACKAGE.session_supervisor"
    "open"
    "--role" "driver"
    "--stream" "$stream"
    "--agent" "$agent"
    "--harness" "$harness"
    "--instance-id" "$instance_id"
    "--process-id" "$$"
    "--lineage-id" "$lineage_id"
    "--ttl-seconds" "$ttl_seconds"
    "--host-id" "$host_id"
  )
  if [ -n "$task_id" ]; then
    supervisor_args+=("--task-id" "$task_id")
  fi

  local expected_generation="" expected_session=""
  if [ -n "${SESSION_SUPERVISOR_WAKE_DELIVERY:-}" ]; then
    if [ "${SESSION_SUPERVISOR_WAKE_STREAM:-}" != "$stream" ]; then
      echo "Error: supervisory event stream does not match this launcher." >&2
      return 1
    fi
    local watcher launch_plan launch_identity
    watcher="$(cd "$(dirname "${BASH_SOURCE[0]}")/../ai_agent_bridge" && pwd)/inbox_watch.sh"
    launch_plan="$("$watcher" "$agent" --launch-plan "$SESSION_SUPERVISOR_WAKE_DELIVERY" --stream "$stream")" || return 1
    launch_identity="$("$python_bin" -I -c 'import json,sys; p=json.loads(sys.argv[1]); print(p["session_id"]); print(p["generation"])' "$launch_plan")" || return 1
    expected_generation="${launch_identity##*$'\n'}"
    expected_session="${launch_identity%%$'\n'*}"
    supervisor_args+=("--session-id" "$expected_session")
  fi

  if ! project_python_run "$python_bin" "${supervisor_args[@]}" > "$supervisor_tmp" 2>&1; then
    # Remote v1 is TTL-only: an unexpired lease is live regardless of PID.
    # Local --local callers retain proof-gated dead-process recovery; launchers
    # must not silently switch to that local path when Monitor refuses a claim.
    if grep -q "already has live session" "$supervisor_tmp" 2>/dev/null \
        && [ "${LC_DRIVER_FORCE:-0}" = "1" ] \
        && [ -z "${SESSION_SUPERVISOR_WAKE_DELIVERY:-}" ]; then
      echo "Session supervisor: attributed --force release of ${stream}" >&2
      if ! project_python_run "$python_bin" -m "$SESSION_SUPERVISOR_PACKAGE.session_supervisor" release --role driver --force \
          --stream "$stream" \
          --actor-agent "$agent" \
          --actor-host-id "$host_id" \
          --reason "operator force takeover via ${launcher} (#8229)" \
          > "$release_tmp" 2>&1; then
        echo "Error: attributed force release of ${stream} failed" >&2
        sed 's/^/  supervisor: /' "$supervisor_tmp" >&2
        sed 's/^/  supervisor: /' "$release_tmp" >&2
        rm -f "$release_tmp"
        return 1
      fi
      rm -f "$release_tmp"
      if ! project_python_run "$python_bin" "${supervisor_args[@]}" > "$supervisor_tmp" 2>&1; then
        echo "Error: session supervisor failed to claim ${stream} after --force release" >&2
        sed 's/^/  supervisor: /' "$supervisor_tmp" >&2
        return 1
      fi
    else
      echo "Error: session supervisor failed to claim ${stream}" >&2
      sed 's/^/  supervisor: /' "$supervisor_tmp" >&2
      if grep -q "already has live session" "$supervisor_tmp" 2>/dev/null; then
        echo "  hint: Monitor still holds a live lease for this epic stream." >&2
        echo "  diagnose: .venv/bin/python -m lu_machinery.session_streams handoff-status --stream ${stream}" >&2
        echo "  follow the holder and expiry diagnosis; retry the Monitor claim after expiry." >&2
        if [ -n "${SESSION_SUPERVISOR_WAKE_DELIVERY:-}" ]; then
          echo "  supervisory successor launches cannot --force; the operator flag is one-shot." >&2
        fi
      fi
      return 1
    fi
  fi

  # Parse the supervisor's JSON capsule into sourceable export statements.
  local exports
  exports="$("$python_bin" -I - "$stream" "$agent" "$harness" "$instance_id" "$$" "$task_id" "$ttl_seconds" "$heartbeat_at" "$supervisor_tmp" <<'PY'
import json, shlex, sys

capsule_path = sys.argv[-1]
with open(capsule_path, encoding="utf-8") as handle:
    capsule = json.load(handle)
lease = (capsule.get("identity") or {}).get("lease") or {}
stream, agent, harness, instance_id, process_id, task_id, ttl, heartbeat_at = sys.argv[1:-1]

exports = {
    "SESSION_STREAM_ID": stream,
    "SESSION_STREAM_SESSION_ID": lease.get("session_id", ""),
    "SESSION_STREAM_LEASE_ID": lease.get("lease_id", ""),
    "SESSION_STREAM_GENERATION": str(lease.get("generation", "")),
    "SESSION_STREAM_FENCING_TOKEN": str(lease.get("fencing_token", "")),
    "SESSION_STREAM_AGENT": agent,
    "SESSION_STREAM_HARNESS": harness,
    "SESSION_STREAM_INSTANCE_ID": instance_id,
    "SESSION_STREAM_PROCESS_ID": process_id,
    "SESSION_STREAM_HEARTBEAT_AT": heartbeat_at,
    "SESSION_STREAM_EXPIRES_AT": lease.get("expires_at", ""),
    "SESSION_STREAM_TTL_SECONDS": ttl,
    "SESSION_STREAM_VERSION": "1",
}
if task_id:
    exports["SESSION_STREAM_TASK_ID"] = task_id

for key, value in exports.items():
    print(f"export {shlex.quote(key)}={shlex.quote(str(value))}")
PY
)"
  if [ -z "$exports" ]; then
    echo "Error: failed to parse supervisor capsule for ${stream}." >&2
    cat "$supervisor_tmp" >&2
    return 1
  fi

  # shellcheck source=/dev/null
  eval "$exports"

  # Read/claim races can advance the stream between preflight and CAS. Never
  # start a provider for a generation beyond this event's one-successor budget.
  if [ -n "$expected_generation" ] && { [ "${SESSION_STREAM_GENERATION:-}" != "$expected_generation" ] \
      || [ "${SESSION_STREAM_SESSION_ID:-}" != "$expected_session" ]; }; then
    project_python_run "$python_bin" -m "$SESSION_SUPERVISOR_PACKAGE.session_supervisor" close --role driver >/dev/null || true
    echo "Error: supervisory wake was superseded before the lease claim." >&2
    return 1
  fi

  # Required envelope check.
  if [ -z "${SESSION_STREAM_ID:-}" ] || [ -z "${SESSION_STREAM_SESSION_ID:-}" ] || [ -z "${SESSION_STREAM_LEASE_ID:-}" ]; then
    echo "Error: supervisor output is missing required SESSION_STREAM_* fields." >&2
    cat "$supervisor_tmp" >&2
    return 1
  fi

  # Write a versioned capsule for diagnostics and resume.
  local stream_safe="${stream//:/-}"
  stream_safe="${stream_safe// /-}"
  local capsule_dir="$state_root/.agent/session-capsules/$stream_safe"
  mkdir -p "$capsule_dir"
  local capsule_name
  capsule_name="$(_iso_timestamp)-$$.json"
  # Normalize to a safe filename (replace colons and spaces).
  capsule_name="${capsule_name//:/-}"
  capsule_name="${capsule_name// /-}"
  local capsule_path="$capsule_dir/$capsule_name"

  local task_id_json
  if [ -n "${SESSION_STREAM_TASK_ID:-}" ]; then
    task_id_json="\"$(_shell_json_string "$SESSION_STREAM_TASK_ID")\""
  else
    task_id_json="null"
  fi

  cat > "$capsule_path" <<EOF
{
  "schema_version": 1,
  "written_at": "$(_iso_timestamp)",
  "launcher": "$(_shell_json_string "$launcher")",
  "epic": "$(_shell_json_string "$epic")",
  "stream_id": "$(_shell_json_string "$SESSION_STREAM_ID")",
  "session_id": "$(_shell_json_string "$SESSION_STREAM_SESSION_ID")",
  "lease_id": "$(_shell_json_string "$SESSION_STREAM_LEASE_ID")",
  "agent": "$(_shell_json_string "$SESSION_STREAM_AGENT")",
  "harness": "$(_shell_json_string "$SESSION_STREAM_HARNESS")",
  "instance_id": "$(_shell_json_string "$SESSION_STREAM_INSTANCE_ID")",
  "process_id": ${SESSION_STREAM_PROCESS_ID},
  "task_id": $task_id_json
}
EOF

  # FAIL-HANDOFF lanes close the *exact* launcher-owned lease later by reading
  # this receipt. Keep it derived from the export payload above so the running
  # environment, diagnostic capsule, and close receipt cannot drift.
  local lease_receipt_dir="$project_dir/.claude/${epic}-epic"
  local lease_receipt_path="$lease_receipt_dir/session-lease.env"
  if ! mkdir -p "$lease_receipt_dir"; then
    echo "Warning: could not create session lease receipt directory: ${lease_receipt_dir}" >&2
  elif ! printf '%s\n' "$exports" > "$lease_receipt_path"; then
    echo "Warning: could not write session lease receipt: ${lease_receipt_path}" >&2
  fi

  echo "Session supervisor: claimed ${SESSION_STREAM_ID} session ${SESSION_STREAM_SESSION_ID}"
  echo "Session capsule: ${capsule_path#"$state_root/"}"

  # Export the capsule path for consumers / tests.
  export SESSION_SUPERVISOR_CAPSULE_PATH="$capsule_path"
}

# These hooks are called by the existing launcher process loop. The watcher
# may prepare a handoff, but never owns lease renewal/release or process exit.

# Best-effort, privacy-safe status; callers retain their original failure code.
# Roots/interpreter have already been resolved by the launcher. Never create a
# channel or echo publisher diagnostics into a public status body.
session_supervisor_publish_start_failure() {
  local stream="$1" generation="$2" reason="$3"
  local helper_root="${LC_DURABLE_HELPER_ROOT:-${state_root:-}}"
  local sender="${SESSION_HANDOFF_AGENT:-${LC_DRIVER_HANDOFF:-${LC_PROVIDER:-}}}"
  [[ "$stream" =~ ^epic:[0-9]+$ && "$generation" =~ ^[0-9]+$ ]] || return 0
  case "$reason" in wake-file-missing|watcher-failed|scope-start-failed) ;; *) return 0 ;; esac
  local py
  [ -n "$helper_root" ] && [ -n "$sender" ] || return 0
  # The one interpreter rule (R66): inside a launcher, over the helper root it validated.
  if [ -n "${LC_DURABLE_HELPER_ROOT:-}" ] && declare -F launcher_project_python >/dev/null; then
    py="$(launcher_project_python 2>/dev/null)" || return 0
  else
    py="$(project_interpreter_resolve "$helper_root" 2>/dev/null)" || return 0
  fi
  # Use Python for JSON encoding and a numeric generation, not shell escaping.
  "$py" -I -c \
    'import json,sys; print(json.dumps(dict(stream=sys.argv[1], generation=int(sys.argv[2]), reason=sys.argv[3])))' \
    "$stream" "$generation" "$reason" 2>/dev/null | \
    project_python_run "$py" -m "$SESSION_SUPERVISOR_PACKAGE.fleet_comms" channel publish cto - \
      --sender "$sender" --kind status --idempotency-key "$stream-$generation-$reason" \
      >/dev/null 2>&1 || true
}

session_supervisor_cto_log() {
  timeout --signal=KILL 1s logger -t lu-driver "$1" </dev/null >/dev/null 2>&1 || true
}

# Keep stderr separate from both the provider terminal and the anonymous wake.
# Only a typed diagnostic may reach the journal, never provider text or argv.
session_supervisor_cto_watch_log() {
  local line
  while IFS= read -r line; do
    if [[ "$line" =~ ^inbox\ watcher:\ (CTO_[A-Z_]+|cto-codex-[a-z-]+|codex_account_[a-z_]+)($|[[:space:]]) ]]; then
      session_supervisor_cto_log "${BASH_REMATCH[1]}"
    elif [[ "$line" == "LEASE LOST "* ]]; then
      session_supervisor_cto_log CTO_ROLLOVER_LEASE_LOST
    elif [[ "$line" == "inbox watcher: Monitor API unreachable"* ]]; then
      session_supervisor_cto_log CTO_ROLLOVER_MONITOR_UNAVAILABLE
    fi
  done
}

# shellcheck disable=SC2034 # Failure reason consumed by launcher_core.sh.
session_supervisor_start_inbox_watch() {
  local watcher bridge_dir
  LC_SUPERVISORY_DELIVERY=""
  LC_SUPERVISORY_FAILURE_REASON="watcher-failed"
  # One substitution per command. This runs while the driver INT/TERM/HUP traps
  # are installed; a nested $(...) lets bash abort the trap ("unexpected EOF
  # while looking for matching ')'") and exit 2 before the signal is forwarded
  # (#8556).
  bridge_dir="$(dirname "${BASH_SOURCE[0]}")"
  bridge_dir="$(cd "$bridge_dir/../ai_agent_bridge" && pwd)" || return 1
  watcher="$bridge_dir/inbox_watch.sh"
  [ -x "$watcher" ] || return 1
  LC_SUPERVISORY_WAKE_FILE="$(mktemp)" || return 1
  # Separate open descriptions keep the launcher's read offset at zero. Only
  # the launcher unlinks; lifetime then follows these descriptors, not a name
  # that a sibling/sweep or changed namespace can remove or replace (#10071).
  # Reopen the retained inode for writing, so an unlink between descriptor
  # opens cannot make the watcher write a different file from the reader.
  if ! { exec 216<"$LC_SUPERVISORY_WAKE_FILE" 217>"/proc/self/fd/216"; }; then
    LC_SUPERVISORY_FAILURE_REASON=wake-file-missing
    rm -f "$LC_SUPERVISORY_WAKE_FILE"
    session_supervisor_stop_inbox_watch
    return 1
  fi
  rm -f "$LC_SUPERVISORY_WAKE_FILE"
  # Read by the launcher_core.sh process wait loop.
  # shellcheck disable=SC2034
  LC_SUPERVISORY_EVENT=0
  LC_SUPERVISORY_DELIVERY=""
  trap 'LC_SUPERVISORY_EVENT=1' USR1
  (
    trap - EXIT INT TERM HUP USR1
    # The watcher checks the same harness CLI before claiming a restart. These
    # values come from the initial provider argv, never from the wake body.
    export LC_DRIVER_PROVIDER_COMMAND LC_DRIVER_PROVIDER_EXECUTABLE LC_DRIVER_CHILD_PID
    export LC_ROOT LC_PROVIDER LC_MODE LC_DURABLE_HELPER_ROOT
    export LC_SUPERVISORY_ENTRYPOINT="$0"
    # Carry raw argv on a separate unlinked inode, like the wake above. JSON in
    # an environment string can exceed exec's per-string limit or reject bytes.
    # Capture failure refuses restart in preflight; it must not kill the watcher
    # and cause the launcher to stop a live provider.
    unset LC_SUPERVISORY_ORIGINAL_ARGS_FD
    exec 214>&- 215<&- 219>&-
    if [ "${LC_CODEX_CTO:-0}" = 1 ]; then
      # The Codex wrapper has only a subscription label and role filename.
      # Replay verification runs before the watcher spends the wake attempt.
      export LC_CTO_ACCOUNT LC_CTO_ROLE_FILE LC_CTO_REPLAY_SIGNATURE
    fi
    if [ "${0##*/}" = start-claude-cto.sh ]; then
      local capture_python
      if capture_python="$(launcher_project_python 2>/dev/null)"; then
        # Use the existing scratch owner only while creating the anonymous
        # capture. Exec preserves the watcher's PID and notification parent;
        # the private argv stream avoids exec's per-string environment limit.
        exec 214< <(
          if [ "${#LC_DRIVER_ORIGINAL_ARGS[@]}" -gt 0 ]; then
            printf '%s\0' "${LC_DRIVER_ORIGINAL_ARGS[@]}"
          fi
        )
        exec 216<&-
        project_python_command "$capture_python"
        exec "${PROJECT_PYTHON_COMMAND[@]}" -c '
import os
import sys
scratch = None
try:
    with os.fdopen(214, "rb") as original:
        raw = original.read()
    try:
        os.waitpid(int(sys.argv[4]), 0)
    except ChildProcessError:
        pass  # Bash already reaped the producer before exec.
    # Bash may reap printf before exec. Check the complete stream itself:
    # every original argument has one NUL, including an empty argument.
    if raw.count(b"\0") != int(sys.argv[3]) or (raw and not raw.endswith(b"\0")):
        raise ValueError("argument stream incomplete")
    import importlib
    import tempfile
    allocate = importlib.import_module(sys.argv[5]).allocate
    scratch = allocate("cto-argument-capture")
    try:
        with tempfile.TemporaryFile(dir=scratch.payload_dir) as capture:
            capture.write(raw)
            capture.flush()
            reader = os.open(f"/proc/self/fd/{capture.fileno()}", os.O_RDONLY)
        try:
            os.dup2(reader, 215, inheritable=True)
        finally:
            if reader != 215:
                os.close(reader)
    finally:
        scratch.remove()
        scratch = None
    os.environ["LC_SUPERVISORY_ORIGINAL_ARGS_FD"] = "215"
except Exception as exc:
    # Capture/setup refusal leaves the watcher alive to refuse before claim.
    print(f"inbox watcher: argument capture failed ({type(exc).__name__}); restart retained for retry", file=sys.stderr, flush=True)
    if scratch is not None:
        scratch.preserve()
    try:
        os.close(215)
    except OSError:
        pass
os.execv(sys.argv[1], [sys.argv[1], sys.argv[2], "--live-supervisory", "--notify-parent"])
' "$watcher" "${LC_DRIVER_HANDOFF:-$LC_PROVIDER}" "${#LC_DRIVER_ORIGINAL_ARGS[@]}" "$!" \
          "$SESSION_SUPERVISOR_PACKAGE.common.task_scratch"
      fi
    fi
    exec 216<&-
    exec "$watcher" "${LC_DRIVER_HANDOFF:-$LC_PROVIDER}" --live-supervisory --notify-parent
  ) >&217 217>&- &
  LC_SUPERVISORY_WATCH_PID=$!
  exec 217>&-
  LC_SUPERVISORY_FAILURE_REASON=""
}

# shellcheck disable=SC2034 # Failure reason consumed by launcher_core.sh.
session_supervisor_read_wake() {
  local watcher_rc=0
  LC_SUPERVISORY_DELIVERY=""
  LC_SUPERVISORY_FAILURE_REASON=""
  wait "$LC_SUPERVISORY_WATCH_PID" || watcher_rc=$?
  LC_SUPERVISORY_WATCH_PID=""
  if [ "$watcher_rc" -eq 76 ]; then
    if [ "${SESSION_SEAT:-}" = cto ]; then
      session_supervisor_cto_log CTO_ROLLOVER_MONITOR_UNAVAILABLE
    else
      echo "supervisory inbox watcher: waiting for Monitor API to recover; restarting watcher" >&2
    fi
    session_supervisor_stop_inbox_watch
    session_supervisor_start_inbox_watch || return 1
    return 76
  fi
  if [ "$watcher_rc" -ne 75 ]; then
    LC_SUPERVISORY_FAILURE_REASON="watcher-failed"
    if [ "${SESSION_SEAT:-}" = cto ]; then
      session_supervisor_cto_log CTO_ROLLOVER_WATCH_UNAVAILABLE
    else
      echo "Error: supervisory inbox watcher failed; stopping this driver closed." >&2
    fi
    return 1
  fi
  if ! { IFS= read -r LC_SUPERVISORY_DELIVERY <&216; } 2>/dev/null \
      || [ -z "$LC_SUPERVISORY_DELIVERY" ]; then
    LC_SUPERVISORY_DELIVERY=""
    LC_SUPERVISORY_FAILURE_REASON=wake-file-missing
    if [ "${SESSION_SEAT:-}" = cto ]; then session_supervisor_cto_log CTO_ROLLOVER_WAKE_MISSING; fi
    return 1
  fi
}

session_supervisor_stop_inbox_watch() {
  local attempt
  if [ -n "${LC_SUPERVISORY_WATCH_PID:-}" ]; then
    kill "$LC_SUPERVISORY_WATCH_PID" 2>/dev/null || true
    # A provider can exit while the watcher is still crossing its exec boundary.
    # Bound cleanup even if that startup race loses the initial TERM.
    for ((attempt=0; attempt<20; attempt++)); do
      kill -0 "$LC_SUPERVISORY_WATCH_PID" 2>/dev/null || break
      sleep 0.05
    done
    if kill -0 "$LC_SUPERVISORY_WATCH_PID" 2>/dev/null; then
      kill -KILL "$LC_SUPERVISORY_WATCH_PID" 2>/dev/null || true
    fi
    wait "$LC_SUPERVISORY_WATCH_PID" 2>/dev/null || true
    LC_SUPERVISORY_WATCH_PID=""
  fi
  trap - USR1
  exec 216<&- 217>&-
  # The name was unlinked at creation. Never delete a replacement at that name.
  LC_SUPERVISORY_WAKE_FILE=""
}

# Resolve before stopping the predecessor. Keep the original harness executable
# (e.g. claude for Codex's Claude-Code harness), not the provider label (#10096).
session_supervisor_cto_wrapper_signature() {
  local py
  py="$(launcher_project_python 2>/dev/null)" || return 3
  # Private launch values travel on stdin, never in helper argv or diagnostics.
  project_python_command "$py"
  printf '%s\0' "${LC_DRIVER_ORIGINAL_ARGS[@]}" | "${PROJECT_PYTHON_COMMAND[@]}" -c '
import importlib
import sys
from pathlib import Path
supervisor = importlib.import_module(sys.argv[4])
try:
    args = sys.stdin.buffer.read().decode().split("\0")[:-1]
    print(supervisor.cto_wrapper_signature(Path(sys.argv[2]), Path(sys.argv[1]), Path(sys.argv[3]), args))
except (supervisor.SupervisorError, UnicodeError):
    sys.exit(3)
' "$LC_ROOT" "$LC_CTO_SUCCESSOR_WRAPPER" "$0" "$SESSION_SUPERVISOR_PACKAGE.session_supervisor" 2>/dev/null
}

session_supervisor_codex_cto_signature() {
  project_python_run "$LU_PYTHON" -c '
import sys
from pathlib import Path
from lu_machinery.session_supervisor import SupervisorError, codex_cto_wrapper_signature

try:
    print(codex_cto_wrapper_signature(Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[4:], Path(sys.argv[3])))
except SupervisorError:
    raise SystemExit(3)
' "$LC_SESSION_ROOT" "$0" "$CODEX_HOME" "${LC_DRIVER_ORIGINAL_ARGS[@]}"
}

session_supervisor_codex_cto_match_replay() {
  local signature
  if [ -z "${LC_CTO_REPLAY_SIGNATURE:-}" ] \
    || ! signature="$(session_supervisor_codex_cto_signature)" \
    || [ "$signature" != "$LC_CTO_REPLAY_SIGNATURE" ]; then
    printf '%s\n' 'CTO_CODEX_REPLAY_REFUSED: package launch intent changed.' >&2
    return 3
  fi
}

session_supervisor_codex_cto_verify_replay() {
  session_supervisor_codex_cto_match_replay \
    && launcher_codex_cto_workspace_check \
    && launcher_codex_cto_verify_native
}

session_supervisor_cto_stop_refused() {
  local reason=$1
  if [[ "$LC_SUPERVISORY_DELIVERY" =~ ^cto-handoff:(authority-delivery_[a-f0-9]{32}):([1-9][0-9]*): ]]; then
    local did=${BASH_REMATCH[1]} fence=${BASH_REMATCH[2]}
    session_supervisor_cto_log "$reason delivery_id=$did fence=$fence"
    if [ -n "${SESSION_STREAM_SESSION_ID:-}" ] && [ -n "${LU_PYTHON:-}" ]; then
      project_python_command "$LU_PYTHON"
      timeout -k 1s 5s "${PROJECT_PYTHON_COMMAND[@]}" -c '
import sys
from lu_machinery.fleet_comms.authority import AuthorityService
with AuthorityService() as service:
    delivery = service.get_delivery(sys.argv[1])
    if delivery.lease_owner != "supervisor:" + sys.argv[3] or delivery.fence_token != int(sys.argv[2]):
        sys.exit(3)
    if service.cto_binding(delivery.delivery_id) and service.cto_consumed(delivery.delivery_id):
        service.hold_cto_ready(delivery.delivery_id, "shutdown")
' "$did" "$fence" "$SESSION_STREAM_SESSION_ID" </dev/null >/dev/null 2>&1 || session_supervisor_cto_log CTO_ROLLOVER_ALERT_UNAVAILABLE
    fi
  else
    session_supervisor_cto_log "$reason"
  fi
}

session_supervisor_cto_handoff() {
  # Only the verified, freshly exited child watcher has the write end.
  # It checked the envelope, pause, lock and provider before signaling.
  local stamp child now reason
  local wrapper="${0##*/}:$LC_PROVIDER"
  if [ "${SESSION_SEAT:-}" != cto ] || [ "${LC_MODE:-}" != driver ] \
      || [[ "$wrapper" != start-claude-cto.sh:claude && "$wrapper" != start-codex-cto.sh:codex ]]; then
    reason=CTO_ROLLOVER_LAUNCHER_MISMATCH
  elif ! [[ "$LC_SUPERVISORY_DELIVERY" =~ ^(cto-handoff:authority-delivery_[a-f0-9]{32}:[1-9][0-9]*:[a-f0-9]{64}):([0-9]+):([1-9][0-9]{18})$ ]]; then
    reason=CTO_ROLLOVER_WAKE_MALFORMED
  else
    child=${BASH_REMATCH[2]} stamp=${BASH_REMATCH[3]}
    LC_SUPERVISORY_DELIVERY=${BASH_REMATCH[1]}
    if [ "$child" != "$LC_DRIVER_CHILD_PID" ] || ! kill -0 "$child" 2>/dev/null; then
      reason=CTO_ROLLOVER_PROVIDER_MISMATCH
    elif [ ! -e "/proc/$$/fd/219" ]; then
      reason=CTO_ROLLOVER_WAITER_MISSING
    elif ! now="$(date +%s%N 2>/dev/null)" || ! [[ "$now" =~ ^[1-9][0-9]{18}$ ]]; then
      reason=CTO_ROLLOVER_CLOCK_UNAVAILABLE
    elif (( now < stamp || now - stamp >= 1000000000 )); then
      reason=CTO_ROLLOVER_WAKE_EXPIRED
    else
      return 0
    fi
  fi
  session_supervisor_cto_stop_refused "$reason"
  return 3
}

session_supervisor_preflight_successor() {
  if [[ "${LC_SUPERVISORY_DELIVERY:-}" == cto-handoff:* ]]; then
    session_supervisor_cto_handoff
    return $?
  fi
  if [ "${0##*/}" = start-claude-cto.sh ]; then
    LC_CTO_SUCCESSOR_WRAPPER="$HOME/.local/bin/lu-start-cto"
    LC_CTO_SUCCESSOR_SIGNATURE=""
    if [ "${LC_PROVIDER:-}" != claude ] || [ "${LC_MODE:-}" != driver ] \
        || [ ! -f "$LC_CTO_SUCCESSOR_WRAPPER" ] || [ ! -x "$LC_CTO_SUCCESSOR_WRAPPER" ] \
        || ! LC_CTO_SUCCESSOR_SIGNATURE="$(session_supervisor_cto_wrapper_signature)"; then
      echo 'Error: cto-wrapper-unsupported: executable wrapper and source-equivalent intent required. Predecessor retained.' >&2
      return 3
    fi
  fi
  if [ "${LC_CODEX_CTO:-0}" = 1 ]; then
    session_supervisor_codex_cto_verify_replay || return 3
  elif [ "$0" = "$SESSION_SUPERVISOR_PACKAGE_DIR/start-codex-cto.sh" ]; then
    # The watcher's independent preflight sees the captured wrapper arguments,
    # without the parent shell's route functions or private role content.
    local LC_DRIVER_ORIGINAL_ARGS=(--account "${LC_CTO_ACCOUNT:-}" --role-file "${LC_CTO_ROLE_FILE:-}")
    session_supervisor_codex_cto_match_replay || return 3
  fi
  local binary="${LC_DRIVER_PROVIDER_COMMAND:-}" candidate directory
  candidate="${LC_DRIVER_PROVIDER_EXECUTABLE:-}"
  if [ ! -f "$candidate" ] || [ ! -x "$candidate" ]; then
    candidate="$(type -P -- "$binary")" || candidate=""
  fi
  if [ ! -f "$candidate" ] || [ ! -x "$candidate" ]; then
    candidate="${HOME}/.local/bin/$binary"
  fi
  if [ -z "$binary" ] || [ ! -f "$candidate" ] || [ ! -x "$candidate" ]; then
    echo "Error: provider-cli-unavailable: successor CLI '${binary:-unknown}' is not executable; restore it in PATH or ~/.local/bin and retry the supervisory wake. Predecessor retained." >&2
    return 3
  fi
  directory="$(cd -- "$(dirname -- "$candidate")" && pwd)" || return 3
  # The public successor entrypoint and adapter still resolve the CLI by name.
  # Carry the validated directory across exec, including paths with spaces.
  export PATH="$directory${PATH:+:$PATH}"
}

session_supervisor_stop_provider_for_wake() {
  local attempt
  kill -TERM "$LC_DRIVER_CHILD_PID" 2>/dev/null || true
  # Preparation is already durable. Give the provider a bounded clean exit;
  # never release its lease while its launcher-owned process is still alive.
  for ((attempt=0; attempt<100; attempt++)); do
    kill -0 "$LC_DRIVER_CHILD_PID" 2>/dev/null || break
    sleep 0.1
  done
  if kill -0 "$LC_DRIVER_CHILD_PID" 2>/dev/null; then
    kill -KILL "$LC_DRIVER_CHILD_PID" 2>/dev/null || true
  fi
  wait "$LC_DRIVER_CHILD_PID" 2>/dev/null || true
}

session_supervisor_exec_successor() {
  [ "${LC_DRIVER_LEASE_CLOSED:-0}" = 1 ] || return 1
  [ -n "${LC_SUPERVISORY_DELIVERY:-}" ] || return 1
  if [ "${0##*/}" = start-claude-cto.sh ]; then
    local signature
    [ -n "${LC_CTO_SUCCESSOR_SIGNATURE:-}" ] || return 3
    [ -f "$LC_CTO_SUCCESSOR_WRAPPER" ] && [ -x "$LC_CTO_SUCCESSOR_WRAPPER" ] || return 3
    signature="$(session_supervisor_cto_wrapper_signature)" || return 3
    [ "$signature" = "$LC_CTO_SUCCESSOR_SIGNATURE" ] || return 3
  fi
  if [ "${LC_CODEX_CTO:-0}" = 1 ]; then
    session_supervisor_codex_cto_verify_replay || return 3
  fi
  export SESSION_SUPERVISOR_WAKE_DELIVERY="$LC_SUPERVISORY_DELIVERY"
  export SESSION_SUPERVISOR_WAKE_STREAM="$SESSION_STREAM_ID"
  export LC_SUPERVISORY_PREDECESSOR_GENERATION="${SESSION_STREAM_GENERATION:-}"
  local name
  for name in ${!SESSION_STREAM_@}; do
    unset "$name"
  done
  # Claude CTO regenerates its source-proven argv through the selection wrapper.
  # Omit a|b so the wrapper retains ownership of its saved-selection policy.
  if [ "${0##*/}" = start-claude-cto.sh ]; then
    exec "$LC_CTO_SUCCESSOR_WRAPPER" --here
  fi
  if [ "${LC_CODEX_CTO:-0}" = 1 ]; then
    export LC_CTO_EXPECTED_REPLAY_SIGNATURE="$LC_CTO_REPLAY_SIGNATURE"
    exec "$0" "${LC_DRIVER_ORIGINAL_ARGS[@]}"
  fi
  # Other seats replay original argv without the one-shot --force, then make
  # a fresh Monitor TTL/CAS claim through their existing entrypoint: a product
  # wrapper from the product checkout, a lane wrapper from this machinery
  # package directory (site-packages for an installed release).
  local entrypoint="$LC_ROOT/start-${LC_PROVIDER}-driver.sh"
  case "${0##*/}" in
    start-codex-cto.sh) entrypoint="$LC_ROOT/${0##*/}" ;;
    # A lane wrapper adds its fixed lane and instruction to the caller argv (#12553).
    start-kube-dojo-driver.sh) entrypoint="$SESSION_SUPERVISOR_PACKAGE_DIR/${0##*/}" ;;
  esac
  exec "$entrypoint" "${LC_DRIVER_ORIGINAL_ARGS[@]}"
}
