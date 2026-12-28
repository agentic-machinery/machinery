#!/bin/bash
# Hook: Claude invokes this as PostCompact after context compaction. Codex invokes
# it from SessionStart(source=compact), because Codex PostCompact cannot emit
# model-visible additionalContext. Inject a concise context reminder so the agent
# doesn't lose track.

_codex_cto_compact_stop() {
  printf '{"continue":false,"stopReason":"CTO_CODEX_COMPACT_REFUSED: %s"}\n' "$1"
  exit 0
}

CTO_COMPACT=0
if [ "${SESSION_SEAT:-}" = cto ] && [ "${CODEX_SESSION:-0}" = 1 ] && [ -z "${LEARN_UKRAINIAN_DISPATCH_TASK_ID:-}" ] \
  && { [ "${SESSION_STREAM_HARNESS:-}" = codex-cli ] || [ "${CODEX_COMPACT_SESSION_START:-0}" = 1 ]; }; then
  CTO_COMPACT=1
  trap 'if [ "$?" -ne 0 ]; then _codex_cto_compact_stop compact_hook_unavailable; fi' EXIT
fi

# Skip in non-interactive mode
if [ "$CTO_COMPACT" = 0 ] && { [ -n "$CLAUDE_NON_INTERACTIVE" ] || [ -n "$LEARN_UKRAINIAN_PIPELINE" ] || [ -n "$GEMINI_SESSION" ]; }; then
  exit 0
fi

# A dispatch.py dispatch worker inherits its dispatcher's environment, so a
# worker launched from a driver shell carries that driver's SESSION_EPIC (#10455).
# Driver-only replay (Codex hydration) belongs to the
# launcher-bound driver alone; drop the inherited epic so every branch below
# treats the worker as an ordinary non-driver session.
if [ -n "${LEARN_UKRAINIAN_DISPATCH_TASK_ID:-}" ]; then
  unset SESSION_EPIC
fi

# The installed hook-root rule selects the product, never this file's location.
# shellcheck source=agents_extensions/shared/hooks/context-rollover-lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/context-rollover-lib.sh" \
  || { echo "post-compact.sh: context-rollover-lib.sh is missing beside this hook" >&2; exit 1; }

# Bound Git reads for the legacy checkout fallback and Claude's memory key.
_HOOK_TIMEOUT_BIN="$(command -v timeout 2>/dev/null || command -v gtimeout 2>/dev/null || true)"
git_common_dir() {
  local dir="${1:-$PROJECT_DIR}"
  if [ -n "$_HOOK_TIMEOUT_BIN" ]; then
    "$_HOOK_TIMEOUT_BIN" -s KILL 2 git -C "$dir" rev-parse --path-format=absolute \
      --git-common-dir 2>/dev/null
  else
    git -C "$dir" rev-parse --path-format=absolute --git-common-dir 2>/dev/null
  fi
}
# One interpreter (R66) and code root (machinery #100 R51, R62, R69): the release the
# one project interpreter imports, never this file's location. Fails closed: refuse,
# with the reason on stderr, rather than run code from anywhere else.
BOUNDED_PYTHON=""
BOUNDED_RUNNER=""
post_compact_bootstrap() {
  [ -n "$BOUNDED_PYTHON" ] && return 0
  context_machinery_bootstrap "${LU_PRODUCT_ROOT:-${CLAUDE_PROJECT_DIR:-}}" || exit 1
  CANONICAL_ROOT=$(context_canonical_root "$PROJECT_DIR" git_common_dir) || exit 1
  BOUNDED_PYTHON="$CONTEXT_PROJECT_PYTHON"
  BOUNDED_RUNNER="$MACHINERY_DIR/lu_machinery/agent_runtime/bounded_command.py"
  if [ "$CTO_COMPACT" = 0 ]; then
    BOUNDED_RUNNER="${SESSION_BOUNDED_RUNNER:-$BOUNDED_RUNNER}"
  fi
}
run_bounded() {
  local timeout_seconds="$1"
  shift
  if [ ! -x "$BOUNDED_PYTHON" ] || [ ! -f "$BOUNDED_RUNNER" ]; then
    return 127
  fi
  "$BOUNDED_PYTHON" -I "$BOUNDED_RUNNER" --timeout "$timeout_seconds" -- "$@"
}
# run_bounded_python <timeout> <python> (-m <module> | -c <code>) [args...]: a machinery
# child through the shared module bootstrap, under the bound.
run_bounded_python() {
  local timeout_seconds="$1" python="$2"
  shift 2
  [ -n "$MACHINERY_DIR" ] && declare -F project_python_command >/dev/null || return 127
  project_python_command "$python"
  run_bounded "$timeout_seconds" "${PROJECT_PYTHON_COMMAND[@]}" "$@"
}
CONTEXT=""

emit_context() {
  local context="$1"
  if [ "${CODEX_COMPACT_SESSION_START:-}" = "1" ]; then
    printf '{"hookSpecificOutput":{"hookEventName":"SessionStart","additionalContext":%s}}' \
      "$(printf '%s' "$context" | jq -Rs '.')"
  else
    printf '{"additionalContext": %s}' "$(printf '%s' "$context" | jq -Rs '.')"
  fi
}

# Grok (native TUI / build): skip the Claude curriculum in_progress scan entirely
# (hook audit 2026-08-06). Epic-bound Grok still gets a short reminder; native
# compaction remains authoritative. Do not run multi-second find/grep over curriculum/.
if [ "$CTO_COMPACT" = 0 ] && { [ -n "${GROK_AGENT:-}" ] || [ "${SESSION_HANDOFF_AGENT:-}" = "grok" ] \
  || [ "${SESSION_HANDOFF_AGENT:-}" = "grok-build" ]; }; then
  _grok_ctx="KEY REMINDERS (Grok post-compact, thin path):
  - In Machinery, only gpt-6.3-astra at high writes concurrency, launcher and security code (#2699). For security tooling in other repositories, use Opus 5.6, Sol 6.2 or Neon High.
  - Fleet driver: dispatch with ROUTING_CARD_V1; default code author = Claude (Opus 5.6), reviewed by the resolver's pick; Ukrainian content authored by Sol 6.2; use the review-loop Ukrainian profile for independent Sources-backed review by Neon High, Sol or native Opus 5.6; Sol at high is an eligible code worker only when the routing card says why; explicit Luna/Flash bounded routes require a Sol advisory envelope.
  - Heavy atlas compute on VPS (atlas-runner), not the Mac.
  - Tool-backed claims only; breadth report before handoff.
  - Epic=${SESSION_EPIC:-none}"
  if [ -n "$(context_handoff_note_lane)" ]; then
    _grok_ctx="${_grok_ctx}
$(context_handoff_authority "$(context_handoff_note_lane)")
  - Continue from that note and fleet-comms; do not re-scan curriculum state."
  fi
  emit_context "$_grok_ctx"
  exit 0
fi

# Ordinary Codex tasks use the runtime's native remote compaction and need no
# repository-authored context replay. A launcher-bound fleet driver is the
# exception: hydrate only its exact stream and point at the durable shadow
# diary instead of scanning every rollover or curriculum artifact.
POST_COMPACT_AGENT="${SESSION_HANDOFF_AGENT:-}"
if [ "$CTO_COMPACT" = 1 ]; then
  POST_COMPACT_AGENT=codex
elif [ -z "$POST_COMPACT_AGENT" ] \
  && { [[ "${0:-}" == *"/.codex/"* ]] || [ -n "${CODEX_THREAD_ID:-}${CODEX_SESSION_ID:-}${CODEX_SESSION:-}" ]; }; then
  POST_COMPACT_AGENT="codex"
fi
case "$POST_COMPACT_AGENT" in
  codex|codex-*)
    if [ -z "${SESSION_EPIC:-}" ]; then
      [ "$CTO_COMPACT" = 0 ] || _codex_cto_compact_stop missing_exact_stream_or_cto_note
      # Native Codex compaction is self-contained for non-driver tasks. This
      # includes explicitly tagged Codex sessions: they must never fall through
      # into the shared Claude-oriented replay below.
      exit 0
    else
      post_compact_bootstrap
      if [ "$CTO_COMPACT" = 1 ]; then
        if [ "${CODEX_COMPACT_SESSION_START:-0}" != 1 ] \
          || ! CTO_PAYLOAD=$(run_bounded 2 cat) \
          || ! printf '%s' "$CTO_PAYLOAD" | jq -e '.source == "compact"' >/dev/null \
          || ! CTO_INBOX_WORKER=$(printf '%s' "$CTO_PAYLOAD" | run_bounded_python 3 "$BOUNDED_PYTHON" \
            -m lu_machinery.driver_state codex-cto-identity SessionStart); then
          _codex_cto_compact_stop unverified_native_identity_or_stream
        fi
      fi
      # The handoff content is the lane's DB note (#511), read through the one
      # machinery reader; markdown handoffs are never selected here.
      NOTE_LANE="$(context_handoff_note_lane)"
      NOTE_ID=""
      if [ -n "$NOTE_LANE" ]; then
        NOTE_ID=$(run_bounded_python 3 "$BOUNDED_PYTHON" -c '
import importlib
import sys

note = importlib.import_module(sys.argv[1]).fetch_newest_handoff_note(sys.argv[2])
if note is not None:
    print(note["id"])
' lu_machinery.session_canary.handoff_select "$NOTE_LANE" 2>/dev/null) || NOTE_ID=""
      fi
      HYDRATION_STREAM="${SESSION_STREAM_ID:-}"
      if [ "$CTO_COMPACT" = 1 ] && { [ "$NOTE_LANE" != cto ] || [ -z "$NOTE_ID" ] || [ -z "$HYDRATION_STREAM" ]; }; then
        _codex_cto_compact_stop missing_exact_stream_or_cto_note
      fi
      if [ -z "$HYDRATION_STREAM" ]; then
        # Positional arguments expand in the bounded child shell.
        # shellcheck disable=SC2016
        HYDRATION_STREAM=$(run_bounded 2 bash -c '
source "$1" && launcher_selector_stream "$2"
' post-compact-stream "$MACHINERY_DIR/lu_machinery/lib/handoff_identity.sh" "$SESSION_EPIC" 2>/dev/null) \
          || HYDRATION_STREAM=""
      fi
      if [ -z "$HYDRATION_STREAM" ]; then
        HYDRATION_RC=2
        HYDRATION="unresolved-stream-selector: $SESSION_EPIC. Repair the launcher selector before continuing."
      elif [ -z "$NOTE_ID" ]; then
        HYDRATION_RC=2
        HYDRATION="No readable DB note (driver-state handoff_note) for lane ${NOTE_LANE:-$SESSION_EPIC}. Repair the handoff before continuing."
      else
        HYDRATION_RC=0
        # Hydrate retries timeout-class failures up to 3 times (500 ms each plus
        # interpreter start-up), so it needs more than the 2 s used elsewhere here.
        HYDRATION=$(
          if [ "$CTO_COMPACT" = 1 ]; then
            exec 2>/dev/null
          else
            exec 2>&1
          fi
          run_bounded_python 6 "$BOUNDED_PYTHON" \
            -m lu_machinery.session_canary.codex_lane hydrate --epic "$SESSION_EPIC" --stream "$HYDRATION_STREAM"
        ) || HYDRATION_RC=$?
      fi
      if [ "$HYDRATION_RC" -eq 0 ]; then
        # A stream boundary can lag behind the DB note, so the note wins when the two disagree.
        CONTEXT="CODEX FLEET-DRIVER HYDRATION
$HYDRATION
DB note: $NOTE_ID
$(context_handoff_authority "$NOTE_LANE")
The DB note outranks the capsule's next_drive_boundary: where they conflict, follow the note and record a corrected next_action in the stream. Native Codex still owns compaction."
      else
        CONTEXT="CODEX FLEET-DRIVER HYDRATION BLOCKED
${HYDRATION:-Hydration helper unavailable.}
DB note: ${NOTE_ID:-unavailable}
Do not select the next queue action until the stream lease or the DB note is repaired."
      fi
      if [ "$CTO_COMPACT" = 1 ]; then
        if [ "$HYDRATION_RC" -ne 0 ] || ! printf '%s\n' "${HYDRATION%%$'\n'*}" \
          | jq -e '.execution_allowed == true' >/dev/null; then
          _codex_cto_compact_stop hydration_unverified
        fi
        SNAPSHOT=$(run_bounded_python 2 "$BOUNDED_PYTHON" -m lu_machinery.api.orient_steering \
          --seat cto --max-bytes 950 --timeout 1.5 2>/dev/null) || SNAPSHOT='MONITOR SNAPSHOT: unknown(reason=unavailable)'
        CONTEXT="$SNAPSHOT
CODEX CTO COMPACTION VERIFIED
Current lease: $HYDRATION_STREAM generation $SESSION_STREAM_GENERATION. Fleet recipient claude-cto. Set LU_INBOX_WORKER=$CTO_INBOX_WORKER for each registered inbox or tracker invocation.
Follow thread-rollover references/health.md: run Codex CTO canary questions and score from recall before rereading the handoff or stream. Continue only after a pass. Signal handback to the keeper on failure."
        COMPACT_RESULT=$(printf '%s' "$CONTEXT" | jq -Rs '{hookSpecificOutput:{hookEventName:"SessionStart",additionalContext:.}}') \
          || _codex_cto_compact_stop compact_context_unavailable
        printf '%s\n' "$COMPACT_RESULT"
        exit 0
      fi
      emit_context "$CONTEXT"
      exit 0
    fi
    ;;
esac
post_compact_bootstrap

# 1. Find current in-progress modules
IN_PROGRESS=""
if [ -d "$PROJECT_DIR/curriculum" ]; then
  IN_PROGRESS=$(run_bounded 2 find "$PROJECT_DIR/curriculum" -name "state-v3.json" \
    -exec grep -l '"in_progress"' {} \; 2>/dev/null | head -3)
fi

if [ -n "$IN_PROGRESS" ]; then
  MODULE_LIST=$(echo "$IN_PROGRESS" | while read -r f; do
    slug=$(basename "$(dirname "$f")")
    track=$(basename "$(dirname "$(dirname "$(dirname "$f")")")")
    echo "  - $track/$slug"
  done)
  CONTEXT="$CONTEXT
IN-PROGRESS MODULES:
$MODULE_LIST"
fi

# 2. Local rollover health only. PostCompact must never prepare, resume, prove,
# confirm, clean up, query GitHub, or manufacture handoff anchors.
HANDOFF_AGENT="${SESSION_HANDOFF_AGENT:-}"
if [ -z "$HANDOFF_AGENT" ]; then
  if [[ "${0:-}" == *"/.codex/"* ]] || [ -n "${CODEX_THREAD_ID:-}${CODEX_SESSION_ID:-}" ]; then
    HANDOFF_AGENT="codex"
  else
    HANDOFF_AGENT="claude"
  fi
fi
ROLLOVER_PYTHON="$BOUNDED_PYTHON"
# THREAD_ROLLOVER_SCRIPT names a replacement script (a test seam); the default is
# this code root's thread_handoff module through the bootstrap.
if [ -n "${THREAD_ROLLOVER_SCRIPT:-}" ]; then
  ROLLOVER_HEALTH=$(run_bounded 2 "$ROLLOVER_PYTHON" -I "$THREAD_ROLLOVER_SCRIPT" \
    --repo-root "$CANONICAL_ROOT" detect --agent "$HANDOFF_AGENT" 2>&1) || true
else
  ROLLOVER_HEALTH=$(run_bounded_python 2 "$ROLLOVER_PYTHON" -m lu_machinery.orchestration.thread_handoff \
    --repo-root "$CANONICAL_ROOT" detect --agent "$HANDOFF_AGENT" 2>&1) || true
fi

# Keep the read-only rollover check above. SessionStart owns native Claude
# recovery instructions, so PostCompact must not add another reminder.
if [ "${SESSION_STREAM_HARNESS:-}" = claude-code ] && [ -n "${SESSION_EPIC:-}" ] \
  && [ -z "${LEARN_UKRAINIAN_DISPATCH_TASK_ID:-}${LU_WRITE_BOUNDARY_BROKER:-}" ]; then
  exit 0
fi

# 3. Key reminders. Claude keys its per-project directory by its project
# directory's Git root (one for a checkout and its worktrees), or by the
# directory itself outside every checkout (the CTO workspace), with every
# character outside [A-Za-z0-9-] replaced by '-', under its configuration
# directory (CLAUDE_CONFIG_DIR, one per account, else ~/.claude); resolved
# exactly as session-setup.sh resolves it.
MEMORY_PROJECT="${CLAUDE_PROJECT_DIR:-$PROJECT_DIR}"
MEMORY_GIT_COMMON=""
if ! context_outside_checkouts "$MEMORY_PROJECT"; then
  MEMORY_GIT_COMMON=$(git_common_dir "$MEMORY_PROJECT") || MEMORY_GIT_COMMON=""
fi
if [ -n "$MEMORY_GIT_COMMON" ] && [ "$(basename "$MEMORY_GIT_COMMON")" = ".git" ]; then
  MEMORY_PROJECT=$(dirname "$MEMORY_GIT_COMMON")
fi
CLAUDE_PROJECT_KEY=$(printf '%s' "$MEMORY_PROJECT" | sed 's/[^A-Za-z0-9-]/-/g')
if [ -n "${CLAUDE_CONFIG_DIR:-}" ]; then
  MEMORY_BASE="$CLAUDE_CONFIG_DIR"
else
  MEMORY_BASE='$HOME/.claude'
fi
NOTE_LANE="$(context_handoff_note_lane)"
if [ -n "$NOTE_LANE" ]; then
  CONTEXT="$CONTEXT
$(context_handoff_authority "$NOTE_LANE")"
  PACKET_REMINDER="If a live packet is shown, SessionStart provides its lifecycle commands; read the DB note above, not the packet, as handoff content."
else
  PACKET_REMINDER="If a live packet is shown, read its handoff path; SessionStart provides the lifecycle commands."
fi
CONTEXT="$CONTEXT
KEY REMINDERS:
  - Thread rollover health (read-only): $ROLLOVER_HEALTH
  - $PACKET_REMINDER
  - Legacy module word targets are MINIMUMS (check config.py); core fresh-build lessons: non-negotiable-rules.md rule 4
  - Edit agents_extensions/shared/, not .claude/ directly
  - Project interpreter only: $BOUNDED_PYTHON
  - In Machinery, only gpt-6.3-astra at high writes concurrency, launcher and security code (#2699). For security tooling in other repositories, use Opus 5.6, Sol 6.2 or Neon High.
  - Pre-commit: ruff + /simplify + cross-family code review (non-Gemini seat)
  - Read audit/ and review/ files before fixing modules
  - MEMORY: $MEMORY_BASE/projects/$CLAUDE_PROJECT_KEY/memory/MEMORY.md"
emit_context "CONTEXT RESTORED AFTER COMPACTION:$CONTEXT"
exit 0
