#!/usr/bin/env bash
# Harness hook entry point for the pinned driver state (lu_machinery.driver_state).
#   driver_state_inject.sh [agy-hook|agy-stop-hook|agy-pretool-hook|claude-hook|claude-stop-hook]
# The product, shared-state anchor and interpreter come from the one hook rule,
# project_host_context (lib/project_interpreter.sh), before any directory
# change or Python start; never from this script's location. Without that
# context AGY PreInvocation reports the failure via injectSteps, tool guards
# deny and Claude SessionStart/UserPromptSubmit stops. A Stop refusal
# keeps the turn going (AGY continue, Claude block) only in a driver session;
# any other session ends the turn with the diagnostic, since a continuation
# nothing can satisfy re-enters Stop forever (#2191; the contract is in
# lu_machinery/agent_runtime/agy_hook_config.py). With the context, an
# ordinary session and a driver-hook failure keep the fail-open fallback: a
# JSON object and exit 0.
mode="${1:-agy-hook}"
case "$mode" in
  agy-hook|agy-stop-hook|agy-pretool-hook|claude-hook|claude-stop-hook) ;;
  *) mode=agy-hook ;;
esac
case "$mode" in
  agy-stop-hook|agy-pretool-hook) fallback='{"decision": "allow"}' ;;
  *) fallback='{}' ;;
esac
# The launcher exports both for a driver session (agy_hook_config.DRIVER_SESSION_ENV).
driver_session() { [ -n "${LU_DRIVER_STATE_FILE:-}" ] && [ -n "${SESSION_HANDOFF_AGENT:-}" ]; }
reason='HOOK-BOOTSTRAP-FAILED: hook context unavailable.'
case "$mode" in
  agy-stop-hook)
    if driver_session; then
      refusal='{"decision":"continue","reason":"'"$reason"'"}'
    else
      refusal='{"decision":"allow","reason":"'"$reason"'"}'
    fi ;;
  agy-hook) refusal='{"injectSteps":[{"ephemeralMessage":"'"$reason"'"}]}' ;;
  agy-pretool-hook) refusal='{"decision":"deny","reason":"'"$reason"'"}' ;;
  claude-stop-hook)
    if driver_session; then
      refusal='{"decision":"block","reason":"'"$reason"'"}'
    else
      refusal='{"systemMessage":"'"$reason"'"}'
    fi ;;
  *) refusal='{"continue":false,"stopReason":"'"$reason"'"}' ;;
esac
bootstrap_failed() {
  cat >/dev/null 2>&1
  if [ "$#" -gt 0 ]; then
      printf 'HOOK-BOOTSTRAP-FAILED: [hook_unavailable] %s\n' "$1" >&2
  fi
  printf '%s\n' "$refusal"
  exit 0
}
code=$(cd "$(dirname "$0")/../.." 2>/dev/null && pwd) || bootstrap_failed "installed hook directory is unavailable."
# shellcheck disable=SC1091
source "$code/lu_machinery/lib/project_interpreter.sh" || bootstrap_failed "installed hook code is unavailable."
project_host_context || bootstrap_failed
py="$LU_PYTHON"
# Ordinary sessions have no driver gate and need no temporary files.
if ! driver_session; then
  cat >/dev/null
  echo "$fallback"
  exit 0
fi
# Drain the hook input before any child can fail without reading it. Keep the
# original bytes in a file because shell variables cannot preserve NULs.
input_file=$(mktemp --tmpdir="$TMPDIR" agy-in.XXXXXX) || {
  printf '%s\n' 'HOOK-BOOTSTRAP-FAILED: product root, shared state, interpreter or machinery unavailable. tmp' >&2
  cat >/dev/null
  echo "$fallback"
  exit 0
}
output_file=
trap 'rm -f "$input_file"; [ -z "$output_file" ] || rm -f "$output_file"' 0
if ! cat >"$input_file"; then
  cat >/dev/null
  echo "$fallback"
  exit 0
fi
# Validate output without storing its bytes in a shell variable.
output_file=$(mktemp --tmpdir="$TMPDIR" agy-out.XXXXXX) || {
  printf '%s\n' 'HOOK-BOOTSTRAP-FAILED: product root, shared state, interpreter or machinery unavailable. tmp' >&2
  echo "$fallback"
  exit 0
}
project_python_command "$py" || { echo "$fallback"; exit 0; }
if (cd "$LU_PRODUCT_ROOT" && "${PROJECT_PYTHON_COMMAND[@]}" -m lu_machinery.driver_state "$mode" <"$input_file" >"$output_file" 2>/dev/null); then
  # A successful child must produce exactly one strict JSON object. Keep the
  # validator's output private too: a broken interpreter is not validation.
  if validation=$("$py" -I -c '
import json
import sys

def reject_constant(value):
    raise ValueError("Invalid JSON constant")

value = json.load(sys.stdin, parse_constant=reject_constant)
if not isinstance(value, dict):
    sys.exit(1)
print("valid")
' <"$output_file" 2>/dev/null) && [ "$validation" = valid ]; then
    cat "$output_file"
    exit 0
  fi
fi
printf '%s\n' "$fallback"
exit 0
