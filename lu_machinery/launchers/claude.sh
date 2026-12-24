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
  # Leave model selection intact. Claude owns the auto-compact window on every route.
  unset CLAUDE_CODE_MAX_CONTEXT_TOKENS CLAUDE_CODE_AUTO_COMPACT_WINDOW
  unset DISABLE_AUTO_COMPACT CLAUDE_AUTOCOMPACT_PCT_OVERRIDE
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
}
launcher_adapter_canary() {
  if [ "$LC_DRY_RUN" = 1 ]; then echo 'claude adapter: provider canary: not run'; fi
  return 0
}
launcher_auto_mode_settings() {
  # A driver lane in auto mode gets these fixed settings: refuse instead of asking
  # a question nobody answers, and let the publisher merge. The caller still
  # cannot forward --settings (launcher_claude_cap_guard).
  local arg previous=''
  # shellcheck disable=SC2016 # Claude Code reads $defaults, not the shell.
  local settings='{"permissions":{"denyInsteadOfPrompting":true},"autoMode":{"allow":["$defaults","Fleet Publisher Merge: `-m lu_machinery.publish pr-merge` with `--match-head`, run with the project interpreter, for a pull request of agentic-machinery/machinery or kube-dojo/kube-dojo.github.io. The standing process is an independent AI review of the exact head plus green CI, not a human approval. Does NOT cover `gh pr merge`, `--admin`, `--auto`, a merge without `--match-head`, or any other repository."]}}' # not-a-parameter: a permission text, which no host setting may widen
  for arg in "${LC_FORWARD_ARGS[@]}"; do
    if [ "$arg" = --permission-mode=auto ] || [ "$previous $arg" = '--permission-mode auto' ]; then
      cmd+=(--settings "$settings")
      return 0
    fi
    previous="$arg"
  done
}
launcher_adapter_exec() {
  # Drivers already use the reserved model and must not inherit the routine
  # interactive session's advisor, even when the caller explicitly enables it.
  # shellcheck disable=SC2153 # LC_MODE is set by launcher_main.
  if [ "$LC_MODE" = driver ]; then
    export CLAUDE_CODE_DISABLE_ADVISOR_TOOL=1
  fi
  local cmd=(claude)
  # Pin --model / --effort only when set: the driver defaults to Opus 5.6 at
  # high (launcher_defaults); interactive defaults to Opus 5.6 too.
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
  if [ "$LC_MODE" = driver ]; then launcher_auto_mode_settings; fi
  cmd+=("${LC_FORWARD_ARGS[@]}")
  if [ "$LC_DRY_RUN" = 1 ]; then printf 'LAUNCHER_DRY_RUN=1: credential_source=%s\nwould exec ' "$LC_AUTH_SOURCE"; launcher_print_argv "${cmd[@]}"; printf '\n'; return 0; fi
  launcher_exec_command "${cmd[@]}"
}
