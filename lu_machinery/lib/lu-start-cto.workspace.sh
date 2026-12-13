#!/usr/bin/env bash
# lu-start-cto: start the CTO from its workspace through the installed native launcher.
#
# Usage: lu-start-cto [--provider claude|codex | --recover] [a|b] [--here]
#   Resolves the one approved CTO designation (cto-designation.v1.json) through the package.
#   Explicit flags (--provider, a|b, --recover) assert the approved designation and fail closed
#   on mismatch. No start modifies legacy cto-provider or claude-account files.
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

cto_start_designation() {
  local start_python=${LU_PYTHON:-${LEARN_UKRAINIAN_PYTHON:-}}
  [[ "$start_python" == /* ]] && [ -x "$start_python" ] \
    || { echo CTO_DESIGNATION_RESOLVER_UNAVAILABLE >&2; return 4; }
  env -u SESSION_STREAM_ID timeout --foreground -k 2s 10s "$start_python" -I \
    -m lu_machinery.session_supervisor resolve-cto-designation "$@" --format tsv
}

cto_start_rollover() {
  local include_source=0
  if [ "${1:-}" = "--with-source" ]; then
    include_source=1
    shift
  fi
  local provider=${1:-} start_python=${LU_PYTHON:-${LEARN_UKRAINIAN_PYTHON:-}} preflight rc=0 code
  if [ "$#" -gt 0 ]; then
    shift
  fi
  [[ "$start_python" == /* ]] && [ -x "$start_python" ] \
    || { echo CTO_PROVIDER_PREFLIGHT_UNAVAILABLE >&2; return 4; }
  local -a extra=()
  if [ -n "${CTO_DESIGNATION_REVISION:-}" ]; then
    extra+=(--cto-designation-revision "$CTO_DESIGNATION_REVISION")
  fi
  if [ -n "${CTO_DESIGNATION_DIGEST:-}" ]; then
    extra+=(--cto-designation-digest "$CTO_DESIGNATION_DIGEST")
  fi
  preflight=$(env -u SESSION_STREAM_ID timeout --foreground -k 2s 10s "$start_python" -I "$@" \
    -m lu_machinery.orchestration.thread_handoff detect --agent "$provider-epics" \
    --cto-target "$provider" ${extra[@]+"${extra[@]}"} --format json) || rc=$?
  if [ "$rc" -ne 0 ]; then
    code=$(jq -r '.error_code // empty' <<< "$preflight" 2>/dev/null || true)
    if [[ "$code" =~ ^CTO_[A-Z_]+$ ]]; then
      echo "$code" >&2
    else
      echo CTO_PROVIDER_PREFLIGHT_REFUSED >&2
    fi
    return 4
  fi
  jq -er --arg provider "$provider" --argjson include_source "$include_source" '
    if .status == "directed" and (.cto_receipt | type == "string" and test("^[0-9a-f]{64}$")) then
      if $include_source == 1 then
        if (.source_provider == "claude" or .source_provider == "codex")
           and (.source_generation | type == "number" and floor == . and . >= 1)
           and (.source_lease_digest | type == "string" and test("^[0-9a-f]{64}$")) then
          [.cto_receipt, .source_provider, (.source_generation | tostring), .source_lease_digest] | join("\t")
        else
          error("CTO_PROVIDER_PREFLIGHT_REFUSED")
        end
      else
        .cto_receipt
      end
    elif .status == "none" or ($provider == "claude" and (.status == "pending_start" or .status == "resumed")) then "none"
    else error("CTO_PROVIDER_PREFLIGHT_REFUSED")
    end' <<< "$preflight" || { echo CTO_PROVIDER_PREFLIGHT_REFUSED >&2; return 4; }
}

cto_start_saved_account() {
  local account
  [ ! -L "$1" ] && [ -f "$1" ] && [ -r "$1" ] \
    || { echo CTO_LEGACY_ACCOUNT_INVALID >&2; return 4; }
  account=$(tr -d '[:space:]' < "$1" 2>/dev/null) \
    || { echo CTO_LEGACY_ACCOUNT_INVALID >&2; return 4; }
  case "$account" in
    a|b) echo "$account" ;;
    *) echo CTO_LEGACY_ACCOUNT_INVALID >&2; return 4 ;;
  esac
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
LOCK=$CFG/start.lock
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
  LU_DRIVER_STATE_CLI
  LU_MONITOR_LOOPBACK
  CLAUDE_CONFIG_DIR
  CTO_START_EXPECTED_RECEIPT
  CTO_START_EXPECTED_REVISION
  CTO_START_EXPECTED_DIGEST
  CTO_START_EXPECTED_ROLE_SHA256
  LU_REPOS_ROOT LU_PROFILE_PATH
  LU_GITHUB_SLUG LEARN_UKRAINIAN_GITHUB_SLUG
)

HERE=0
PANE=0
ACCT=""
PROVIDER=""
RECOVER=0
ORIGINAL_ARGS=("$@")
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
    a|b)
      [ -z "$ACCT" ] || { echo CTO_PROVIDER_ARGUMENT_INVALID >&2; exit 2; }
      ACCT=$1
      ;;
    -h|--help) sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo CTO_PROVIDER_ARGUMENT_INVALID >&2; exit 2 ;;
  esac
  shift
done
if { [ "$RECOVER" = 1 ] && [ -n "$PROVIDER" ]; } \
  || { [ "$PANE" = 1 ] && [ -z "$PROVIDER" ]; } \
  || { [ "$PROVIDER" = codex ] && [ -n "$ACCT" ]; }; then
  if [ "$PROVIDER" = codex ] && [ -n "$ACCT" ]; then
    echo CTO_CODEX_CLAUDE_ACCOUNT_CONFLICT >&2
  else
    echo CTO_PROVIDER_ARGUMENT_INVALID >&2
  fi
  exit 2
fi
if [ -n "${LAUNCHER_MODEL:-}${LAUNCHER_EFFORT:-}${LAUNCHER_HARNESS:-}${CODEX_CANONICAL_REPO_ROOT:-}" ] \
  || [ -n "${HANDOFF_ISSUE_STREAMS_YAML:-}${SESSION_STREAM_ID:-}" ] \
  || [ -n "${LEARN_UKRAINIAN_DISPATCH_TASK_ID:-}${LU_WRITE_BOUNDARY_BROKER:-}" ] \
  || [ "${LC_DRIVER_LEASE_ENABLED:-1}" != 1 ]; then
  echo CTO_DESIGNATION_OVERRIDE_REFUSED >&2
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
if [ "$SUCCESSOR" = 0 ]; then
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

RESOLVE_ARGS=(--assert-wrapper "$SELF" --workspace "$REPO")
if [ -n "$PROVIDER" ]; then RESOLVE_ARGS+=(--provider "$PROVIDER"); fi
if [ -n "$ACCT" ]; then RESOLVE_ARGS+=(--provider claude --account "$ACCT"); fi
if [ "$SUCCESSOR" = 1 ]; then RESOLVE_ARGS+=(--require-confirmed); fi
if [ "$PANE" = 1 ]; then
  if [ -z "${CTO_START_EXPECTED_REVISION:-}" ] || [ -z "${CTO_START_EXPECTED_DIGEST:-}" ] || [ -z "${CTO_START_EXPECTED_ROLE_SHA256:-}" ]; then
    echo CTO_DESIGNATION_REVISION_CHANGED >&2
    exit 4
  fi
fi
if [ -n "${CTO_START_EXPECTED_REVISION:-}" ]; then
  RESOLVE_ARGS+=(--expected-revision "$CTO_START_EXPECTED_REVISION")
fi
if [ -n "${CTO_START_EXPECTED_DIGEST:-}" ]; then
  RESOLVE_ARGS+=(--expected-digest "$CTO_START_EXPECTED_DIGEST")
fi
if [ -n "${CTO_START_EXPECTED_ROLE_SHA256:-}" ]; then
  RESOLVE_ARGS+=(--expected-role-sha256 "$CTO_START_EXPECTED_ROLE_SHA256")
fi

DESIGNATION_LINE=$(cto_start_designation "${RESOLVE_ARGS[@]}") || exit $?
IFS=$'\t' read -r PROVIDER ACCT RESOLVED_MODEL RESOLVED_EFFORT \
  DESIGNATION_REVISION DESIGNATION_DIGEST DESIGNATION_TUPLE_DIGEST \
  DESIGNATION_STATE ROLE_SHA256 ACCOUNT_DIR <<< "$DESIGNATION_LINE"
if [ -z "$PROVIDER" ] || [ -z "$ACCT" ] || [ -z "$DESIGNATION_REVISION" ] || [ -z "$DESIGNATION_DIGEST" ]; then
  echo CTO_DESIGNATION_POLICY_UNVERIFIED >&2
  exit 4
fi
case "$DESIGNATION_STATE" in
  confirmed|pending_transfer) ;;
  *) echo CTO_DESIGNATION_POLICY_UNVERIFIED >&2; exit 4 ;;
esac
if [ "$PROVIDER" = codex ]; then
  cto_start_codex_opt_in "$CODEX_ENABLED" || exit $?
  [ "$ACCT" = "$CODEX_ACCOUNT" ] || { echo CTO_DESIGNATION_ACCOUNT_MISMATCH >&2; exit 4; }
  cto_start_codex_launcher "$CODEX_ACCOUNT" "$CODEX_LAUNCHER" || exit $?
else
  [ "$RESOLVED_MODEL" = "$MODEL" ] && [ "$RESOLVED_EFFORT" = "$EFFORT" ] \
    || { echo CTO_DESIGNATION_MODEL_MISMATCH >&2; exit 4; }
fi
if [ "$SUCCESSOR" = 1 ] && [ "$PROVIDER" != claude ]; then
  # Claude's supervisor calls --here; Codex replays its own signed argv.
  echo CTO_SUPERVISOR_PROVIDER_MISMATCH >&2
  exit 3
fi

cto_start_role "$ROLE" || exit $?
[[ "$SELECTOR_PROFILE" == /* && ! -L "$SELECTOR_PROFILE" && -f "$SELECTOR_PROFILE" && -r "$SELECTOR_PROFILE" ]] \
  || { echo "refused: missing or unreadable fleet repository selector profile $SELECTOR_PROFILE" >&2; exit 4; }
unset LU_FLEET_REPO_SELECTOR_FILE
# shellcheck source=/dev/null
. "$SELECTOR_PROFILE" || { echo "refused: failed to source $SELECTOR_PROFILE" >&2; exit 4; }
[[ -n "${LU_FLEET_REPO_SELECTOR_FILE:-}" && -n "${LU_FLEET_REPO_SELECTOR_FILE//[[:space:]]/}" ]] \
  || { echo "refused: $SELECTOR_PROFILE did not set LU_FLEET_REPO_SELECTOR_FILE" >&2; exit 4; }
export LU_FLEET_REPO_SELECTOR_FILE

unset CTO_LAUNCHER_ROLLOVER_RECEIPT
export CTO_DESIGNATION_REVISION="$DESIGNATION_REVISION"
export CTO_DESIGNATION_DIGEST="$DESIGNATION_DIGEST"
export CTO_DESIGNATION_TUPLE_DIGEST="$DESIGNATION_TUPLE_DIGEST"
export CTO_DESIGNATION_ROLE_SHA256="$ROLE_SHA256"

RECEIPT=$(cto_start_rollover "$PROVIDER") || exit $?
if [ "$PANE" = 1 ] && [ "${CTO_START_EXPECTED_RECEIPT:-}" != "$RECEIPT" ]; then
  echo CTO_PROVIDER_PREFLIGHT_CHANGED >&2
  exit 4
fi
export CTO_START_EXPECTED_RECEIPT="$RECEIPT"
export CTO_START_EXPECTED_REVISION="$DESIGNATION_REVISION"
export CTO_START_EXPECTED_DIGEST="$DESIGNATION_DIGEST"
export CTO_START_EXPECTED_ROLE_SHA256="$ROLE_SHA256"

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

ACCOUNT_ARGS=()
if [ "$PROVIDER" = claude ]; then
  case "$ACCT" in a|b) ;; *) echo CTO_DESIGNATION_ACCOUNT_INVALID >&2; exit 4 ;; esac
  if [ "$ACCT" = b ]; then DIR=@ACCOUNT_B@; else DIR=@ACCOUNT_A@; fi
  [ "$DIR" = "$ACCOUNT_DIR" ] || { echo CTO_DESIGNATION_ACCOUNT_MISMATCH >&2; exit 4; }
  cto_start_claude_auth "$ACCT" "$DIR" || exit $?
  export CLAUDE_CONFIG_DIR=$DIR
  export CLAUDE_CODE_EXPERIMENTAL_CODE_MODE=1
  ACCOUNT_ARGS=("$ACCT")
else
  unset CLAUDE_CONFIG_DIR
fi
cd -- "$REPO"
if [ "$HERE" = 1 ]; then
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
# The pane runs this start again with this designation and --pane, after clearing the settings
# this caller left unset. Its process, session, designation, role and auth checks and its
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
