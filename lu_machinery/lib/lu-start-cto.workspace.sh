#!/usr/bin/env bash
# lu-start-cto: start the CTO from its workspace through the installed native launcher.
#
# Usage: lu-start-cto [--provider claude|codex | --recover] [a|b] [--here]
#        lu-start-cto --recover-directed DELIVERY_ID
#   --recover-directed returns 0 when a fresh terminal was requested, 2 for usage,
#   3 for a busy start lock or 4 for refusal. Confirm launch through Fleet.
#   Cold starts default to Claude. The keeper uses --recover for the last admitted provider.
#   a|b     Claude account for this start. Optional; it is also saved as the default, so
#           automatic relaunches use it too. Omitted: the saved default in CFG/claude-account.
#   --here  restart inside the current pane (a pane in session cto if that session exists);
#           without it a new tmux session "cto" is created, whose pane runs this start again
#           with --pane: --here that waits up to 30 s for the detached start to release the lock.
# Roots and the interpreter (LU_PRIMARY_REPO_ROOT, LU_STATE_ROOT, LEARN_UKRAINIAN_PYTHON, ...)
# come from the caller; the fleet repository selector comes only from SELECTOR_PROFILE.
# This is the only supported way to start the CTO seat from its workspace.
#
# Rendering (the released template; supervised rollover admits only its statements, pinned in
# lu_machinery.session_supervisor): replace each @-delimited name with one shell-quoted literal,
# no ~, $, `, or \. REPO is the CTO workspace's physical path; LAUNCHER is the installed package's
# start-claude-cto.sh by its physical path; SELECTOR_PROFILE is the deployed profile that sets
# LU_FLEET_REPO_SELECTOR_FILE; ACCOUNT_A and ACCOUNT_B are the two Claude account directories.
cto_start_codex_opt_in() {
  [ "$1" = 1 ] || { echo CTO_CODEX_OPT_IN_REQUIRED >&2; return 4; }
}

cto_start_codex_launcher() {
  [ -n "$1" ] && [[ "$2" == /* ]] && [ -x "$2" ] && [ ! -L "$2" ] \
    || { echo CTO_CODEX_LAUNCHER_UNAVAILABLE >&2; return 4; }
}

cto_start_rollover() {
  local provider=$1 start_python=${LU_PYTHON:-${LEARN_UKRAINIAN_PYTHON:-}} preflight
  shift
  [[ "$start_python" == /* ]] && [ -x "$start_python" ] \
    || { echo CTO_PROVIDER_PREFLIGHT_UNAVAILABLE >&2; return 4; }
  preflight=$(env -u SESSION_STREAM_ID timeout --foreground -k 2s 10s "$start_python" -I "$@" \
    -m lu_machinery.orchestration.thread_handoff detect --agent "$provider-epics" \
    --cto-target "$provider" --format json 2>/dev/null) || {
    # Only detect's blocked exit and exact two-field response identify a pending handoff.
    # Stream the fields so duplicate keys cannot overwrite a conflicting status.
    if [ "$?" = 2 ] && jq --stream -es '
      length == 3 and (.[0:2] | sort) == [
        [["error_code"], "CTO_ROLLOVER_WRONG_DESTINATION"], [["status"], "blocked"]
      ]' <<< "$preflight" >/dev/null 2>&1; then
      local destination=Claude
      if [ "$provider" = claude ]; then destination=Codex; fi
      printf 'CTO_ROLLOVER_WRONG_DESTINATION: A CTO handoff to %s is pending. Complete that designated handoff first.\n' "$destination" >&2
    fi
    echo CTO_PROVIDER_PREFLIGHT_REFUSED >&2
    return 4
  }
  jq -er --arg provider "$provider" '
    if .status == "directed" and (.cto_receipt | type == "string" and test("^[0-9a-f]{64}$")) then .cto_receipt
    elif .status == "none" or ($provider == "claude" and (.status == "pending_start" or .status == "resumed")) then "none"
    else error("CTO_PROVIDER_PREFLIGHT_REFUSED")
    end' <<< "$preflight" 2>/dev/null || { echo CTO_PROVIDER_PREFLIGHT_REFUSED >&2; return 4; }
}

cto_start_saved_account() {
  local account
  account=$(tr -d '[:space:]' < "$1" 2>/dev/null || true)
  if [ "$account" = b ]; then echo b; else echo a; fi
}

cto_start_claude_auth() {
  local auth
  [ -s "$2/.credentials.json" ] || { echo "refused: account $1 is not logged in" >&2; return 4; }
  # Read the whole bounded output so an early match cannot cause SIGPIPE.
  auth=$(CLAUDE_CONFIG_DIR=$2 timeout --foreground -k 2s 10s claude auth status </dev/null 2>/dev/null) || auth=""
  [[ "$auth" == *'"loggedIn": true'* ]] || { echo "refused: account $1 is not logged in" >&2; return 4; }
}

cto_start_role() {
  [ -r "$1" ] || { echo "missing $1" >&2; return 4; }
}

# The probe sources these pure checks from the package template. Only direct
# execution of the rendered file may enter the state-changing start path.
if [ "${BASH_SOURCE[0]}" != "$0" ]; then return 0; fi

set -euo pipefail
REPO=@REPO@
CFG=@CFG@
LAUNCHER=@LAUNCHER@
CODEX_LAUNCHER=@CODEX_LAUNCHER@
CODEX_ENABLED=@CODEX_ENABLED@
CODEX_ACCOUNT=@CODEX_ACCOUNT@
SELECTOR_PROFILE=@SELECTOR_PROFILE@
MODEL=@MODEL@
EFFORT=@EFFORT@
KICK=@KICK@
ROLE=$CFG/CTO-ROLE-PROMPT.txt
ACCT_FILE=$CFG/claude-account
LOCK=$CFG/start.lock
PROVIDER_FILE=$CFG/cto-provider
# This start's own path, before any cd, for the pane that runs it again.
SELF="$(CDPATH='' cd -P -- "$(dirname -- "$0")" && pwd -P)/${0##*/}"
# The selector, root and interpreter settings (lu_machinery.common.repo_root) a new pane takes
# from this caller, never from a reused tmux server's environment; an unset one is cleared.
PANE_ENV_VARS=(
  LU_FLEET_REPO_SELECTOR_FILE
  LU_PRIMARY_REPO_ROOT LEARN_UKRAINIAN_PRIMARY_REPO_ROOT
  LU_STATE_ROOT LEARN_UKRAINIAN_STATE_ROOT
  LU_PRODUCT_ROOT
  LU_PYTHON LEARN_UKRAINIAN_PYTHON
  CLAUDE_CONFIG_DIR
  CTO_START_EXPECTED_RECEIPT
  LU_REPOS_ROOT LU_PROFILE_PATH
  LU_GITHUB_SLUG LEARN_UKRAINIAN_GITHUB_SLUG
)

HERE=0
PANE=0
ACCT=""
PROVIDER=""
RECOVER=0
ORIGINAL_ARGS=("$@")
RECOVERY_ID=""
if [ "$#" = 2 ] && [ "$1" = --recover-directed ] && [ -n "$2" ]; then
  [[ "$2" =~ ^authority-delivery_[a-f0-9]{32}$ ]] || { echo CTO_PROVIDER_ARGUMENT_INVALID >&2; exit 2; }
  RECOVERY_ID=$2
  shift 2
fi
while [ "$#" -gt 0 ]; do
  case "$1" in
    --here) HERE=1 ;;
    --pane) HERE=1 PANE=1 ;;
    --provider)
      [ -z "$PROVIDER" ] && [ "$#" -ge 2 ] || { echo CTO_PROVIDER_ARGUMENT_INVALID >&2; exit 2; }
      PROVIDER=$2
      case "$PROVIDER" in claude|codex) ;; *) echo CTO_PROVIDER_ARGUMENT_INVALID >&2; exit 2 ;; esac
      shift
      ;;
    --recover)
      [ "$RECOVER" = 0 ] || { echo CTO_PROVIDER_ARGUMENT_INVALID >&2; exit 2; }
      RECOVER=1
      ;;
    a|b) ACCT=$1 ;;
    -h|--help) sed -n '2,14p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo CTO_PROVIDER_ARGUMENT_INVALID >&2; exit 2 ;;
  esac
  shift
done
if { [ "$RECOVER" = 1 ] && [ -n "$PROVIDER" ]; } \
  || { [ "$PANE" = 1 ] && [ -z "$PROVIDER" ]; }; then
  echo CTO_PROVIDER_ARGUMENT_INVALID >&2
  exit 2
fi

# A supervised in-place successor is the predecessor's scoped launcher, which
# session_supervisor_exec_successor replaces with `lu-start-cto --here` after it stopped the
# provider: it exports SESSION_SUPERVISOR_WAKE_DELIVERY, and driver_scope exported
# LU_DRIVER_SCOPE_PID as that same process. Its own ancestors (the predecessor's scope waiter
# and, for a --here start, the flock holding start.lock) keep running, so it takes no new lock
# and its ancestors are not another CTO process.
SUCCESSOR=0
if [ "$HERE" = 1 ] && [ "$PANE" = 0 ] && [ -n "${SESSION_SUPERVISOR_WAKE_DELIVERY:-}" ] && [ "${LU_DRIVER_SCOPE_PID:-}" = "$$" ]; then
  SUCCESSOR=1
fi
# Every other start holds start.lock from before the checks through launch, in the flock parent
# only (-o keeps descendants from pinning it); a --here start holds it for its whole life. The
# start re-runs itself as the flock's child, which finds its parent holding this exact lock.
LOCK_ARGV=(flock -n -E 3 -o "$LOCK")
if [ "$PANE" = 1 ]; then
  LOCK_ARGV=(flock -w 30 -E 3 -o "$LOCK")
fi
DIRECTED=0
if [ -n "${LU_DIRECTED_SIGNATURE:-}" ]; then
  # Admission and the outside waiter have independently verified the
  # existing flock. A recovery pane takes its own lock below.
  [[ "$LU_DIRECTED_SIGNATURE" =~ ^[0-9a-f]{64}$ && "$HERE" = 1 && -n "$PROVIDER" &&
     "${CTO_START_EXPECTED_RECEIPT:-}" =~ ^[0-9a-f]{64}$ ]] || exit 4
  DIRECTED=1
fi
if [ "$SUCCESSOR" = 0 ] && { [ "$DIRECTED" = 0 ] || [ "$PANE" = 1 ]; }; then
  HOLDER=()
  { mapfile -d '' -t HOLDER < "/proc/$PPID/cmdline"; } 2>/dev/null || HOLDER=()
  LOCKED=1
  for index in "${!LOCK_ARGV[@]}"; do
    [ "${HOLDER[index]-}" = "${LOCK_ARGV[index]}" ] || LOCKED=0
  done
  if [ "$LOCKED" = 0 ]; then
    exec "${LOCK_ARGV[@]}" "$0" "${ORIGINAL_ARGS[@]}"
  fi
fi

if [ "$DIRECTED" = 1 ] && [ "${LU_CTO_ADMISSION_ONLY:-}" != 1 ]; then
  # The environment selects this path but cannot prove lock continuity.
  "${LU_PYTHON:?}" -I -c '
import sys
from pathlib import Path
from lu_machinery.orchestration.cto_start_probe import _require_start_lock
_require_start_lock(Path(sys.argv[1]))
' "$LOCK" || exit 4
fi
if [ -n "$RECOVERY_ID" ]; then
  [[ "${LU_PYTHON:-}" == /* && -x "$LU_PYTHON" ]] || { echo CTO_PROVIDER_PREFLIGHT_UNAVAILABLE >&2; exit 4; }
  exec "$LU_PYTHON" -I -c '
import sys
from lu_machinery.orchestration.cto_start_probe import recover_directed_cli
sys.exit(recover_directed_cli(sys.argv[1]))
' "$RECOVERY_ID"
fi

if [ "$RECOVER" = 1 ]; then
  [ ! -L "$PROVIDER_FILE" ] && [ -f "$PROVIDER_FILE" ] \
    && PROVIDER=$(< "$PROVIDER_FILE") || { echo CTO_PROVIDER_INTENT_UNAVAILABLE >&2; exit 4; }
  case "$PROVIDER" in claude|codex) ;; *) echo CTO_PROVIDER_INTENT_INVALID >&2; exit 4 ;; esac
fi
PROVIDER=${PROVIDER:-claude}
if [ "$PROVIDER" = codex ]; then
  cto_start_codex_opt_in "$CODEX_ENABLED" || exit $?
  [ -z "$ACCT" ] || { echo CTO_CODEX_CLAUDE_ACCOUNT_CONFLICT >&2; exit 2; }
  cto_start_codex_launcher "$CODEX_ACCOUNT" "$CODEX_LAUNCHER" || exit $?
fi
if [ "$SUCCESSOR" = 1 ] && [ "$PROVIDER" != claude ]; then
  # Claude's supervisor calls --here; Codex replays its own signed argv.
  echo CTO_SUPERVISOR_PROVIDER_MISMATCH >&2
  exit 3
fi

cto_start_role "$ROLE" || exit $?
[[ "$SELECTOR_PROFILE" == /* && ! -L "$SELECTOR_PROFILE" && -f "$SELECTOR_PROFILE" && -r "$SELECTOR_PROFILE" ]] \
  || { echo "refused: missing or unreadable fleet repository selector profile $SELECTOR_PROFILE" >&2; exit 4; }
ADMITTED_SELECTOR=${LU_FLEET_REPO_SELECTOR_FILE:-}
unset LU_FLEET_REPO_SELECTOR_FILE
# shellcheck source=/dev/null
. "$SELECTOR_PROFILE" || { echo "refused: failed to source $SELECTOR_PROFILE" >&2; exit 4; }
[[ -n "${LU_FLEET_REPO_SELECTOR_FILE:-}" && -n "${LU_FLEET_REPO_SELECTOR_FILE//[[:space:]]/}" ]] \
  || { echo "refused: $SELECTOR_PROFILE did not set LU_FLEET_REPO_SELECTOR_FILE" >&2; exit 4; }
if [ "$DIRECTED" = 1 ] && [ "$LU_FLEET_REPO_SELECTOR_FILE" != "$ADMITTED_SELECTOR" ]; then exit 4; fi
export LU_FLEET_REPO_SELECTOR_FILE

unset CTO_LAUNCHER_ROLLOVER_RECEIPT
if [ "$DIRECTED" = 1 ] && [ "${LU_CTO_ADMISSION_ONLY:-}" = 1 ]; then
  # The live watcher holds the exact receipt from the verified packet.
  # It checks the packet and lock again as it accepts. Only admission can
  # use that snapshot. The real start always detects the current receipt.
  :
elif [ "$CODEX_ENABLED" = 1 ] || [ "$DIRECTED" = 1 ]; then
  RECEIPT=$(cto_start_rollover "$PROVIDER") || exit $?
  if { [ "$PANE" = 1 ] || [ "$DIRECTED" = 1 ]; } && [ "${CTO_START_EXPECTED_RECEIPT:-}" != "$RECEIPT" ]; then
    echo CTO_PROVIDER_PREFLIGHT_CHANGED >&2
    exit 4
  fi
  export CTO_START_EXPECTED_RECEIPT="$RECEIPT"
else
  unset CTO_START_EXPECTED_RECEIPT CTO_LAUNCHER_ROLLOVER_RECEIPT
fi

if [ "$DIRECTED" = 0 ]; then
  ANCESTORS=" "
  STAT_END=") "
  if [ "$SUCCESSOR" = 1 ]; then
    PID=$PPID
    while [[ "$PID" =~ ^[0-9]+$ ]] && [ "$PID" -gt 1 ]; do
      ANCESTORS+="$PID "
      { STAT=$(< "/proc/$PID/stat"); } 2>/dev/null || break
      STAT=${STAT##*"$STAT_END"}
      STAT=${STAT#* }
      PID=${STAT%% *}
    done
  fi
  # The bracketed character keeps the check from matching its own command line.
  RUNNING=0
  PIDS=$(pgrep -f "[o]perator-appointed CTO AND cross-epic") || RUNNING=$?
  case "$RUNNING" in
    0|1) ;;
    *) echo "refused: CTO process check failed" >&2; exit "$RUNNING" ;;
  esac
  for PID in $PIDS; do
    if [[ "$ANCESTORS" != *" $PID "* ]]; then
      echo "refused: a CTO process is still running" >&2
      exit 3
    fi
  done
  if tmux has-session -t =cto 2>/dev/null; then
    # The detached start reserves this session before it releases the lock.
    # Only a shell already in that session may restart it in place.
    if [[ "$HERE" = 0 || ! "${TMUX_PANE:-}" =~ ^%[0-9]+$ ]] ||
      [[ "$(tmux display-message -p -t "$TMUX_PANE" '#{session_name}')" != cto ]]; then
      echo "refused: tmux session cto exists (use --here inside it)" >&2
      exit 3
    fi
  fi
fi

if [ "$PROVIDER" = claude ] && [ -z "$ACCT" ]; then
  ACCT=$(cto_start_saved_account "$ACCT_FILE")
fi
ACCOUNT_ARGS=()
if [ "$PROVIDER" = claude ]; then
  if [ "$ACCT" = b ]; then DIR=@ACCOUNT_B@; else DIR=@ACCOUNT_A@; fi
  cto_start_claude_auth "$ACCT" "$DIR" || exit $?
  if [ "${LU_CTO_ADMISSION_ONLY:-}" != 1 ]; then printf '%s\n' "$ACCT" > "$ACCT_FILE"; fi
  export CLAUDE_CONFIG_DIR=$DIR
  export CLAUDE_CODE_EXPERIMENTAL_CODE_MODE=1
  ACCOUNT_ARGS=("$ACCT")
else
  unset CLAUDE_CONFIG_DIR
fi
cd -- "$REPO"
if [ "$HERE" = 1 ]; then
  # The pane holding start.lock records the intent in a private mktemp file.
  if [ "${LU_CTO_ADMISSION_ONLY:-}" != 1 ]; then
    INTENT=$(mktemp "$CFG/.cto-provider.XXXXXX")
    trap 'if [ -e "$INTENT" ]; then rm -- "$INTENT"; fi' EXIT
    printf '%s\n' "$PROVIDER" > "$INTENT"
    mv -T -- "$INTENT" "$PROVIDER_FILE"
  fi
  if [ "$PROVIDER" = codex ]; then
    LC_WORKSPACE_ROOT="$REPO" exec "$CODEX_LAUNCHER" --account "$CODEX_ACCOUNT" --role-file "$ROLE"
  fi
  ROLE_TEXT=$(cat "$ROLE")
  LC_WORKSPACE_ROOT="$REPO" exec "$LAUNCHER" --epic epics --model "$MODEL" --effort "$EFFORT" "$KICK" \
    -- --dangerously-skip-permissions --append-system-prompt "$ROLE_TEXT"
fi
TMUX_ARGS=(new-session -d -s cto -e "LC_WORKSPACE_ROOT=")
for var in "${PANE_ENV_VARS[@]}"; do
  TMUX_ARGS+=(-e "$var=${!var:-}")
done
# The pane runs this start again with this account and --pane, after clearing the settings
# this caller left unset. Its process, session and auth checks, its account save and its
# launch all run under the start.lock it takes, as any --here start's do, so whichever start
# takes the lock first runs on its own checks. Only that start reads the role text: a new
# tmux server can retain this client's argv, which must not look like a running CTO.
# shellcheck disable=SC2016
TMUX_ARGS+=(
  bash -c 'count=$1; shift; for v in "${@:1:count}"; do [ -n "${!v:-}" ] || unset "$v"; done; shift "$count"; unset LC_WORKSPACE_ROOT; "$@" || echo "lu-start-cto exited with status $?" >&2; exec bash'
  lu-start-cto "${#PANE_ENV_VARS[@]}" "${PANE_ENV_VARS[@]}" "$SELF" --provider "$PROVIDER" "${ACCOUNT_ARGS[@]}" --pane
)
# tmux reads an argument's trailing semicolon as a command separator.
for index in "${!TMUX_ARGS[@]}"; do
  if [[ "${TMUX_ARGS[index]}" == *';' ]]; then
    TMUX_ARGS[index]="${TMUX_ARGS[index]%;}\\;"
  fi
done
env -u LC_WORKSPACE_ROOT tmux "${TMUX_ARGS[@]}"
echo "started; attach with: tmux attach -t cto"
