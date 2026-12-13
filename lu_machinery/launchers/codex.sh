#!/usr/bin/env bash

# Avoid optional index refresh locks while the primary checkout is used for
# orientation (restored from the pre-cutover start-codex.sh, #5958). Task
# writes still belong in scoped dispatch worktrees.
export GIT_OPTIONAL_LOCKS=0

launcher_codex_cto_workspace_check() {
  project_python_run "$LU_PYTHON" -m "$LC_MACHINERY_PACKAGE.agent_deploy" \
    --workspace --project-root "$LC_ROOT" --check --require-codex-cto
}

launcher_codex_cto_route() {
  local route config_args
  route="$(project_python_run "$LU_PYTHON" -c '
import sys

from lu_machinery.agent_runtime.codex_accounts import CODEX_SUBSCRIPTION_ACCOUNTS, resolve_codex_account_label
from lu_machinery.agent_runtime.codex_hook_probe import CTO_CODEX_SETTINGS, cto_codex_args
from lu_machinery.review.model_catalog import load_model_catalog

if resolve_codex_account_label(sys.argv[1]) not in CODEX_SUBSCRIPTION_ACCOUNTS:
    raise SystemExit(2)
route = load_model_catalog()["orchestrator_seats"]["codex"]["cto"]
settings = CTO_CODEX_SETTINGS
if (route["transport"], route["context_profile"], route["model_id"], route["effort"],
        route["auto_compact_limit_scope"], route["planning_limit_tokens"]) != (
        "native_codex", "native_codex_cto", settings["model"], settings["model_reasoning_effort"],
        settings["model_auto_compact_token_limit_scope"], 500_000):
    raise SystemExit(2)
print(route["model_id"], route["effort"], settings["model_auto_compact_token_limit"], *cto_codex_args())
' "$LC_CTO_ACCOUNT" 2>/dev/null)" || {
    launcher_error 'CTO_CODEX_ROUTE_UNCERTIFIED: this release requires the native Astra route on an explicit subscription account.'
    return 4
  }
  # Only the fixed, whitespace-free settings above. Preserve literal TOML quotes.
  read -r LC_MODEL LC_EFFORT LC_CTO_COMPACT_LIMIT config_args <<< "$route"
  read -r -a LC_CODEX_CTO_CONFIG <<< "$config_args"
}

launcher_codex_cto_instructions() {
  local instructions
  instructions="$(project_python_run "$LU_PYTHON" -c '
import sys
from pathlib import Path

from lu_machinery.driver_state import codex_cto_pinned_facts
from lu_machinery.lib.rules_core import toml_basic_string
from lu_machinery.session_supervisor import codex_cto_role, SupervisorError

try:
    workspace = Path(sys.argv[1])
    role = codex_cto_role(Path(sys.argv[2]), workspace)
    pinned = codex_cto_pinned_facts(workspace)
except (SupervisorError, ValueError):
    raise SystemExit(3)
print(toml_basic_string("\n\n".join((sys.stdin.read(), role, pinned))))
' "$LC_SESSION_ROOT" "$LC_CTO_ROLE_FILE" <<< "$LC_RULES_CORE")" || {
    launcher_error 'CTO_CODEX_ROLE_UNVERIFIED: a validated role file and pinned facts are required.'
    return 3
  }
  launcher_check_arg_length "developer_instructions=$instructions" 'CTO developer instructions'
  LC_CODEX_DEVELOPER_INSTRUCTIONS_ARGS=(-c "developer_instructions=$instructions")
  LC_CODEX_DEVELOPER_INSTRUCTIONS_READY=1
}

launcher_codex_cto_config() {
  if [ "${LEARN_UKRAINIAN_TRUSTED:-0}" != 1 ] \
    || [ -z "${LC_CTO_COMPACT_LIMIT:-}" ] \
    || [ "${LEARN_UKRAINIAN_AUTO_COMPACT_CAPACITY_TOKENS:-}" != "$LC_CTO_COMPACT_LIMIT" ]; then
    launcher_error 'CTO_CODEX_PROFILE_UNTRUSTED: a trusted native CTO context profile is required.'
    return 3
  fi
}

launcher_codex_cto_account_check() {
  local account_home
  LC_CTO_CODEX_BINARY="$(type -P -- codex)" || {
    launcher_error 'CTO_CODEX_CLI_UNAVAILABLE: native Codex is required.'
    return 3
  }
  account_home="$(project_python_run "$LU_PYTHON" -c '
import sys
from pathlib import Path
from lu_machinery.agent_runtime.codex_accounts import CodexAccountRefused
from lu_machinery.agent_runtime.codex_hook_probe import CtoCodexRefused, cto_codex_home

try:
    print(cto_codex_home(sys.argv[1], Path(sys.argv[2])))
except (CodexAccountRefused, CtoCodexRefused) as exc:
    raise SystemExit(str(exc))
' "$LC_CTO_ACCOUNT" "$LC_SESSION_ROOT")" || return 3
  export CODEX_HOME="$account_home"
}

launcher_codex_cto_preflight() {
  LC_CODEX_CANONICAL_ROOT="$LC_DURABLE_HELPER_ROOT"
  launcher_codex_assert_primary_on_main
  export PROJECT_DIR="$LC_SESSION_ROOT"
  # shellcheck source=scripts/lib/profile_resolver.sh
  source "$LC_MACHINERY_DIR/lib/profile_resolver.sh"
  if ! resolve_context_profile native_codex_cto "$LC_MODEL" cto; then
    launcher_error 'CTO_CODEX_PROFILE_UNTRUSTED: a trusted native CTO context profile is required.'
    return 3
  fi
  launcher_codex_cto_config || return 3
  export CODEX_SESSION=1
  LC_AUTH_SOURCE='codex-cli-oauth'
  LC_DRIVER_LEASE_ENABLED=1
  if [ "$LC_DRY_RUN" = 1 ]; then
    launcher_codex_cto_instructions || return 3
    printf '%s\n' 'LAUNCHER_DRY_RUN=1: would verify the selected Codex subscription and native hook trust'
    return 0
  fi
  launcher_codex_cto_account_check && launcher_codex_cto_verify_native || return 3
  # shellcheck source=scripts/lib/session_supervisor.sh
  source "$LC_MACHINERY_DIR/lib/session_supervisor.sh"
  # shellcheck disable=SC2034 # The supervisor checks this before replay.
  LC_CTO_REPLAY_SIGNATURE="$(session_supervisor_codex_cto_signature)" || {
    launcher_error 'CTO_CODEX_REPLAY_UNVERIFIED: the package launch intent could not be captured.'
    return 3
  }
  launcher_codex_cto_instructions || return 3
  local current_signature
  if ! current_signature="$(session_supervisor_codex_cto_signature)" || [ "$current_signature" != "$LC_CTO_REPLAY_SIGNATURE" ] \
    || { [ -n "${LC_CTO_EXPECTED_REPLAY_SIGNATURE:-}" ] && [ "$current_signature" != "$LC_CTO_EXPECTED_REPLAY_SIGNATURE" ]; }; then
    launcher_error 'CTO_CODEX_REPLAY_UNVERIFIED: the role or package launch intent changed.'
    return 3
  fi
  unset LC_CTO_EXPECTED_REPLAY_SIGNATURE
  launcher_codex_transport_probe
}

launcher_codex_cto_verify_native() {
  project_python_run "$LU_PYTHON" -c '
import sys
from pathlib import Path
from lu_machinery.agent_runtime.codex_hook_probe import CtoCodexRefused, verify_cto_codex

try:
    verify_cto_codex(sys.argv[1], Path(sys.argv[2]), sys.argv[3:])
except CtoCodexRefused as exc:
    raise SystemExit(str(exc))
' "$LC_CTO_CODEX_BINARY" "$LC_SESSION_ROOT" "${LC_CODEX_CTO_CONFIG[@]}"
}

launcher_adapter_validate() {
  if [ "${LC_CODEX_CTO:-0}" = 1 ]; then return 0; fi
  case "$LC_MODEL" in
    gpt-6.2-sol|gpt-6-luna) ;;
    *)
      launcher_error "Codex model $LC_MODEL rejected; approved models are gpt-6-luna, gpt-6.2-sol."
      exit 2
      ;;
  esac
  # Operator 2026-11-17 (model catalog models.gpt-6.2-sol.efforts): refused, never mapped.
  if [ "$LC_MODEL" = gpt-6.2-sol ]; then
    case "${LC_EFFORT:-}" in
      ''|medium|high) ;;
      *)
        launcher_error "gpt-6.2-sol does not offer effort '$LC_EFFORT'; offered: medium, high."
        exit 2
        ;;
    esac
  fi
  local forwarded
  for forwarded in "${LC_FORWARD_ARGS[@]}"; do
    case "$forwarded" in
      --model|--model=*|-m|-m?*)
        launcher_error 'Forwarded model overrides are forbidden; use --model before --.'
        exit 2
        ;;
      --fallback-model|--fallback-model=*|--agents|--agents=*)
        if [ "$LC_HARNESS" = claude-code ]; then
          launcher_error 'Forwarded model overrides are forbidden in the Codex Claude Code harness.'
          exit 2
        fi
        ;;
    esac
  done
  case "$LC_HARNESS" in codex|claude-code) ;; *) launcher_error 'Codex supports --harness codex|claude-code.'; exit 2 ;; esac
}

launcher_codex_resolve_canonical_root() {
  local current_worktree record canonical_root=""

  if [ -n "${CODEX_CANONICAL_REPO_ROOT:-}" ]; then
    # launcher_resolve_roots already validated the operator-set override and
    # made it the helper root (#9121).
    if [ "$(cd -P "$CODEX_CANONICAL_REPO_ROOT" 2>/dev/null && pwd)" != "$LC_DURABLE_HELPER_ROOT" ]; then
      launcher_error "CODEX_CANONICAL_REPO_ROOT was not validated as the helper root $LC_DURABLE_HELPER_ROOT."
      exit 1
    fi
    LC_CODEX_CANONICAL_ROOT="$LC_DURABLE_HELPER_ROOT"
    export CODEX_CANONICAL_REPO_ROOT="$LC_CODEX_CANONICAL_ROOT"
    return 0
  fi

  while IFS= read -r -d '' record; do
    case "$record" in
      worktree\ *) current_worktree="${record#worktree }" ;;
      'branch refs/heads/main')
        if [ -n "${current_worktree:-}" ] \
          && [ "$(git -C "$current_worktree" rev-parse --show-toplevel 2>/dev/null)" = "$current_worktree" ]; then
          canonical_root="$current_worktree"
          break
        fi
        ;;
    esac
  done < <(git -C "$LC_SESSION_ROOT" worktree list --porcelain -z)

  if [ -z "$canonical_root" ] \
    && [ "$(git -C "$LC_SESSION_ROOT" branch --show-current 2>/dev/null)" = main ]; then
    canonical_root="$LC_SESSION_ROOT"
  fi
  if [ -z "$canonical_root" ]; then
    if [ "$LC_DRY_RUN" = 1 ]; then
      # Dry-run is the hermetic probe surface: REPORT the missing canonical
      # checkout and continue with the session root so the would-exec argv can
      # still be validated (CI runners use detached checkouts — #5958 fix).
      echo "LAUNCHER_DRY_RUN=1: would resolve canonical main checkout (unresolved here)"
      canonical_root="$LC_SESSION_ROOT"
    else
      launcher_error "could not resolve a canonical main checkout for Codex."
      exit 1
    fi
  fi
  # Git follows a worktree-controlled `commondir`, so the checkout found above
  # could belong to another repository; its .venv runs below. Accept it only
  # when it resolves to the validated primary (#9121).
  if [ "$(project_primary_root_resolve "$canonical_root" 2>/dev/null)" != "$LC_DURABLE_HELPER_ROOT" ]; then
    launcher_error "canonical checkout $canonical_root does not belong to the validated primary $LC_DURABLE_HELPER_ROOT."
    exit 1
  fi

  LC_CODEX_CANONICAL_ROOT="$canonical_root"
  export CODEX_CANONICAL_REPO_ROOT="$LC_CODEX_CANONICAL_ROOT"
}

launcher_codex_assert_primary_on_main() {
  # The one project interpreter (R66) runs this machinery tree's assertion; the
  # canonical checkout is only its subject, never where its code comes from.
  local py
  if py="$(launcher_project_python 2>/dev/null)"; then
    if ! project_python_run "$py" -m "$LC_MACHINERY_PACKAGE.guardrails.assert_primary_on_main" \
        --cwd "$LC_CODEX_CANONICAL_ROOT" --quiet; then
      launcher_error "canonical primary checkout must be attached to main: $LC_CODEX_CANONICAL_ROOT"
      exit 1
    fi
  elif [ "$(git -C "$LC_CODEX_CANONICAL_ROOT" branch --show-current 2>/dev/null)" != main ]; then
    launcher_error "canonical checkout must be on main: $LC_CODEX_CANONICAL_ROOT"
    exit 1
  fi
}

launcher_codex_native_profile_preflight() {
  # Native Codex must supply a validated, trusted denominator before
  # SessionStart. The hook can observe the model too late to make a driver
  # lease safe on an ambiguous route.
  local deploy_failure_policy=fail
  launcher_codex_resolve_canonical_root
  launcher_codex_assert_primary_on_main
  export PROJECT_DIR="$LC_CODEX_CANONICAL_ROOT"

  # shellcheck source=scripts/lib/thread_rollover_link.sh
  source "$LC_MACHINERY_DIR/lib/thread_rollover_link.sh"
  clear_codex_launcher_rollover_env
  if [ "$LC_MODE" = interactive ]; then
    deploy_failure_policy="continue"
  fi
  if [ "$LC_DRY_RUN" != 1 ]; then
    bootstrap_codex_checkout "$LC_CODEX_CANONICAL_ROOT" "$LC_SESSION_ROOT" "$deploy_failure_policy" || exit $?
  fi

  # shellcheck source=scripts/lib/profile_resolver.sh
  source "$LC_MACHINERY_DIR/lib/profile_resolver.sh"
  # The profile resolver uses the one project interpreter (R66).
  if ! resolve_context_profile native_codex "$LC_MODEL"; then
    launcher_error "failed to resolve the native Codex context profile."
    exit 1
  fi
  export CODEX_SESSION=1
  if [ "$LC_MODE" = driver ] && [ "$LEARN_UKRAINIAN_TRUSTED" != 1 ]; then
    LC_DRIVER_LEASE_ENABLED=0
  fi
}

launcher_codex_transport_probe() {
  local py effort=medium
  if [ "${LC_CODEX_CTO:-0}" = 1 ]; then effort="$LC_EFFORT"; fi
  py="$(launcher_project_python)" || exit 3
  local probe=("$py" -m lu_machinery.orchestration.codex_transport_health probe --ttl-seconds "${CODEX_TRANSPORT_PROBE_TTL_SECONDS:-900}" --timeout-seconds "${CODEX_TRANSPORT_PROBE_TIMEOUT_SECONDS:-120}" --model "$LC_MODEL" --effort "$effort" --json)
  if [ "$LC_DRY_RUN" = 1 ]; then printf 'codex adapter: would probe '; printf '%q ' "${probe[@]}"; printf '\n'; return 0; fi
  if ! "${probe[@]}"; then
    launcher_error 'Codex transport is degraded; do not retry Codex, route this cycle through the external fleet/epic roster.'
    exit 5
  fi
}
launcher_adapter_preflight() {
  if [ "${LC_CODEX_CTO:-0}" = 1 ]; then launcher_codex_cto_preflight; return $?; fi
  if [ "$LC_HARNESS" = codex ]; then
    launcher_codex_native_profile_preflight
    LC_AUTH_SOURCE='codex-cli-oauth'
    launcher_require_binary codex 'Codex executable is unavailable.' 3 || exit $?
  else
    # shellcheck source=scripts/lib/codex_cc_route.sh
    source "$LC_MACHINERY_DIR/lib/codex_cc_route.sh"
    codex_cc_configure_route "$LC_MODEL" || exit $?
    LC_AUTH_SOURCE="$CODEX_CC_AUTH_SOURCE"
    launcher_require_binary claude 'Claude Code executable is unavailable for the Codex harness.' 3 || exit $?
  fi
  if [ "$LC_MODE" = driver ]; then launcher_codex_transport_probe; fi
  return 0
}
launcher_adapter_prelease() {
  if [ "$LC_HARNESS" != codex ] || [ "${LC_DRIVER_LEASE_ENABLED:-1}" != 1 ]; then
    return 0
  fi
  # The lease (which exports SESSION_STREAM_ID) is claimed after this check,
  # so pass the launcher's stream explicitly. Without it, every packet under
  # the bare `codex` namespace was skipped and the lane cold-started (#12567).
  local stream
  stream="$(launcher_selector_stream "$LC_EPIC")" || return 1
  # shellcheck source=scripts/lib/thread_rollover_link.sh
  source "$LC_MACHINERY_DIR/lib/thread_rollover_link.sh"
  if [ "${LC_CODEX_CTO:-0}" = 1 ]; then
    resolve_codex_pending_rollover "$LU_STATE_ROOT" "$SESSION_HANDOFF_AGENT" "$stream" codex \
      && verify_cto_start_receipt
    return $?
  fi
  if [ "$LC_DRY_RUN" = 1 ]; then
    # detect is read-only; a dry run reports the packet it would bind.
    resolve_codex_pending_rollover "$LC_CODEX_CANONICAL_ROOT" "$SESSION_HANDOFF_AGENT" "$stream" \
      || echo 'LAUNCHER_DRY_RUN=1: rollover preflight would refuse launch (exit 1)'
    return 0
  fi
  resolve_codex_pending_rollover "$LC_CODEX_CANONICAL_ROOT" "$SESSION_HANDOFF_AGENT" "$stream"
}
launcher_adapter_canary() {
  # CTO mints from its DB note after native SessionStart and transfer confirmation.
  if [ "${LC_CODEX_CTO:-0}" = 1 ]; then return 0; fi
  local py stream
  py="$(launcher_project_python)" || exit 3
  local cmd=("$py" -m lu_machinery.session_canary.codex_lane)
  if [ "$LC_DRY_RUN" = 1 ]; then echo 'codex adapter: would mint and bootstrap provider canary'; return 0; fi
  stream="$(launcher_selector_stream "$LC_EPIC")" || return 1
  "${cmd[@]}" mint --epic "$LC_EPIC" --stream "$stream" \
    && "${cmd[@]}" bootstrap --epic "$LC_EPIC" --stream "$stream"
}
launcher_adapter_exec() {
  local cmd
  if [ "$LC_HARNESS" = codex ]; then
    cmd=(
      codex --dangerously-bypass-approvals-and-sandbox --search
      -c 'tui.status_line=["model-with-reasoning","status","context-used","context-window-size","five-hour-limit","weekly-limit","git-branch","task-progress"]'
      -C "$LC_SESSION_ROOT" --model "$LC_MODEL"
      -c "model_reasoning_effort=$LC_EFFORT"
    )
    # AGENTS.md autoload does not carry the rules core; launcher_main put it in
    # the one developer_instructions setting (launcher_codex_developer_instructions).
    [ "${LC_CODEX_DEVELOPER_INSTRUCTIONS_READY:-0}" = 1 ] || { launcher_error 'developer_instructions setting not prepared.'; exit 1; }
    cmd+=(${LC_CODEX_DEVELOPER_INSTRUCTIONS_ARGS[@]+"${LC_CODEX_DEVELOPER_INSTRUCTIONS_ARGS[@]}"})
    if [ "${LC_CODEX_CTO:-0}" = 1 ]; then
      cmd[0]="${LC_CTO_CODEX_BINARY:-codex}"
      cmd=("${cmd[@]:0:1}" --strict-config --no-daemon "${LC_CODEX_CTO_CONFIG[@]}" "${cmd[@]:1}")
      if [ "$LC_DRY_RUN" = 1 ]; then
        # Neither stdout nor the generic exact-argv file may contain private role or pinned facts.
        local i
        for i in "${!cmd[@]}"; do
          if [[ "${cmd[i]}" == developer_instructions=* ]]; then cmd[i]='developer_instructions=<CTO policy>'; fi
        done
      fi
    fi
  else
    cmd=(claude --model "$LC_MODEL")
    # The one system-prompt addition, core first (launcher_claude_system_prompt).
    [ "${LC_CLAUDE_SYSTEM_PROMPT_READY:-0}" = 1 ] || { launcher_error 'system-prompt addition not prepared.'; exit 1; }
    cmd+=(${LC_CLAUDE_SYSTEM_PROMPT_ARGS[@]+"${LC_CLAUDE_SYSTEM_PROMPT_ARGS[@]}"})
  fi
  cmd+=("${LC_FORWARD_ARGS[@]}")
  if [ "$LC_DRY_RUN" = 1 ]; then printf 'LAUNCHER_DRY_RUN=1: credential_source=%s\nwould exec ' "$LC_AUTH_SOURCE"; launcher_print_argv "${cmd[@]}"; printf '\n'; return 0; fi
  launcher_exec_command "${cmd[@]}"
}
