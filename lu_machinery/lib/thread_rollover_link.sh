#!/usr/bin/env bash
# Bootstrap Codex checkouts without copying provider history or the .agent tree.

# The machinery package's directory name in checkout paths, from this file's
# unresolved location (design-v1 amendment 1).
_thread_rollover_lib_dir="$(CDPATH='' cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)" || _thread_rollover_lib_dir=''
THREAD_ROLLOVER_PACKAGE="${_thread_rollover_lib_dir%/*}"
THREAD_ROLLOVER_PACKAGE="${THREAD_ROLLOVER_PACKAGE##*/}"
# The tree that holds this file supplies the rollover code through the shared
# module bootstrap; the project only supplies the interpreter and the state
# (#100 R63, R68).
# shellcheck source=scripts/lib/project_interpreter.sh
[ -z "$_thread_rollover_lib_dir" ] || source "$_thread_rollover_lib_dir/project_interpreter.sh"
unset _thread_rollover_lib_dir

ensure_thread_rollover_link() {
  local canonical_root="$1"
  local worktree_root="$2"
  local source="$canonical_root/.agent/thread-rollovers"
  local target="$worktree_root/.agent/thread-rollovers"

  if [ "$canonical_root" = "$worktree_root" ]; then
    mkdir -p "$source"
    return 0
  fi

  mkdir -p "$source" "$worktree_root/.agent"
  if [ -L "$target" ]; then
    if [ "$(readlink "$target")" != "$source" ]; then
      printf 'Error: rollover symlink at %s points somewhere other than %s.\n' "$target" "$source" >&2
      return 1
    fi
    return 0
  fi
  if [ -e "$target" ]; then
    printf 'Error: real or broken rollover path at %s blocks canonical state sharing.\n' "$target" >&2
    return 1
  fi
  ln -s "$source" "$target"
}

ensure_codex_venv_link() {
  local canonical_root="$1"
  local worktree_root="$2"
  local source="$canonical_root/.venv"
  local target="$worktree_root/.venv"

  if [ "$canonical_root" = "$worktree_root" ]; then
    return 0
  fi
  if [ -L "$target" ]; then
    if [ "$(readlink "$target")" != "$source" ]; then
      printf 'Error: virtualenv symlink at %s points somewhere other than %s.\n' "$target" "$source" >&2
      return 1
    fi
    return 0
  fi
  if [ -e "$target" ]; then
    return 0
  fi
  if [ ! -d "$source" ]; then
    printf 'Error: canonical virtualenv not found at %s.\n' "$source" >&2
    return 1
  fi
  ln -s "$source" "$target"
}

clear_codex_launcher_rollover_env() {
  unset CODEX_LAUNCHER_ROLLOVER_AGENT
  unset CODEX_LAUNCHER_ROLLOVER_LINEAGE_ID
  unset CODEX_LAUNCHER_ROLLOVER_ID
  unset CTO_LAUNCHER_ROLLOVER_RECEIPT
}

verify_cto_start_receipt() {
  local expected="${CTO_START_EXPECTED_RECEIPT:-}"
  local exp_rev="${CTO_START_EXPECTED_REVISION:-${CTO_DESIGNATION_REVISION:-}}"
  local exp_dig="${CTO_START_EXPECTED_DIGEST:-${CTO_DESIGNATION_DIGEST:-}}"
  local exp_role="${CTO_START_EXPECTED_ROLE_SHA256:-${CTO_DESIGNATION_ROLE_SHA256:-}}"
  unset CTO_START_EXPECTED_RECEIPT
  unset CTO_START_EXPECTED_REVISION CTO_START_EXPECTED_DIGEST CTO_START_EXPECTED_ROLE_SHA256
  if [ -n "$expected" ] && [ "$expected" != "${CTO_LAUNCHER_ROLLOVER_RECEIPT:-none}" ]; then
    printf '%s\n' 'CTO_ROLLOVER_RECEIPT_MISMATCH: the admitted target changed before lease claim.' >&2
    return 1
  fi
  if [ -n "$exp_rev" ] || [ -n "$exp_dig" ] || [ -n "$exp_role" ]; then
    local py
    if [ -n "${LC_DURABLE_HELPER_ROOT:-}" ] && declare -F launcher_project_python >/dev/null; then
      py="$(launcher_project_python 2>/dev/null)" || py=""
    else
      py="${LU_PYTHON:-${LEARN_UKRAINIAN_PYTHON:-}}"
    fi
    if [ ! -x "$py" ]; then
      printf '%s\n' 'CTO_DESIGNATION_RESOLVER_UNAVAILABLE: cannot re-verify designation before lease claim.' >&2
      return 1
    fi
    local -a verify_args=(-m "$PROJECT_PACKAGE.session_supervisor" resolve-cto-designation --format tsv)
    if [ -n "${LC_PROVIDER:-}" ]; then verify_args+=(--provider "$LC_PROVIDER"); fi
    if [ -n "${LC_ROOT:-}" ]; then verify_args+=(--workspace "$LC_ROOT"); fi
    if [ -n "$exp_rev" ]; then verify_args+=(--expected-revision "$exp_rev"); fi
    if [ -n "$exp_dig" ]; then verify_args+=(--expected-digest "$exp_dig"); fi
    if [ -n "$exp_role" ]; then verify_args+=(--expected-role-sha256 "$exp_role"); fi
    project_python_command "$py"
    if ! "${PROJECT_PYTHON_COMMAND[@]}" "${verify_args[@]}" >/dev/null; then
      printf '%s\n' 'CTO_DESIGNATION_DRIFT_BEFORE_CLAIM: the admitted designation or role changed before lease claim.' >&2
      return 1
    fi
  fi
}

# resolve_codex_pending_rollover <project-dir> <handoff-agent> [<stream-id> [<cto-provider>]]
# The stream defaults to SESSION_STREAM_ID. The launcher's pre-lease call runs
# before the lease exports that variable, so it passes the stream explicitly.
resolve_codex_pending_rollover() {
  local project_dir="$1"
  local handoff_agent="$2"
  local stream_id="${3-${SESSION_STREAM_ID:-}}"
  local cto_provider="${4:-}"
  local cto_args=()
  if [ -n "$cto_provider" ]; then
    cto_args=(--cto-target "$cto_provider")
    if [ -n "${CTO_DESIGNATION_REVISION:-}" ]; then
      cto_args+=(--cto-designation-revision "$CTO_DESIGNATION_REVISION")
    fi
    if [ -n "${CTO_DESIGNATION_DIGEST:-}" ]; then
      cto_args+=(--cto-designation-digest "$CTO_DESIGNATION_DIGEST")
    fi
  fi
  # The one project interpreter (R66): never a worktree .venv; inside a launcher,
  # over the helper root it validated. Unresolved, the executable check below
  # fails open as before.
  local python_bin
  if [ -n "${LC_DURABLE_HELPER_ROOT:-}" ] && declare -F launcher_project_python >/dev/null; then
    python_bin="$(launcher_project_python 2>/dev/null)" || python_bin=""
  else
    python_bin="$(project_interpreter_resolve "$project_dir" 2>/dev/null)" || python_bin=""
  fi
  local handoff_script="$PROJECT_CODE_ROOT/$PROJECT_PACKAGE/orchestration/thread_handoff.py"
  # Every Python child starts with -I, so the caller's PYTHONPATH and cwd stay
  # off its import path; thread_handoff runs through the shared module bootstrap
  # (project_interpreter.sh), so the code root never goes on sys.path either.
  local detect_output=""
  local detect_rc=0
  local parsed=""
  local status=""
  local packet_agent=""
  local lineage_id=""
  local rollover_id=""
  local native_title_supported=""
  local title_state=""
  local replacement_task_id=""
  local leftovers=""
  local runner=()
  local parser_runner=()

  if [ -n "${THREAD_ROLLOVER_COMMAND_RUNNER:-}" ]; then
    runner=(
      "$python_bin" -I "$THREAD_ROLLOVER_COMMAND_RUNNER"
      --timeout "${THREAD_ROLLOVER_COMMAND_TIMEOUT_SECONDS:-3}" --
    )
    parser_runner=("${runner[@]}")
  fi

  clear_codex_launcher_rollover_env

  if [ ! -x "$python_bin" ] || [ ! -f "$handoff_script" ]; then
    printf 'Error: Codex rollover preflight is unavailable under %s.\n' "$project_dir" >&2
    return 1
  fi

  project_python_command "$python_bin"
  detect_output="$(
    ${runner[@]+"${runner[@]}"} "${PROJECT_PYTHON_COMMAND[@]}" \
      -m "$PROJECT_PACKAGE.orchestration.thread_handoff" --repo-root "$project_dir" \
      detect --agent "$handoff_agent" --stream "$stream_id" --format json \
      ${cto_args[@]+"${cto_args[@]}"} 2>&1
  )" || detect_rc=$?
  if [ "$detect_rc" -ne 0 ]; then
    printf 'Error: Codex rollover preflight refused launch for %s.\n' "$handoff_agent" >&2
    printf '%s\n' "$detect_output" >&2
    return 1
  fi

  # ${arr[@]+...} guard: expanding an EMPTY array with "${arr[@]}" trips
  # `set -u` on bash 3.2 (macOS /bin/bash) even though bash 4.4+ tolerates it —
  # this line aborted every local run of the thread-restart e2e suite while CI
  # (bash 5) stayed green.
  if ! parsed="$(
    printf '%s' "$detect_output" | ${parser_runner[@]+"${parser_runner[@]}"} "$python_bin" -I -c '
import json
import re
import sys

payload = json.load(sys.stdin)
if sys.argv[1] and payload.get("registry_errors"):
    raise SystemExit("CTO_ROLLOVER_REGISTRY_UNVERIFIED")
# Packets detect left alone are reported on a second line; nothing deletes them.
reasons = {
    "skipped_stale": "older than the lane handoff",
    "skipped_foreign": "other stream",
    "skipped_fallback": "bare provider namespace",
    "skipped_superseded": "superseded",
    "excluded_terminal": "terminal",
}
counts = [
    f"{len(payload[key])} {label}"
    for key, label in reasons.items()
    if isinstance(payload.get(key), list) and payload[key]
]
leftovers = ", ".join(counts)
status = payload.get("status")
if status == "none":
    print("none")
    print(leftovers)
    raise SystemExit(0)
if status not in {"pending_start", "resumed", "directed"}:
    raise SystemExit(f"unexpected rollover status: {status!r}")

fields = {
    "packet_agent": payload.get("packet_agent"),
    "lineage_id": payload.get("lineage_id"),
    "rollover_id": payload.get("rollover_id"),
}
for name, value in fields.items():
    if not isinstance(value, str) or not value or any(char in value for char in "\t\r\n"):
        raise SystemExit(f"invalid {name} in rollover preflight")

if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", fields["packet_agent"]):
    raise SystemExit("invalid packet_agent in rollover preflight")
if not re.fullmatch(r"lineage-[a-z0-9][a-z0-9-]{0,63}", fields["lineage_id"]):
    raise SystemExit("invalid lineage_id in rollover preflight")
if not re.fullmatch(r"rollover-[a-z0-9][a-z0-9-]{0,63}", fields["rollover_id"]):
    raise SystemExit("invalid rollover_id in rollover preflight")

if status == "directed":
    receipt = payload.get("cto_receipt")
    if not isinstance(receipt, str) or not re.fullmatch(r"[a-f0-9]{64}", receipt):
        raise SystemExit("invalid CTO rollover receipt")
    print("\t".join((status, fields["packet_agent"], fields["lineage_id"], fields["rollover_id"], "false", receipt)))
    raise SystemExit(0)

transition = payload.get("title_transition")
identity = payload.get("identity")
if not isinstance(transition, dict) or not isinstance(identity, dict):
    raise SystemExit("rollover preflight is missing task identity state")
native = transition.get("native_title_supported")
if not isinstance(native, bool):
    raise SystemExit("rollover preflight has invalid native-title capability")
title_state = transition.get("state")
if not isinstance(title_state, str) or any(char in title_state for char in "\t\r\n"):
    raise SystemExit("rollover preflight has invalid title state")
replacement = identity.get("replacement_task_id")
if replacement is not None and (
    not isinstance(replacement, str) or any(char in replacement for char in "\t\r\n")
):
    raise SystemExit("rollover preflight has invalid replacement task ID")

print(
    "\t".join(
        [
            status,
            fields["packet_agent"],
            fields["lineage_id"],
            fields["rollover_id"],
            "true" if native else "false",
            title_state,
            replacement or "",
        ]
    )
)
print(leftovers)
' "$cto_provider"
  )"; then
    printf 'Error: Codex rollover preflight returned malformed state.\n' >&2
    printf '%s\n' "$detect_output" >&2
    return 1
  fi

  {
    IFS=$'\t' read -r status packet_agent lineage_id rollover_id \
      native_title_supported title_state replacement_task_id
    IFS= read -r leftovers || true
  } <<< "$parsed"
  if [ -n "$leftovers" ]; then
    printf 'Rollover preflight: left unchanged (never deleted): %s.\n' "$leftovers"
  fi
  if [ "$status" = "none" ]; then
    printf 'Rollover preflight: no pending packet for %s; starting a fresh task.\n' \
      "$handoff_agent"
    return 0
  fi
  if [ "$status" = "directed" ] && [ -n "$cto_provider" ]; then
    export CTO_LAUNCHER_ROLLOVER_RECEIPT="$title_state"
    return 0
  fi
  if [ "$cto_provider" = claude ] && { [ "$status" = pending_start ] || [ "$status" = resumed ]; }; then
    # Leave existing undirected Claude packets to its established SessionStart path.
    return 0
  fi
  if [ -n "$cto_provider" ]; then
    printf '%s\n' 'CTO_ROLLOVER_UNDIRECTED_PACKET' >&2
    return 1
  fi
  if [ "$status" = "resumed" ]; then
    printf 'Error: rollover %s is already resumed; refusing to reuse it for a new Codex task.\n' \
      "$rollover_id" >&2
    return 1
  fi
  if [ "$native_title_supported" != "false" ]; then
    printf 'Error: rollover %s requires its native app adapter; Codex CLI will not bind it.\n' \
      "$rollover_id" >&2
    return 1
  fi
  if [ "$title_state" != "awaiting_replacement_binding" ] \
    || [ -n "$replacement_task_id" ]; then
    printf 'Error: rollover %s is not a fresh unbound CLI packet; refusing launch.\n' \
      "$rollover_id" >&2
    return 1
  fi

  export CODEX_LAUNCHER_ROLLOVER_AGENT="$packet_agent"
  export CODEX_LAUNCHER_ROLLOVER_LINEAGE_ID="$lineage_id"
  export CODEX_LAUNCHER_ROLLOVER_ID="$rollover_id"
  printf 'Rollover preflight: exact fresh packet %s / %s.\n' \
    "$lineage_id" "$rollover_id"
}

verify_codex_pending_rollover() {
  local project_dir="$1"
  local handoff_agent="$2"
  local expected_agent="$3"
  local expected_lineage_id="$4"
  local expected_rollover_id="$5"

  if ! resolve_codex_pending_rollover "$project_dir" "$handoff_agent"; then
    return 1
  fi
  if [ "${CODEX_LAUNCHER_ROLLOVER_AGENT:-}" != "$expected_agent" ] \
    || [ "${CODEX_LAUNCHER_ROLLOVER_LINEAGE_ID:-}" != "$expected_lineage_id" ] \
    || [ "${CODEX_LAUNCHER_ROLLOVER_ID:-}" != "$expected_rollover_id" ]; then
    printf 'Error: exact Codex rollover changed between launcher preflight and SessionStart.\n' >&2
    return 1
  fi
}

bootstrap_codex_checkout() {
  local canonical_root="$1"
  local worktree_root="$2"
  local deploy_failure_policy="${3:-fail}"
  # The deploy code is this library's own tree; the checkout is only the deploy target.
  local deploy_helper="$PROJECT_CODE_ROOT/$PROJECT_PACKAGE/lib/deploy_extensions.sh"

  ensure_codex_venv_link "$canonical_root" "$worktree_root" || return 1
  ensure_thread_rollover_link "$canonical_root" "$worktree_root" || return 1

  if [ ! -f "$deploy_helper" ]; then
    printf 'Error: Codex deploy helper not found at %s.\n' "$deploy_helper" >&2
    return 1
  fi
  # shellcheck disable=SC1090
  source "$deploy_helper"
  local deploy_exit=0
  deploy_agent_extensions "$worktree_root" agents:deploy || deploy_exit=$?
  if [ "$deploy_exit" -eq 0 ]; then
    return 0
  fi

  if [ "$deploy_failure_policy" = "continue" ]; then
    echo "Continuing launch despite deploy failure (see banner above)."
    return 0
  fi
  return "$deploy_exit"
}

if [ "${BASH_SOURCE[0]}" = "$0" ]; then
  if [ "$#" -ne 2 ]; then
    echo "Usage: bash $THREAD_ROLLOVER_PACKAGE/lib/thread_rollover_link.sh <canonical-repo-root> <checkout-root>" >&2
    exit 2
  fi
  bootstrap_codex_checkout "$1" "$2"
fi
