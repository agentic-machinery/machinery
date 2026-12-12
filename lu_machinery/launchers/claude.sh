#!/usr/bin/env bash

launcher_adapter_validate() {
  [ "$LC_HARNESS" = claude-code ] || { launcher_error "Claude supports only --harness claude-code."; exit 2; }
  [ -n "${LC_WORKSPACE_ROOT:-}" ] || return 0
  local arg selector option
  for arg in "${LC_FORWARD_ARGS[@]}"; do
    selector="${arg%%=*}"
    case "$selector" in
      --|-) continue ;;
      -w*) selector=--worktree ;;
      --*) ;;
      *) continue ;;
    esac
    for option in --settings --setting-sources --plugin-dir --plugin-url --mcp-config \
        --strict-mcp-config --agents --add-dir --worktree --cwd --bare --restricted --safe-mode; do
      if [[ "$option" == "$selector"* ]]; then
        launcher_error "CTO workspace refuses alternate Claude sources or discovery overrides ($selector)."
        exit 2
      fi
    done
  done
}
launcher_adapter_preflight() {
  # shellcheck source=scripts/lib/profile_resolver.sh
  source "$LC_MACHINERY_DIR/lib/profile_resolver.sh"
  # The profile resolver uses the one project interpreter (R66).
  if ! resolve_context_profile native_claude "$LC_MODEL"; then
    launcher_error "could not resolve the native Claude profile for '$LC_MODEL'."
    exit 2
  fi
  if [ "$LEARN_UKRAINIAN_TRUSTED" != 1 ] || [ "$LEARN_UKRAINIAN_PROFILE_ID" != native_claude ]; then
    launcher_error "native Claude profile did not resolve to a trusted contract."
    exit 2
  fi
  # Native Claude keeps its own context window: inherited capacity overrides
  # stay absent. Only a driver seat sets its auto-compact window, from this
  # profile, in launcher_adapter_exec (#1901).
  unset CLAUDE_CODE_MAX_CONTEXT_TOKENS CLAUDE_CODE_AUTO_COMPACT_WINDOW
  LC_AUTH_SOURCE='claude-cli-oauth'
  launcher_require_binary claude 'Claude Code executable is unavailable.' 3 || exit $?
}
launcher_adapter_prelease() {
  # The CTO workspace seat runs Claude interactively and unattended: an untrusted workspace
  # would wait at Claude Code's folder-trust prompt. Before the lease, find the workspace
  # trusted in the selected config directory, pre-trust it, or refuse with a typed reason.
  [ -n "${LC_WORKSPACE_ROOT:-}" ] || return 0
  local outcome trust=(project_python_run "$LU_PYTHON" -m "$LC_MACHINERY_PACKAGE.session_supervisor" claude-trust --workspace "$LC_ROOT")
  if [ "$LC_DRY_RUN" = 1 ]; then
    # Read only: a dry run reports what the start would do.
    if outcome="$("${trust[@]}" --check)"; then
      printf 'LAUNCHER_DRY_RUN=1: %s\n' "$outcome"
    else
      echo 'LAUNCHER_DRY_RUN=1: Claude workspace trust would refuse launch (exit 1)'
    fi
    return 0
  fi
  "${trust[@]}" || return $?
  if [ "${SESSION_SEAT:-}" = cto ]; then
    local stream
    stream="$(launcher_selector_stream "$LC_EPIC")" || return 1
    # shellcheck source=lu_machinery/lib/thread_rollover_link.sh
    source "$LC_MACHINERY_DIR/lib/thread_rollover_link.sh"
    resolve_codex_pending_rollover "$LU_STATE_ROOT" "$SESSION_HANDOFF_AGENT" "$stream" claude \
      && verify_cto_start_receipt
    return $?
  fi
}
launcher_adapter_canary() {
  if [ "$LC_DRY_RUN" = 1 ]; then echo 'claude adapter: provider canary: not run'; fi
  return 0
}
launcher_adapter_exec() {
  # Drivers already use the reserved model and must not inherit the routine
  # interactive session's advisor, even when the caller explicitly enables it.
  # shellcheck disable=SC2153 # LC_MODE is set by launcher_main.
  if [ "$LC_MODE" = driver ]; then
    export CLAUDE_CODE_DISABLE_ADVISOR_TOOL=1
    # Driver and CTO seats compact at the profile's full main window, not
    # Claude Code's 400K default for native 1M models; the rollover guard
    # hands off at 75% of the same window (#1901). Claude Code caps the value
    # at the model's own window and treats values below 100000 as 100000.
    if ! [[ "${LEARN_UKRAINIAN_MAIN_CONTEXT_WINDOW_TOKENS:-}" =~ ^[1-9][0-9]{5,}$ ]]; then
      launcher_error "native Claude profile main context window '${LEARN_UKRAINIAN_MAIN_CONTEXT_WINDOW_TOKENS:-}' is not a token count of at least 100000; refusing the driver auto-compact window."
      exit 2
    fi
    export CLAUDE_CODE_AUTO_COMPACT_WINDOW="$LEARN_UKRAINIAN_MAIN_CONTEXT_WINDOW_TOKENS"
  fi
  local cmd=(claude)
  # Pin --model / --effort only when set: the driver defaults to Opus 5.5 at
  # high (launcher_defaults); interactive uses the project Sonnet 5.5 setting.
  if [ -n "${LC_MODEL:-}" ]; then
    cmd+=(--model "$LC_MODEL")
  fi
  if [ -n "${LC_EFFORT:-}" ]; then
    cmd+=(--effort "$LC_EFFORT")
  fi
  # CLAUDE.md autoload does not carry the rules core; launcher_main put it in
  # the one system-prompt addition (launcher_claude_system_prompt).
  [ "${LC_CLAUDE_SYSTEM_PROMPT_READY:-0}" = 1 ] || { launcher_error 'system-prompt addition not prepared.'; exit 1; }
  cmd+=(${LC_CLAUDE_SYSTEM_PROMPT_ARGS[@]+"${LC_CLAUDE_SYSTEM_PROMPT_ARGS[@]}"})
  cmd+=("${LC_FORWARD_ARGS[@]}")
  if [ "$LC_DRY_RUN" = 1 ]; then printf 'LAUNCHER_DRY_RUN=1: credential_source=%s\nwould exec ' "$LC_AUTH_SOURCE"; launcher_print_argv "${cmd[@]}"; printf '\n'; return 0; fi
  launcher_exec_command "${cmd[@]}"
}
