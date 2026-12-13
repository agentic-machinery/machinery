#!/usr/bin/env bash
# Shared lifecycle for the public launcher estate. Provider adapters own every
# route, credential, endpoint, and binary decision; this file owns only the
# uniform public CLI and driver lifecycle.
#
# Wrappers load this file from the configured machinery runtime. The host
# binding supplies the product checkout, state directory and interpreter.
# Invocation metadata can refuse a launch, but cannot choose those bindings.

# Fixed arguments a public wrapper adds to its caller's argv: launcher options
# (the CTO lane) and leading provider arguments (the bio
# agent). A wrapper sets them after sourcing this file. Scope re-entry and
# supervisory successors replay the caller's argv alone, so the wrapper adds
# them exactly once (#9624). Sourcing resets them; arrays are never inherited.
unset LC_WRAPPER_LAUNCHER_ARGS LC_WRAPPER_PROVIDER_ARGS LC_WRAPPER_FIXED_EPIC
LC_WRAPPER_LAUNCHER_ARGS=()
LC_WRAPPER_PROVIDER_ARGS=()
# A lane wrapper may also name its fixed selector here; after parsing, any other
# lane is refused before side effects, whatever option spelling reached it (#12553).
LC_WRAPPER_FIXED_EPIC=''

# The machinery package directory: the parent of the directory this file was sourced
# from, as a physical path (directory symlinks resolved, so it is the same directory
# however the checkout was reached). A symlink to this file is not followed: its own
# directory supplies the helpers, as the sourced sibling paths always did. Sourced
# helpers come from here; neither the working directory nor any configured root can
# choose them. Prints the directory; fails when it cannot be entered.
launcher_machinery_dir() {
  (CDPATH='' cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")" 2>/dev/null && cd -P .. && pwd -P)
}

# Readonly once set. Sourcing this file again from the same place keeps the value; from
# another place it refuses. An inherited environment value is replaced, never trusted.
if ! _lc_machinery_dir="$(launcher_machinery_dir)" || [ -z "$_lc_machinery_dir" ]; then
  printf 'launcher: cannot resolve the machinery directory of %s\n' "${BASH_SOURCE[0]}" >&2
  unset _lc_machinery_dir
  return 1
fi
_lc_machinery_flags="$(declare -p LC_MACHINERY_DIR 2>/dev/null)" || _lc_machinery_flags=''
_lc_machinery_flags="${_lc_machinery_flags#declare -}"
_lc_machinery_flags="${_lc_machinery_flags%% *}"
if [[ "$_lc_machinery_flags" == *r* ]]; then
  if [ "$LC_MACHINERY_DIR" != "$_lc_machinery_dir" ]; then
    printf 'launcher: LC_MACHINERY_DIR is already %s; refusing a second machinery directory %s\n' \
      "$LC_MACHINERY_DIR" "$_lc_machinery_dir" >&2
    unset _lc_machinery_dir _lc_machinery_flags
    return 1
  fi
else
  readonly LC_MACHINERY_DIR="$_lc_machinery_dir"
fi
unset _lc_machinery_dir _lc_machinery_flags

# The machinery package's import name, which is also its directory name in checkout-relative
# paths: the name of this file's parent directory, from its unresolved location (design-v1
# amendment 1), never a resolved path. Module names handed to `python -m` or embedded programs are
# this name plus the known package-relative suffix. Readonly once set, like LC_MACHINERY_DIR.
if ! _lc_machinery_package="$(CDPATH='' cd -L -- "$(dirname -- "${BASH_SOURCE[0]}")/.." 2>/dev/null && pwd -L)" \
    || [ -z "${_lc_machinery_package##*/}" ]; then
  printf 'launcher: cannot resolve the machinery package of %s\n' "${BASH_SOURCE[0]}" >&2
  unset _lc_machinery_package
  return 1
fi
_lc_machinery_package="${_lc_machinery_package##*/}"
_lc_machinery_flags="$(declare -p LC_MACHINERY_PACKAGE 2>/dev/null)" || _lc_machinery_flags=''
_lc_machinery_flags="${_lc_machinery_flags#declare -}"
_lc_machinery_flags="${_lc_machinery_flags%% *}"
if [[ "$_lc_machinery_flags" =~ r ]]; then
  if [ "$LC_MACHINERY_PACKAGE" != "$_lc_machinery_package" ]; then
    printf 'launcher: LC_MACHINERY_PACKAGE is already %s; refusing a second machinery package %s\n' \
      "$LC_MACHINERY_PACKAGE" "$_lc_machinery_package" >&2
    unset _lc_machinery_package _lc_machinery_flags
    return 1
  fi
else
  readonly LC_MACHINERY_PACKAGE="$_lc_machinery_package"
fi
unset _lc_machinery_package _lc_machinery_flags

# Every Python child that runs machinery code starts through the shared module
# bootstrap: -I, and only this tree's package loaded by spec, so neither the cwd,
# PYTHONPATH nor any checkout root is on its import path (#100 R68).
# shellcheck source=scripts/lib/project_interpreter.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/project_interpreter.sh" || return 1

launcher_usage() {
  if [ "$LC_PROVIDER" = muse ]; then
    # shellcheck source=scripts/launchers/muse.sh
    source "$LC_MACHINERY_DIR/launchers/muse.sh"
    launcher_muse_usage
    return
  fi
  local name="start-${LC_PROVIDER}${LC_MODE:+-${LC_MODE}}.sh"
  local driver_mode provider_env example_three
  if [ "$LC_MODE" = "interactive" ]; then
    name="start-${LC_PROVIDER}.sh"
  fi
  case "${0##*/}" in
    start-claude-cto.sh|start-codex-cto.sh) name="${0##*/}" ;;
  esac
  driver_mode="  driver       Validates a certified model and lane, claims its lease, runs a
               semantic canary where available (otherwise reports not run),
               then injects the drive-epic binding."
  case "$LC_PROVIDER" in
    claude) provider_env='  Claude weekly cap: every Claude launch stops at 99% weekly used.
                             Opus is always blocked outside start-claude-cto.sh on epics:
                             that wrapper permits explicit CLI --model Opus without --force.
                             A defaulted Opus driver switches to claude-sonnet-5-5.
  LU_CLAUDE_CAP_OVERRIDE=1 Bypass only the 99% stop with an operator warning.
  LU_MONITOR_LOOPBACK      Monitor telemetry base URL. Unknown usage warns and allows launch.
                             Forwarded model, settings and fallback-model selectors are refused.
  CLAUDE_CODE_*            Claude Code session configuration (route-shaped values are cleared).' ;;
    codex) provider_env='  CODEX_CC_BASE_URL, CODEX_CC_AUTH_TOKEN
                             Approved local-proxy settings for --harness claude-code.' ;;
    gemini) provider_env='  AGY_*                    AGY-managed Gemini authentication and configuration.' ;;
  esac
  case "$LC_PROVIDER:$LC_MODE" in
    gemini:interactive) example_three='./start-gemini.sh --model gemini-4-hydrogen-medium' ;;
    *:driver) example_three="./${name} --epic devops"$'\n'"  ./${name} --epic infra --force" ;;
    *) example_three="./start-${LC_PROVIDER}-driver.sh --epic devops" ;;
  esac
  case "$name" in
    start-claude-cto.sh)
      example_three='./start-claude-cto.sh --epic epics --model claude-opus-5-5 --effort high'
      driver_mode="  driver       Validates a certified model and the epics lane, claims its lease,
               runs a semantic canary where available (otherwise reports not run),
               then injects the CTO binding (lu-driver-state --lane cto, cto skill)."
      ;;
    start-codex-cto.sh) example_three='./start-codex-cto.sh --epic epics --effort high' ;;
  esac
  cat <<EOF
Usage: ./${name} [OPTIONS] [PROMPT ...] [-- PROVIDER_ARGS ...]

Launch ${LC_PROVIDER} through the approved provider adapter. Use a -driver
entrypoint only for an epic-driving session; interactive launchers never claim leases.

Modes:
  interactive  Starts a provider session. --epic is rejected.
$driver_mode

Options:
  -h, --help                 Show this help and exit.
  --model MODEL              Provider model. Claude driver default: claude-opus-5-5[1m].
                             Gemini default: ${LC_GEMINI_DRIVER_MODEL} (only certified driver id).
                             Claude interactive: omit to use
                             project settings (Sonnet 5.5).
  --effort LEVEL             Session effort when supported (Claude Code/AGY --effort).
                             Gemini selects the matching model
                             variant; its driver requires medium and forbids forwarded
                             effort flags. Claude driver default: high. Otherwise omit
                             to keep last session selection. Other providers ignore.
  --harness HARNESS          Provider harness (default: ${LC_HARNESS}).
  --epic SELECTOR            Driver lane only; for example: devops or atlas.
  --force                    Driver only. Attributed operator release of a live
                             predecessor lease, then claim. Use when the previous
                             driver did not hand off. Live drivers must not pass it.
                             CTO wrappers reject it with exit 2.
  --governor SELECTOR        Codex driver only; one lease-free Sol cycle (AUTO allowed).
  --                         Pass all remaining arguments verbatim to the provider CLI.
                             For option-looking text, use a prompt such as 'Task: --flag'.

Environment:
  LAUNCHER_DRY_RUN=1         Validate the route and print a redacted exact would-exec argv.
  LAUNCHER_DRY_RUN_ARGV_FILE With dry-run, also write the exact NUL-separated argv here.
  LU_RULES_SEAT              Rules core seat: core or content (default: content for a
                             curriculum driver lane, else core). Exported to the session.
  LAUNCHER_MODEL             Default model when --model is omitted (Claude driver:
                             claude-opus-5-5[1m]; empty
                             for Claude interactive = project settings (Sonnet 5.5)).
  LAUNCHER_EFFORT            Default effort when --effort is omitted (Claude driver: high;
                             empty for Claude interactive = last session).
  LAUNCHER_HARNESS           Default harness when --harness is omitted.
$provider_env

EXIT CODES:
  0  Launch completed, help shown, or dry-run succeeded.
  1  Launch refused on a continuity precondition (rollover ambiguity or lease).
  2  Usage error (unknown flag, retired model, unsupported harness, or invalid selector).
  3  Required provider credential or executable is unavailable, or the
     product or helper checkout does not validate.
  4  Driver certification is missing or revoked.
  5  Provider transport is degraded; use the stated external-fleet disposition.
  6  Driver memory scope unavailable or unverifiable; no unbounded override.
  7  Claude launch refused by the weekly usage cap or the Opus block.

Examples:
  ./${name} --help
  LAUNCHER_DRY_RUN=1 ./${name} --model ${LC_MODEL:-MODEL}
  $example_three
EOF
  if [ "$LC_MODE" = "driver" ]; then
    cat <<'EOF'

Valid lane selectors:
  epics
  infra | harness | infra.fleet-comms
  devops | infra.devops
  atlas | practice-hub | atlas.practice
  practice
  hramatka | hramatka.lessons
  folk | seminars-folk
  bio | seminars-bio
  corpus | corpus-channels
EOF
  fi
}

launcher_error() {
  printf 'Error: %s\n' "$*" >&2
}

launcher_refuse_unclassified_provider_option() {
  # Driver mode cannot tell an unclassified option's value from caller text.
  # Guessing either way either gives the option the binding as its value or
  # sends the caller as a second prompt, so fail closed.
  launcher_error "unclassified provider option '$1' before '--'; put provider options after -- or attach its value as '$1=VALUE'."
}

# launcher_resolve_roots validates this interpreter before helpers run.
launcher_project_python() {
  if [ -z "${LU_PYTHON:-}" ]; then
    launcher_error 'missing_interpreter_binding: launcher host context is unavailable.'
    return 1
  fi
  printf '%s\n' "$LU_PYTHON"
}

# Apply launcher-control and credential cleanup only inside the child process.
# The supervisor keeps its inputs for scope re-entry and successor replay.
launcher_drop_unneeded_secrets() {
  local py variable
  LC_CHILD_ENV_COMMAND=(/usr/bin/env)
  while IFS= read -r -d '' variable; do
    case "$variable" in
      # LC_WORKSPACE_ROOT selects the workspace launch for this launcher only; the
      # provider and everything it starts (workers, other launchers) never inherit it.
      LAUNCHER_*=*|LC_WORKSPACE_ROOT=*) LC_CHILD_ENV_COMMAND+=(-u "${variable%%=*}") ;;
    esac
  done < <(/usr/bin/env -0)
  py="$(launcher_project_python)" || return 1
  # The sanitizer is this machinery tree's, through the module bootstrap; neither the cwd
  # nor an ambient PYTHONPATH selects it, and no import pin reaches the provider child.
  if ! project_python_run "$py" -m "${LC_MACHINERY_PACKAGE}.agent_runtime.env_sanitize" \
    --provider "$LC_PROVIDER" --check-helper; then
    launcher_error "could not drop unneeded API keys"
    return 1
  fi
  project_python_command "$py"
  LC_CHILD_ENV_COMMAND+=("${PROJECT_PYTHON_COMMAND[@]}" -m "${LC_MACHINERY_PACKAGE}.agent_runtime.env_sanitize"
    --provider "$LC_PROVIDER" --harness "${LC_HARNESS:-}")
  if [ "${LC_MODE:-}" = driver ]; then
    LC_CHILD_ENV_COMMAND+=(--driver-launcher)
  fi
  LC_CHILD_ENV_COMMAND+=(--exec)
}

launcher_require_binary() {
  local binary="$1"
  local error_message="$2"
  local exit_code="$3"

  if [ "$LC_DRY_RUN" = "1" ]; then
    printf 'LAUNCHER_DRY_RUN=1: would require binary %s\n' "$binary"
    return 0
  fi
  command -v "$binary" >/dev/null 2>&1 || {
    launcher_error "$error_message"
    return "$exit_code"
  }
}

# Dry-run argv printer shared by every adapter. Stdout shows each argument with
# the rules core replaced by a size placeholder; LAUNCHER_DRY_RUN_ARGV_FILE, when
# set, receives the exact NUL-separated argv the launch would exec.
launcher_print_argv() {
  local arg placeholder inner_toml=""
  placeholder="<rules-core seat=${LC_RULES_SEAT:-none} bytes=${LC_RULES_CORE_BYTES:-0}>"
  if [ -n "${LC_RULES_CORE_TOML:-}" ]; then
    inner_toml="${LC_RULES_CORE_TOML#\"}"
    inner_toml="${inner_toml%\"}"
  fi
  for arg in "$@"; do
    if [ -n "${LC_RULES_CORE:-}" ]; then
      arg="${arg//"$LC_RULES_CORE"/$placeholder}"
      if [ -n "${LC_RULES_CORE_TOML:-}" ]; then
        arg="${arg//"$LC_RULES_CORE_TOML"/$placeholder}"
        if [ -n "$inner_toml" ]; then
          arg="${arg//"$inner_toml"/$placeholder}"
        fi
      fi
    fi
    printf '%q ' "$arg"
  done
  if [ -n "${LAUNCHER_DRY_RUN_ARGV_FILE:-}" ]; then
    printf '%s\0' "$@" > "$LAUNCHER_DRY_RUN_ARGV_FILE"
  fi
}

# launcher_check_arg_length VALUE LABEL — refuse (exit 2) when VALUE reaches
# Linux MAX_ARG_STRLEN (32 pages per argv slot, its NUL byte included).
launcher_check_arg_length() {
  local value="$1" label="$2" limit bytes
  [ -n "$value" ] || return 0
  # MAX_ARG_STRLEN: 32 pages per argument (the whole argv slot), its NUL included.
  limit="$(getconf PAGESIZE)" && bytes="$(printf '%s' "$value" | wc -c)" || {
    launcher_error "refusing to launch: cannot measure the $label."
    exit 2
  }
  if [ "$bytes" -ge "$((limit * 32))" ]; then
    launcher_error "refusing to launch: the $label is $bytes bytes, over the $((limit * 32 - 1))-byte argument limit."
    exit 2
  fi
}

# launcher_arg_preceded_by_value_option INDEX — true when LC_FORWARD_ARGS[INDEX]
# could be consumed as the value of LC_FORWARD_ARGS[INDEX - 1].
launcher_arg_preceded_by_value_option() {
  local index="$1" previous
  [ "$index" -gt 0 ] || return 1
  previous="${LC_FORWARD_ARGS[index - 1]}"
  [[ "$previous" == -* && "$previous" != *=* ]] || return 1
  ! launcher_provider_option_arity "$previous" \
    || [[ "$LC_OPTION_ARITY" != boolean && "$LC_OPTION_ARITY" != optional ]]
}

# launcher_claude_system_prompt — Claude Code keeps only the last system-prompt
# addition it is given (#1589), so a caller's addition beside the launcher's
# drops the rules core. Runs before any deploy, lease or canary and sets
# LC_CLAUDE_SYSTEM_PROMPT_ARGS, the arguments the Claude adapters put before
# LC_FORWARD_ARGS. When the forwarded arguments hold exactly one provable inline
# addition (no other append-shaped argument, no literal --, and no option before
# it that may take it as its value), its value is rewritten in place to the core,
# a blank line, then the caller's text, so no forwarded element moves. Any other
# argv keeps main's behaviour: the core's own addition, then the caller's
# arguments unchanged; an addition the launcher cannot prove still loses the
# core there, as on main. A provable addition without a value, or an argv slot
# over the kernel's per-argument limit, refuses (exit 2).
# shellcheck disable=SC2034  # both results are read by launchers/claude.sh and codex.sh
launcher_claude_system_prompt() {
  local arg value index=0 found=-1 shaped=0 separator=0
  LC_CLAUDE_SYSTEM_PROMPT_ARGS=()
  for arg in ${LC_FORWARD_ARGS[@]+"${LC_FORWARD_ARGS[@]}"}; do
    case "$arg" in
      --append-system-prompt|--append-system-prompt=*) found="$index"; shaped=$((shaped + 1)) ;;
      --append-system-prompt-file*) shaped=$((shaped + 1)) ;;
      --) separator=1 ;;
    esac
    index=$((index + 1))
  done
  if [ "$shaped" != 1 ] || [ "$separator" = 1 ] || [ "$found" -lt 0 ] || launcher_arg_preceded_by_value_option "$found"; then
    found=-1
  fi
  if [ "$found" -lt 0 ]; then
    value="${LC_RULES_CORE:-}"
  else
    arg="${LC_FORWARD_ARGS[found]}"
    if [ "$arg" = --append-system-prompt ]; then
      if [ "$((found + 1))" -ge "${#LC_FORWARD_ARGS[@]}" ]; then
        launcher_error "refusing to launch: --append-system-prompt requires a value."
        exit 2
      fi
      found=$((found + 1))
      value="${LC_FORWARD_ARGS[found]}"
    else
      value="${arg#*=}"
    fi
    if [ -n "${LC_RULES_CORE:-}" ]; then value="$LC_RULES_CORE"$'\n\n'"$value"; fi
    if [ "$arg" != --append-system-prompt ]; then value="--append-system-prompt=$value"; fi
  fi
  launcher_check_arg_length "$value" 'system-prompt addition'
  if [ "$found" -lt 0 ]; then
    if [ -n "$value" ]; then LC_CLAUDE_SYSTEM_PROMPT_ARGS=(--append-system-prompt "$value"); fi
  else
    LC_FORWARD_ARGS[found]="$value"
  fi
  LC_CLAUDE_SYSTEM_PROMPT_READY=1
}

# launcher_codex_developer_instructions — Codex keeps only the last
# -c/--config developer_instructions=... override it is given, so a caller's
# setting after the launcher's drops the rules core (sibling of #1559). Runs
# before any deploy, lease or canary and sets LC_CODEX_DEVELOPER_INSTRUCTIONS_ARGS.
# Follows #1559's ruling C: when LC_FORWARD_ARGS holds exactly one provable
# developer_instructions setting (no other developer_instructions-shaped config,
# no literal --, and no option before its flag that may take it as its value),
# its value is rewritten in place to "<core>\n\n<caller>" as one TOML basic
# string so no forwarded element moves. Any other argv keeps main's behaviour:
# the core's own -c developer_instructions=... first, then LC_FORWARD_ARGS
# unchanged. A provable setting with no =value, or an argv slot at or over the
# kernel per-argument limit, refuses (exit 2) before any side effect.
# shellcheck disable=SC2034  # both results are read by launchers/codex.sh
launcher_codex_developer_instructions() {
  local arg payload kind raw prefix v_idx slot py merged_out merged_toml merge_rc
  local index=0 found=-1 value_index=-1 shaped=0 separator=0
  local found_prefix="" found_has_eq=0 found_raw=""
  local count="${#LC_FORWARD_ARGS[@]}"
  LC_CODEX_DEVELOPER_INSTRUCTIONS_ARGS=()
  while [ "$index" -lt "$count" ]; do
    arg="${LC_FORWARD_ARGS[index]}"
    payload=""
    prefix=""
    v_idx=-1
    case "$arg" in
      --)
        separator=1
        ;;
      -c|--config)
        if [ "$((index + 1))" -lt "$count" ]; then
          payload="${LC_FORWARD_ARGS[index + 1]}"
          v_idx=$((index + 1))
        fi
        ;;
      --config=*)
        prefix='--config='
        payload="${arg#--config=}"
        v_idx="$index"
        ;;
      -c=*)
        prefix='-c='
        payload="${arg#-c=}"
        v_idx="$index"
        ;;
      -c?*)
        prefix='-c'
        payload="${arg#-c}"
        v_idx="$index"
        ;;
    esac
    if [ "$v_idx" -ge 0 ] && [[ "$payload" == *developer_instructions* ]]; then
      py="$(launcher_project_python)" || { rules_core_refuse "key classification failed"; exit 1; }
      kind="$(rules_core_classify_codex_payload "$py" "$payload")" || { rules_core_refuse "key classification failed"; exit 1; }
      case "$kind" in
        setting)
          found="$index"
          value_index="$v_idx"
          found_prefix="$prefix"
          found_has_eq=1
          found_raw="${payload#*=}"
          shaped=$((shaped + 1))
          ;;
        missing_value)
          found="$index"
          value_index="$v_idx"
          found_prefix="$prefix"
          found_has_eq=0
          found_raw=""
          shaped=$((shaped + 1))
          ;;
        subkey)
          shaped=$((shaped + 1))
          ;;
      esac
    fi
    index=$((index + 1))
  done
  if [ "$shaped" != 1 ] || [ "$separator" = 1 ] || [ "$found" -lt 0 ] || launcher_arg_preceded_by_value_option "$found"; then
    found=-1
  fi
  if [ "$found" -ge 0 ]; then
    if [ "$found_has_eq" != 1 ]; then
      launcher_error "refusing to launch: developer_instructions requires a value."
      exit 2
    fi
    if [ -n "${LC_RULES_CORE:-}" ]; then
      py="$(launcher_project_python)" || { rules_core_refuse "TOML encoding failed"; exit 1; }
      merge_rc=0
      merged_out="$(rules_core_merge_toml "$py" "$found_raw")" || merge_rc=$?
      if [ "$merge_rc" -eq 3 ]; then
        found=-1
      elif [ "$merge_rc" -ne 0 ]; then
        rules_core_refuse "TOML encoding failed"
        exit 1
      else
        LC_RULES_CORE_TOML="${merged_out%%$'\n'*}"
        merged_toml="${merged_out#*$'\n'}"
        slot="${found_prefix}developer_instructions=${merged_toml}"
        launcher_check_arg_length "$slot" 'developer_instructions setting'
        LC_FORWARD_ARGS[value_index]="$slot"
      fi
    else
      launcher_check_arg_length "${LC_FORWARD_ARGS[value_index]}" 'developer_instructions setting'
    fi
  fi
  if [ "$found" -lt 0 ] && [ -n "${LC_RULES_CORE:-}" ]; then
    if LC_RULES_CORE_TOML="$(rules_core_toml "$(launcher_project_python)")"; then
      slot="developer_instructions=$LC_RULES_CORE_TOML"
      launcher_check_arg_length "$slot" 'developer_instructions setting'
      LC_CODEX_DEVELOPER_INSTRUCTIONS_ARGS=(-c "$slot")
    else
      rules_core_refuse "TOML encoding failed"
      exit 1
    fi
  fi
  LC_CODEX_DEVELOPER_INSTRUCTIONS_READY=1
}

# Every seat starts with the rules core (scripts/lib/rules_core.sh). A driver on
# a curriculum lane is a content seat and also gets the curriculum addendum. An
# absent or unreadable core refuses the launch (exit 1), naming the path.
launcher_load_rules_core() {
  local lane=""
  LC_RULES_CORE_TOML=""
  if [ ! -r "$LC_MACHINERY_DIR/lib/rules_core.sh" ]; then
    launcher_error "refusing to launch ${LC_PROVIDER}: rules core unavailable ($LC_MACHINERY_DIR/lib/rules_core.sh is missing)."
    exit 1
  fi
  # shellcheck source=scripts/lib/rules_core.sh
  source "$LC_MACHINERY_DIR/lib/rules_core.sh"
  if [ "$LC_MODE" = driver ] && [ "$LC_GOVERNOR" = 0 ]; then
    lane="$LC_EPIC"
  fi
  local py
  py="$(launcher_project_python)" || exit 1
  rules_core_load "$py" "$lane" "$LC_PROVIDER" || exit 1
  if [ -n "$LC_RULES_CORE" ] && [ "$LC_DRY_RUN" = 1 ]; then
    printf 'launcher: rules core seat=%s bytes=%s\n' "$LC_RULES_SEAT" "$LC_RULES_CORE_BYTES"
  fi
}

launcher_clear_foreign_route_state() {
  # A route-shaped value inherited by a public launcher is foreign. Adapters set
  # their own process-scoped values only after this cleanup; credentials with
  # provider-specific names remain available for adapter selection.
  unset ANTHROPIC_BASE_URL ANTHROPIC_AUTH_TOKEN ANTHROPIC_API_KEY
  unset ANTHROPIC_MODEL ANTHROPIC_DEFAULT_OPUS_MODEL ANTHROPIC_DEFAULT_SONNET_MODEL
  unset ANTHROPIC_DEFAULT_HAIKU_MODEL ANTHROPIC_DEFAULT_FABLE_MODEL
  unset CLAUDE_CODE_SUBAGENT_MODEL CLAUDE_CODE_EFFORT_LEVEL
  unset CLAUDE_CODE_MAX_CONTEXT_TOKENS CLAUDE_CODE_AUTO_COMPACT_WINDOW
  unset CLAUDE_CODE_API_KEY_HELPER_TTL_MS API_TIMEOUT_MS
  # Provider-selector switches (Bedrock/Vertex/Foundry/Mantle/AWS) must not
  # survive into an alternate Claude-Code route — settings env can also pin
  # them, which the route guard refuses separately.
  unset CLAUDE_CODE_USE_BEDROCK CLAUDE_CODE_USE_VERTEX CLAUDE_CODE_USE_FOUNDRY
  unset CLAUDE_CODE_USE_MANTLE CLAUDE_CODE_USE_ANTHROPIC_AWS
  unset LEARN_UKRAINIAN_TRANSPORT LEARN_UKRAINIAN_REQUESTED_PROFILE_ID
  unset LEARN_UKRAINIAN_CLAUDEX_MANAGED_LAUNCH LEARN_UKRAINIAN_KIMICC_MANAGED_LAUNCH
}

launcher_export_git_identity() {
  local py identity name email
  py="$(launcher_project_python)" || return 3
  identity="$(project_python_run "$py" -m "$LC_MACHINERY_PACKAGE.lib.git_identity" "$LC_PROVIDER" "${LC_MODEL:-}")" || return 3
  IFS=$'\t' read -r name email <<< "$identity"
  export GIT_AUTHOR_NAME="$name" GIT_COMMITTER_NAME="$name"
  export GIT_AUTHOR_EMAIL="$email" GIT_COMMITTER_EMAIL="$email"
}

launcher_defaults() {
  case "$LC_PROVIDER" in
    claude)
      # Driver seats the orchestrator on Opus 5.5 with the 1M window (operator
      # 2026-09-22); effort defaults to high below. Interactive leaves model to
      # project settings (Sonnet 5.5) and effort to the session selection.
      if [ "$LC_MODE" = driver ]; then
        LC_MODEL="${LAUNCHER_MODEL:-claude-opus-5-5[1m]}"
        # The cap guard may swap only a defaulted Opus seat, never an explicit one.
        if [ -z "${LAUNCHER_MODEL:-}" ]; then LC_CLAUDE_MODEL_DEFAULTED=1; fi
      else
        LC_MODEL="${LAUNCHER_MODEL:-}"
      fi
      LC_HARNESS="${LAUNCHER_HARNESS:-claude-code}"
      ;;
    codex)
      LC_MODEL="${LAUNCHER_MODEL:-gpt-6.2-sol}"
      LC_HARNESS="${LAUNCHER_HARNESS:-codex}"
      ;;
    gemini)
      LC_MODEL="${LAUNCHER_MODEL:-$LC_GEMINI_DRIVER_MODEL}"
      LC_HARNESS="${LAUNCHER_HARNESS:-agy}"
      ;;
    muse)
      LC_MODEL="${LAUNCHER_MODEL-muse-wonder-full-1.0}"
      LC_HARNESS="${LAUNCHER_HARNESS:-muse}"
      ;;
    *) launcher_error "unknown provider '$LC_PROVIDER'"; exit 2 ;;
  esac
  LC_EFFORT="${LAUNCHER_EFFORT:-}"
  if [ "$LC_PROVIDER" = muse ] && [ -z "$LC_EFFORT" ]; then LC_EFFORT=high; fi
  if [ "$LC_PROVIDER" = codex ] && [ -z "$LC_EFFORT" ]; then
    # Operator 2026-09-22: Sol's seat is high, including the ordinary launcher.
    LC_EFFORT=high
  fi
  if [ "$LC_PROVIDER" = claude ] && [ "$LC_MODE" = driver ] && [ -z "$LC_EFFORT" ]; then
    # Opus 5.5 API default is medium; orchestrating seats run at high.
    LC_EFFORT=high
  fi
  LC_DRY_RUN="${LAUNCHER_DRY_RUN:-0}"
  LC_EPIC=""
  LC_GOVERNOR="0"
  LC_DRIVER_FORCE=0
  LC_DRIVER_LEASE_CLAIMED=0
  LC_MODEL_CLI=0
  LC_FORWARD_ARGS=()
  LC_CALLER_PROMPT_ARGS=()
  LC_CALLER_PROMPT_INDICES=()
  LC_PROVIDER_ARGS=()
  LC_POST_SEPARATOR_INDEX=-1
  # shellcheck disable=SC2034  # read by launchers/claude.sh and codex.sh
  LC_CLAUDE_SYSTEM_PROMPT_READY=0
  # shellcheck disable=SC2034
  LC_CLAUDE_SYSTEM_PROMPT_ARGS=()
  # shellcheck disable=SC2034
  LC_CODEX_DEVELOPER_INSTRUCTIONS_READY=0
  # shellcheck disable=SC2034
  LC_CODEX_DEVELOPER_INSTRUCTIONS_ARGS=()
}

launcher_need_value() {
  if [ -z "${2:-}" ]; then
    launcher_error "$1 requires a value; run --help."
    exit 2
  fi
}

launcher_drop_force_from_successor_args() {
  # --force is a one-shot operator takeover. Supervisory successor execs replay
  # LC_DRIVER_ORIGINAL_ARGS; leaving launcher --force there can evict a later
  # legitimate holder (#8229 CF). Provider args after `--` are forwarded
  # verbatim and must keep a literal --force.
  local arg past_dd=0
  local -a kept=()
  for arg in "${LC_DRIVER_ORIGINAL_ARGS[@]+"${LC_DRIVER_ORIGINAL_ARGS[@]}"}"; do
    if [ "$past_dd" = "1" ]; then
      kept+=("$arg")
      continue
    fi
    if [ "$arg" = "--" ]; then
      past_dd=1
      kept+=("$arg")
      continue
    fi
    [ "$arg" = "--force" ] && continue
    kept+=("$arg")
  done
  if [ "${#kept[@]}" -gt 0 ]; then
    LC_DRIVER_ORIGINAL_ARGS=("${kept[@]}")
  else
    LC_DRIVER_ORIGINAL_ARGS=()
  fi
}

launcher_parse() {
  while [ "$#" -gt 0 ]; do
    if [ "$LC_PROVIDER" = muse ] && [ "$1" = --dry-run ]; then
      LC_DRY_RUN=1
      shift
      continue
    fi
    case "$1" in
      -h|--help)
        launcher_usage
        exit 0
        ;;
      --)
        LC_POST_SEPARATOR_INDEX="${#LC_FORWARD_ARGS[@]}"
        shift
        while [ "$#" -gt 0 ]; do
          LC_FORWARD_ARGS+=("$1")
          LC_PROVIDER_ARGS+=("$1")
          shift
        done
        ;;
      --model)
        launcher_need_value "$1" "${2:-}"
        LC_MODEL="$2"; LC_CLAUDE_MODEL_DEFAULTED=0; LC_MODEL_CLI=1
        shift 2
        ;;
      --model=*) LC_MODEL="${1#*=}"; LC_CLAUDE_MODEL_DEFAULTED=0; LC_MODEL_CLI=1; shift ;;
      --effort)
        launcher_need_value "$1" "${2:-}"
        LC_EFFORT="$2"
        shift 2
        ;;
      --effort=*) LC_EFFORT="${1#*=}"; shift ;;
      --harness)
        launcher_need_value "$1" "${2:-}"
        LC_HARNESS="$2"
        shift 2
        ;;
      --harness=*) LC_HARNESS="${1#*=}"; shift ;;
      --epic)
        launcher_need_value "$1" "${2:-}"
        LC_EPIC="$2"
        shift 2
        ;;
      --epic=*) LC_EPIC="${1#*=}"; shift ;;
      --force) LC_DRIVER_FORCE=1; shift ;;
      --governor)
        # Preserve the historical `--governor --help` form: help is a launcher
        # request, not a selector named "--help".
        if [ "${2:-}" = "-h" ] || [ "${2:-}" = "--help" ]; then
          shift
          continue
        fi
        launcher_need_value "$1" "${2:-}"
        LC_GOVERNOR="1"
        LC_EPIC="$2"
        shift 2
        ;;
      --governor=*) LC_GOVERNOR="1"; LC_EPIC="${1#*=}"; shift ;;
      -*)
        # A driver selector consumes the first positional argument. Preserve
        # the former driver's compatibility contract by forwarding subsequent
        # provider flags, while still rejecting unknown launcher flags before
        # a selector has been supplied. CTO wrappers inject their selector, so
        # they always reject unknown flags; their provider flags follow `--`.
        if [ "$LC_MODE" = "driver" ] && [ -n "$LC_EPIC" ]; then
          case "${0##*/}" in
            start-claude-cto.sh|start-codex-cto.sh) ;;
            *)
              LC_FORWARD_ARGS+=("$1"); shift; continue
              ;;
          esac
        fi
        launcher_error "unknown launcher flag '$1'; run --help."
        exit 2
        ;;
      *)
        if [ "$LC_MODE" = "driver" ] && [ -z "$LC_EPIC" ]; then
          LC_EPIC="$1"
        else
          LC_CALLER_PROMPT_INDICES+=("${#LC_FORWARD_ARGS[@]}")
          LC_FORWARD_ARGS+=("$1")
          LC_CALLER_PROMPT_ARGS+=("$1")
        fi
        shift
        ;;
    esac
  done
}

launcher_normalize_model() {
  # Claude omits --model unless asked (interactive and driver). Short aliases
  # normalize to roster identifiers when a model is provided.
  case "$LC_PROVIDER:$LC_MODEL" in
    claude:fable) LC_MODEL='claude-fable-5-1' ;;
    claude:fable-5) LC_MODEL='claude-fable-5' ;;
    claude:sonnet) LC_MODEL='claude-sonnet-5-5' ;;
    claude:opus|claude:opus-5-5|claude:opus-5.5) LC_MODEL='claude-opus-5-5[1m]' ;;
    claude:opus-5) LC_MODEL='claude-opus-5' ;;
  esac
  if [ -n "$LC_MODEL" ]; then
    local py
    py="$(launcher_project_python)" || exit 2
    project_python_run "$py" -m "$LC_MACHINERY_PACKAGE.review.model_catalog" \
      --check-retired-model "$LC_MODEL" || exit 2
  fi
}

launcher_normalize_effort() {
  if [ "$LC_PROVIDER" = muse ]; then
    case "$LC_EFFORT" in
      none|minimal|low|medium|high|xhigh|max|ultra) return 0 ;;
      *) launcher_error 'MUSE_EFFORT_UNSUPPORTED'; exit 2 ;;
    esac
  fi
  # Claude Code accepts low|medium|high|xhigh|max (and future levels). Empty
  # means "do not inject --effort" so the last session effort is kept.
  if [ -z "${LC_EFFORT:-}" ]; then
    return 0
  fi
  case "$LC_EFFORT" in
    low|medium|high|xhigh|max) ;;
    *)
      launcher_error "unknown --effort '$LC_EFFORT' (expected low|medium|high|xhigh|max)."
      exit 2
      ;;
  esac
  [ "$LC_PROVIDER" = gemini ] || return 0
  # AGY offers each Gemini model as low|medium|high variants and refuses an
  # --effort that names another variant. Before any side effect, an effort
  # selects the variant of the default model; it never replaces a model the
  # caller chose (--model or LAUNCHER_MODEL) and never names a variant AGY lacks.
  case "$LC_EFFORT" in
    low|medium|high) ;;
    *) launcher_error "effort '$LC_EFFORT' is not offered for Gemini (AGY variants: low|medium|high)."; exit 2 ;;
  esac
  case "$LC_MODEL" in
    *-low|*-medium|*-high)
      [ "${LC_MODEL##*-}" != "$LC_EFFORT" ] || return 0
      if [ "${LC_MODEL_CLI:-0}" = 1 ] || [ -n "${LAUNCHER_MODEL:-}" ]; then
        launcher_error "effort '$LC_EFFORT' conflicts with the chosen model '$LC_MODEL'; choose ${LC_MODEL%-*}-$LC_EFFORT or drop the effort."
        exit 2
      fi
      LC_MODEL="${LC_MODEL%-*}-$LC_EFFORT"
      ;;
  esac
}

# Git's repository-local environment (`git rev-parse --local-env-vars`): each
# one redirects which repository a git call, or a helper that asks git, sees.
LC_GIT_LOCAL_ENV_VARS=(
  GIT_ALTERNATE_OBJECT_DIRECTORIES GIT_CONFIG GIT_CONFIG_PARAMETERS
  GIT_CONFIG_COUNT GIT_OBJECT_DIRECTORY GIT_DIR GIT_WORK_TREE
  GIT_IMPLICIT_WORK_TREE GIT_GRAFT_FILE GIT_INDEX_FILE GIT_NO_REPLACE_OBJECTS
  GIT_REPLACE_REF_BASE GIT_PREFIX GIT_SHALLOW_FILE GIT_COMMON_DIR
)

# The validated product is the default session root. The installed CTO
# launcher takes its session root from the explicitly selected workspace.
launcher_resolve_product_root() {
  if [ -n "${LC_WORKSPACE_ROOT:-}" ]; then
    launcher_resolve_workspace_root
    return
  fi
  if [ "${0##*/}" = start-claude-cto.sh ] \
    && [ "$(CDPATH='' cd -P -- "$(dirname -- "$0")" 2>/dev/null && pwd -P)" = "$LC_MACHINERY_DIR" ]; then
    launcher_error "LC_WORKSPACE_ROOT_REQUIRED: the package CTO launcher runs only from the CTO workspace; set LC_WORKSPACE_ROOT (lu-start-cto exports it). A product checkout keeps its own start-claude-cto.sh."
    return 1
  fi
  LC_ROOT="$LU_PRODUCT_ROOT"
}

# Only the installed CTO driver runs from a workspace. It must start from
# a physical directory outside Git so the CLI and driver state share one cwd.
launcher_resolve_workspace_root() {
  local workspace="$LC_WORKSPACE_ROOT" physical wrapper_dir cwd
  if [ "${LC_CODEX_CTO:-0}" != 1 ]; then
    if [ "${0##*/}" != start-claude-cto.sh ] || [ "${LC_PROVIDER:-}" != claude ] || [ "${LC_MODE:-}" != driver ] \
      || ! wrapper_dir="$(CDPATH='' cd -P -- "$(dirname -- "$0")" 2>/dev/null && pwd -P)" \
      || [ "$wrapper_dir" != "$LC_MACHINERY_DIR" ]; then
      launcher_error "LC_WORKSPACE_ROOT_UNSUPPORTED: only the installed package's start-claude-cto.sh runs from a workspace; unset LC_WORKSPACE_ROOT for ${0##*/}."
      return 1
    fi
  fi
  case "$workspace" in
    /*) ;;
    *) launcher_error "LC_WORKSPACE_ROOT_INVALID: must be an absolute path: $workspace"; return 1 ;;
  esac
  if ! physical="$(_project_physical_dir "$workspace")" || [ "$physical" != "$workspace" ] || [ "$physical" = / ]; then
    launcher_error "LC_WORKSPACE_ROOT_INVALID: must name an existing directory by its physical path (no symlink, dot segment or trailing slash), not /: $workspace"
    return 1
  fi
  if ! cwd="$(_project_physical_dir .)" || [ "$cwd" != "$physical" ]; then
    local project_provider=Claude
    if [ "${LC_CODEX_CTO:-0}" = 1 ]; then project_provider=Codex; fi
    launcher_error "LC_WORKSPACE_ROOT_CWD: run the CTO from its workspace (cd $physical first); the working directory is $project_provider's project directory."
    return 1
  fi
  LC_ROOT="$physical"
  export LC_WORKSPACE_ROOT="$physical"
}

# Resolve the host binding before any launch side effect. The product checkout
# and state root are independent of the directory from which the agent runs.
launcher_resolve_roots() {
  local worktree_root="" main_root=""
  unset "${LC_GIT_LOCAL_ENV_VARS[@]}"
  if [ -n "${LC_WORKSPACE_ROOT:-}" ]; then
    project_host_context --directory "$LC_WORKSPACE_ROOT" --outside-checkout || exit 3
  else
    project_host_context --directory "${LC_ROOT:-.}" || exit 3
  fi
  launcher_resolve_product_root || exit 3
  if [ -z "${LC_WORKSPACE_ROOT:-}" ] && [ "$main_root" = "$LU_PRODUCT_ROOT" ]; then
    LC_ROOT="$worktree_root"
  fi

  LC_SESSION_ROOT="$LC_ROOT"
  LC_DURABLE_HELPER_ROOT="$LU_PRIMARY_REPO_ROOT"
  if [ "${LC_PROVIDER:-}" = codex ] && [ "${LC_CODEX_CTO:-0}" != 1 ]; then
    # Codex's canonical checkout is a property of its target, not its runtime.
    if [ -n "${CODEX_CANONICAL_REPO_ROOT:-}" ]; then
      LC_DURABLE_HELPER_ROOT="$(launcher_canonical_override_root "$CODEX_CANONICAL_REPO_ROOT")" || exit 1
    else
      LC_DURABLE_HELPER_ROOT="$LU_PRODUCT_ROOT"
    fi
  fi
  if [ -n "${LC_WORKSPACE_ROOT:-}" ]; then
    if [[ "$LU_STATE_ROOT" = "$LC_ROOT" || "$LU_STATE_ROOT" = "$LC_ROOT/"* ]]; then
      launcher_error 'invalid_workspace: the state root is inside the workspace.'
      exit 3
    fi
    if [ "${LC_CODEX_CTO:-0}" != 1 ] && ! "$LU_PYTHON" -I -c '
import os
import sys
from pathlib import Path

workspace = Path(sys.argv[1])
config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude").resolve()
if config.is_relative_to(workspace):
    raise SystemExit("invalid_workspace: CLAUDE_CONFIG_DIR selects account settings inside the workspace")
' "$LC_ROOT"; then
      exit 3
    fi
  fi
  export LC_SESSION_ROOT LC_DURABLE_HELPER_ROOT
}

# Prints the physical path of an operator-named primary checkout, or explains
# on stderr why it is not one: it must share this worktree's Git common
# directory, be that repository's primary (its git dir IS the common dir, so a
# linked worktree does not qualify; nor does a directory that reaches another
# checkout's `.git`) and have `main` checked out. When the common directory
# records `core.worktree`, the override must be that directory.
#
# Residual (#9121): a `--separate-git-dir` primary is a plain gitfile
# (`gitdir: <common>`) and Git records no back-pointer to it, so a second
# directory holding a copy of that gitfile is locally indistinguishable from
# the primary unless `core.worktree` is set (Git does not set it by default).
# This is the same class as the forged-fake-primary residual in
# project_interpreter.sh. The override is operator-set environment, like PATH:
# an operator who sets CODEX_CANONICAL_REPO_ROOT vouches for that directory.
# Pinned by test_override_copied_separate_git_dir_gitfile_residual.
launcher_canonical_override_root() {
  local root common own_common own_git recorded
  root="$(cd -P "$1" 2>/dev/null && pwd)" || {
    launcher_error "CODEX_CANONICAL_REPO_ROOT is not a directory: $1"
    return 1
  }
  common="$(git -C "$LC_ROOT" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)" \
    && common="$(cd -P "$common" 2>/dev/null && pwd)" || common=""
  own_common="$(git -C "$root" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)" \
    && own_common="$(cd -P "$own_common" 2>/dev/null && pwd)" || own_common=""
  if [ -n "$common" ] && [ "$own_common" = "$common" ] \
    && recorded="$(git --git-dir="$common" config --get core.worktree 2>/dev/null)"; then
    # A relative core.worktree is relative to the Git directory.
    case "$recorded" in
      /*) ;;
      *) recorded="$common/$recorded" ;;
    esac
    if [ "$(cd -P "$recorded" 2>/dev/null && pwd)" != "$root" ]; then
      launcher_error "CODEX_CANONICAL_REPO_ROOT is not the core.worktree Git records ($recorded): $root"
      return 1
    fi
  fi
  if [ -z "$common" ] || [ "$own_common" != "$common" ] \
    || [ "$(git -C "$root" rev-parse --show-toplevel 2>/dev/null)" != "$root" ]; then
    launcher_error "CODEX_CANONICAL_REPO_ROOT is not a checkout of this Git common directory."
    return 1
  fi
  own_git="$(git -C "$root" rev-parse --absolute-git-dir 2>/dev/null)" \
    && own_git="$(cd -P "$own_git" 2>/dev/null && pwd)" || own_git=""
  if [ "$own_git" != "$common" ]; then
    launcher_error "CODEX_CANONICAL_REPO_ROOT is a linked worktree, not the primary checkout: $root"
    return 1
  fi
  # A lookalike reaches the real `<primary>/.git` through a symlink or a
  # gitfile; Git can already name that primary, so only it qualifies.
  if [ -L "$root/.git" ] \
    || { [ "$(basename "$common")" = .git ] && [ "$(dirname "$common")" != "$root" ]; }; then
    launcher_error "CODEX_CANONICAL_REPO_ROOT borrows another checkout's .git: $root"
    return 1
  fi
  if [ "$(git -C "$root" branch --show-current 2>/dev/null)" != main ]; then
    launcher_error "canonical checkout must be on main: $root"
    return 1
  fi
  printf '%s\n' "$root"
}

launcher_validate_mode() {
  if [ "$LC_MODE" = "interactive" ]; then
    if [ -n "$LC_EPIC" ]; then
      launcher_error "interactive launchers reject --epic; use start-${LC_PROVIDER}-driver.sh."
      exit 2
    fi
    if [ "$LC_DRIVER_FORCE" = "1" ]; then
      launcher_error "interactive launchers reject --force; use start-${LC_PROVIDER}-driver.sh --epic SELECTOR --force."
      exit 2
    fi
    if [ "$LC_GOVERNOR" = "1" ]; then
      launcher_error "--governor is available only on start-codex-driver.sh."
      exit 2
    fi
    return
  fi

  if [ "$LC_GOVERNOR" = "1" ]; then
    if [ "$LC_PROVIDER" != "codex" ]; then
      launcher_error "--governor is available only on start-codex-driver.sh."
      exit 2
    fi
    if [ -z "$LC_EPIC" ]; then
      launcher_error "--governor requires a selector or AUTO."
      exit 2
    fi
    if [ "$LC_EPIC" != "AUTO" ] && ! launcher_selector_resolve "$LC_EPIC" >/dev/null; then
      launcher_error "unknown lane selector '$LC_EPIC'."
      launcher_selector_help >&2
      exit 2
    fi
    if [ "$LC_EPIC" != "AUTO" ]; then
      launcher_require_registered_slot "$LC_PROVIDER" "$LC_EPIC" || exit 2
    fi
    if [ "$LC_MODEL" = gpt-6-luna ]; then
      launcher_error "gpt-6-luna is a scouting model, not a governor model. Use gpt-6.2-sol."
      exit 4
    fi
    LC_MODEL="${LC_MODEL:-gpt-6.2-sol}"
    unset SESSION_EPIC
    LC_GOVERNOR_PROMPT="Follow .codex/prompts/dynamic-area-epic-fleet-governor.md from the workspace root for one bounded supervision cycle. TARGET=$LC_EPIC GOAL=AUTO"
    LC_FORWARD_ARGS=("$LC_GOVERNOR_PROMPT" "${LC_FORWARD_ARGS[@]}")
    return
  fi

  if [ -z "$LC_EPIC" ]; then
    launcher_error "driver launch requires --epic SELECTOR; run --help."
    exit 2
  fi
  if ! launcher_selector_resolve "$LC_EPIC" >/dev/null; then
    launcher_error "unknown lane selector '$LC_EPIC'."
    launcher_selector_help >&2
    exit 2
  fi
  launcher_require_registered_slot "$LC_PROVIDER" "$LC_EPIC" || exit 2
  # Slot identity uses the resolved lane (launcher_require_registered_slot).
  # SESSION_EPIC keeps the selector when that lane is not the same stream, so
  # the file handoff directory does not follow the area slot.
  LC_EPIC="$(launcher_session_epic "$LC_EPIC")"
}

# Gemini drives epics only through start-gemini-driver.sh on the certified
# AGY pin. Any other Gemini model id, and a Gemini model
# id on another provider's driver, is refused before scope entry or startup.
# A provider --model forwarded after `--` would put a second, uncertified model
# on the agy exec line, so the Gemini driver refuses it as well.
LC_GEMINI_DRIVER_MODEL='gemini-4-hydrogen-medium'

launcher_refuse_uncertified_gemini_driver() {
  local arg
  [ "$LC_MODE" = driver ] || return 0
  if [ "$LC_PROVIDER" = gemini ]; then
    # AGY uses Go-style flags, which also accept a single leading dash.
    for arg in "${LC_FORWARD_ARGS[@]+"${LC_FORWARD_ARGS[@]}"}"; do
      case "$arg" in
        --model|--model=*|-model|-model=*|--effort|--effort=*|-effort|-effort=*)
          launcher_error "the gemini driver takes its model and effort from launcher options, not from forwarded '$arg' (certified: $LC_GEMINI_DRIVER_MODEL)."
          exit 4
          ;;
      esac
    done
  fi
  case "$LC_PROVIDER:$LC_MODEL" in
    gemini:"$LC_GEMINI_DRIVER_MODEL")
      if [ -n "${LC_EFFORT:-}" ] && [ "$LC_EFFORT" != medium ]; then
        launcher_error "effort '$LC_EFFORT' is not certified for the gemini driver (requires medium)."
        exit 4
      fi
      return 0
      ;;
    gemini:*)
      launcher_error "model '$LC_MODEL' is not certified for the gemini driver (certified: $LC_GEMINI_DRIVER_MODEL)."
      exit 4
      ;;
    *:gemini-*|*:gemini:*)
      launcher_error "model '$LC_MODEL' is a Gemini model; it drives only through start-gemini-driver.sh (certified: $LC_GEMINI_DRIVER_MODEL)."
      exit 4
      ;;
  esac
}

launcher_validate_driver_certification() {
  launcher_refuse_uncertified_gemini_driver
  [ "$LC_MODE" = "driver" ] || return 0
  [ "$LC_GOVERNOR" = "0" ] || return 0
  [ "${LC_CODEX_CTO:-0}" != 1 ] || return 0  # Verified against the catalog and profile by the CTO launcher.
  # Claude may omit --model so the CLI keeps its current selection.
  if [ "$LC_PROVIDER" = "claude" ] && [ -z "${LC_MODEL:-}" ]; then
    return 0
  fi
  case "$LC_PROVIDER:$LC_MODEL" in
    claude:claude-opus-5-5|claude:claude-opus-5-5\[1m\]|claude:claude-fable-5-1|claude:claude-fable-5-2|claude:claude-sonnet-5-5|codex:gpt-6.2-sol|gemini:"$LC_GEMINI_DRIVER_MODEL"|muse:muse-wonder-full-1.0)
      return 0
      ;;
    *)
      launcher_error "model '$LC_MODEL' is not certified for the $LC_PROVIDER driver."
      exit 4
      ;;
  esac
}

launcher_prepare_driver_identity() {
  local handoff harness
  case "$LC_PROVIDER" in
    claude) handoff="$(handoff_identity_for_epic "$LC_EPIC")"; harness="claude-code" ;;
    codex) handoff="$(handoff_identity_for_codex_epic "$LC_EPIC")"; harness="codex-cli" ;;
    gemini) handoff="$(handoff_identity_for_gemini_epic "$LC_EPIC")"; harness="agy" ;;
    muse) handoff="$(handoff_identity_for_muse_epic "$LC_EPIC")"; harness="muse-cli" ;;
  esac
  LC_DRIVER_HANDOFF="$handoff"
  LC_DRIVER_HARNESS="$harness"
  export SESSION_EPIC="$LC_EPIC"
  export SESSION_HANDOFF_AGENT="$LC_DRIVER_HANDOFF"
  # SessionStart prints the CTO binding instead of the lane-driver banner (#12496).
  if [ "${0##*/}" = start-claude-cto.sh ] || [ "${LC_CODEX_CTO:-0}" = 1 ]; then
    export SESSION_SEAT=cto
  else
    unset SESSION_SEAT
  fi
  # Pinned per-epic driver state (scripts/driver_state.py). Harness hooks
  # re-inject it every model call so compaction cannot drop the epic binding.
  export LU_DRIVER_STATE_FILE="$LC_ROOT/.claude/${LC_EPIC}-epic/DRIVER-STATE.md"
  local py
  if py="$(launcher_project_python 2>/dev/null)"; then
    export LU_DRIVER_STATE_PYTHON="$py"
  fi
}

# Seed a missing per-epic pinned-facts pointer with DB render instructions and
# the standing decision policy. Never overwrites; fail-open.
launcher_seed_driver_state() {
  [ "$LC_MODE" = driver ] || return 0
  [ -n "${LU_DRIVER_STATE_FILE:-}" ] && [ ! -e "$LU_DRIVER_STATE_FILE" ] || return 0
  if [ "$LC_DRY_RUN" = 1 ]; then
    printf 'launcher: would seed driver state %s\n' ".claude/${LC_EPIC}-epic/DRIVER-STATE.md"
    return 0
  fi
  local py="${LU_DRIVER_STATE_PYTHON:-}"
  [ -n "$py" ] || py="$(launcher_project_python 2>/dev/null)" || return 0
  [ -x "$py" ] || return 0
  (cd "$LC_ROOT" && project_python_run "$py" -m "$LC_MACHINERY_PACKAGE.driver_state" init --epic "$LC_EPIC" >/dev/null 2>&1) || true
}

launcher_claim_driver_lease() {
  local stream task_id instance_id entrypoint="start-${LC_PROVIDER}-driver.sh"
  stream="$(launcher_selector_stream "$LC_EPIC")"
  launcher_prepare_driver_identity
  if [ "$LC_DRY_RUN" = "1" ]; then
    printf 'launcher: would claim lease stream=%s agent=%s harness=%s\n' "$stream" "$LC_PROVIDER" "$LC_DRIVER_HARNESS"
    printf 'launcher: session epic=%s slot=%s handoff=.claude/%s-epic/CLAUDE-DRIVER-HANDOFF.md\n' \
      "$SESSION_EPIC" "$LC_DRIVER_HANDOFF" "$SESSION_EPIC"
    if [ "${LC_DRIVER_FORCE:-0}" = "1" ]; then
      printf 'launcher: would force-release any live holder on %s then claim\n' "$stream"
    fi
    return 0
  fi
  # shellcheck source=scripts/lib/session_supervisor.sh
  source "$LC_MACHINERY_DIR/lib/session_supervisor.sh"
  task_id="${SESSION_TASK_ID:-launcher-${LC_PROVIDER}-driver}"
  instance_id="${SESSION_INSTANCE_ID:-${LC_PROVIDER}-$$}"
  if [ "${LC_CODEX_CTO:-0}" = 1 ]; then
    task_id=launcher-codex-cto
    instance_id="codex-cto-$$"
    entrypoint=start-codex-cto.sh
  fi
  claim_session_supervisor_env "$stream" "$LC_PROVIDER" "$LC_DRIVER_HARNESS" "$task_id" "$instance_id" "$LC_SESSION_ROOT" "$entrypoint" "$LC_EPIC" || return 1
  LC_DRIVER_LEASE_CLAIMED=1
}

launcher_driver_renew_loop() {
  [ "$LC_MODE" = "driver" ] || return 0
  [ "${LC_DRIVER_LEASE_CLAIMED:-0}" = "1" ] || return 0
  [ "$LC_DRY_RUN" != "1" ] || return 0
  local child_pid="$1"
  local renew_started=$SECONDS
  local heartbeat_error
  local renew_interval="${SESSION_STREAM_RENEW_INTERVAL_SECONDS:-300}"
  local renew_jitter="${SESSION_STREAM_RENEW_JITTER_SECONDS:-30}"
  local launcher_pid="$$"
  (
    # A backgrounded interval sleep can be orphaned when TERM lands between its
    # spawn and the PID capture; the orphan keeps the launcher's output pipes
    # open past any caller timeout (#7832). Wait on an anonymous FIFO instead:
    # with no child process, nothing can outlive this subshell. These libraries
    # do not require Bash 4; reserve fd 214 instead of {var} FDs.
    local renew_stop=""
    local slices=0
    # The one project interpreter (R66); linked worktrees carry no venv.
    local renew_py
    renew_py="$(launcher_project_python 2>/dev/null)" || renew_py=""
    local wait_fifo wait_fd=""
    trap 'renew_stop=1' INT TERM HUP
    if wait_fifo="$(mktemp -u)" && mkfifo "$wait_fifo"; then
      if { exec 214<>"$wait_fifo"; }; then
        wait_fd=214
      fi
      rm -f "$wait_fifo"
    fi
    while [ -z "$renew_stop" ] && kill -0 "$launcher_pid" 2>/dev/null && kill -0 "$child_pid" 2>/dev/null; do
      # Five minutes with a bounded +/-30s jitter avoids synchronized renewals.
      # Short slices only: a long `read -t` resumes its full timeout after a
      # trapped signal instead of returning, which would stall teardown.
      slices=$(( (renew_interval - renew_jitter + RANDOM % (2 * renew_jitter + 1)) * 10 ))
      while [ "$slices" -gt 0 ] && [ -z "$renew_stop" ] && kill -0 "$launcher_pid" 2>/dev/null && kill -0 "$child_pid" 2>/dev/null; do
        if [ -n "$wait_fd" ]; then
          read -r -t 0.1 -u "$wait_fd" _ 2>/dev/null || true
        else
          # FIFO setup failed: a stop can orphan at most one 0.1s sleep.
          sleep 0.1
        fi
        slices=$((slices - 1))
      done
      [ -n "$renew_stop" ] && break
      if ! kill -0 "$launcher_pid" 2>/dev/null || ! kill -0 "$child_pid" 2>/dev/null; then
        break
      fi
      if heartbeat_error="$(project_python_run "$renew_py" -m "$LC_MACHINERY_PACKAGE.session_supervisor" heartbeat --role driver 2>&1 >/dev/null)"; then
        renew_started=$SECONDS
        continue
      fi
      if printf '%s' "$heartbeat_error" | grep -q 'LEASE LOST'; then
        printf 'LEASE LOST — stopping driver after fenced heartbeat.\n' >&2
        kill -TERM "$child_pid" 2>/dev/null || true
        break
      fi
      # Transport errors are retryable until this lease could no longer be
      # alive.  A failed heartbeat is not permission to claim a new lease.
      if [ $((SECONDS - renew_started)) -ge "${SESSION_STREAM_TTL_SECONDS:-900}" ]; then
        printf 'LEASE LOST — Monitor heartbeat did not recover before TTL.\n' >&2
        kill -TERM "$child_pid" 2>/dev/null || true
        break
      fi
    done
  ) &
  LC_DRIVER_RENEW_PID=$!
}

launcher_stop_driver_renew() {
  if [ -n "${LC_DRIVER_RENEW_PID:-}" ]; then
    kill "$LC_DRIVER_RENEW_PID" 2>/dev/null || true
    wait "$LC_DRIVER_RENEW_PID" 2>/dev/null || true
    LC_DRIVER_RENEW_PID=""
  fi
}

launcher_classify_close_failure() {
  # Map known-safe marker substrings from scripts.session_supervisor's stderr
  # to a stable, privacy-safe class. The caller never echoes the raw text this
  # matches against — only the fixed code names below are safe to log, so this
  # function must never print anything but one of them, regardless of how
  # hostile the captured stderr is.
  local stderr_text="$1"
  case "$stderr_text" in
    *'missing required hook environment'*)
      printf 'missing-required-environment' ;;
    *'LEASE LOST'*|*'fenced the exact lease'*|*'not the current fenced lease'*|*'does not match the supplied historical lease'*|*'has no exact active lease'*)
      printf 'lease-fenced' ;;
    *'Monitor API unreachable'*)
      printf 'monitor-unreachable' ;;
    *'Monitor API'*|*'monitor URL must be an HTTP loopback URL'*)
      printf 'monitor-error' ;;
    *'session-supervisor:'*)
      printf 'store-error' ;;
    *)
      printf 'unknown' ;;
  esac
}

launcher_release_cto_rollover_lock() {
  if [ -n "${LC_CTO_ROLLOVER_LOCK_FD:-}" ]; then
    exec {LC_CTO_ROLLOVER_LOCK_FD}>&- || true
    LC_CTO_ROLLOVER_LOCK_FD=""
  fi
}

launcher_close_driver_lease() {
  # Close only the exact exported, fenced lease. The store operation is
  # idempotent, so a bounded retry is safe when the first client invocation is
  # interrupted after the transaction commits but before it returns.
  [ "${LC_DRIVER_LEASE_CLOSED:-0}" = "1" ] && return 0
  # Release any in-process CTO rollover lock FD before spawning session_supervisor
  # close, which acquires .cto-rollover.lock for CTO stream releases.
  launcher_release_cto_rollover_lock
  local cto_close_state_root=""
  if { [ "${LC_CLAUDE_CTO_WORKSPACE:-0}" = 1 ] || [ "${LC_CODEX_CTO:-0}" = 1 ]; } \
      && [ -z "${LU_STATE_ROOT:-}" ]; then
    cto_close_state_root="${LEARN_UKRAINIAN_STATE_ROOT:-${LC_DURABLE_HELPER_ROOT:-}}"
  fi

  local attempt=0 delay=1 remaining
  local close_stderr="" close_failure_reason close_py
  close_py="$(launcher_project_python 2>/dev/null)" || close_py=""
  local retry_seconds="${LC_DRIVER_CLOSE_RETRY_SECONDS:-600}"
  case "$retry_seconds" in
    ''|*[!0-9]*) retry_seconds=600 ;;
  esac
  local deadline=$((SECONDS + 10#$retry_seconds))
  while :; do
    attempt=$((attempt + 1))
    # Capture stderr per attempt for classification only — it is never echoed.
    if close_stderr="$(
      if [ -n "$cto_close_state_root" ]; then
        LU_STATE_ROOT="$cto_close_state_root" project_python_run "$close_py" \
          -m "$LC_MACHINERY_PACKAGE.session_supervisor" close --role driver 2>&1 >/dev/null
      else
        project_python_run "$close_py" \
          -m "$LC_MACHINERY_PACKAGE.session_supervisor" close --role driver 2>&1 >/dev/null
      fi
    )"; then
      LC_DRIVER_LEASE_CLOSED=1
      return 0
    fi
    close_failure_reason="$(launcher_classify_close_failure "$close_stderr")"
    case "$close_failure_reason" in
      lease-fenced|missing-required-environment) break ;;
      monitor-unreachable|monitor-error)
        remaining=$((deadline - SECONDS))
        [ "$remaining" -gt 0 ] || break
        [ "$delay" -le "$remaining" ] || delay=$remaining
        echo "waiting for Monitor API to recover (close attempt $attempt)" >&2
        sleep "$delay"
        delay=$((delay * 2))
        [ "$delay" -le 30 ] || delay=30
        ;;
      *) [ "$attempt" -lt 2 ] || break ;;
    esac
  done
  launcher_error "failed to close the exact ${LC_PROVIDER} driver lease after $attempt attempts. close_failure_reason=${close_failure_reason}"
  return 1
}

launcher_close_failed_driver_lease() {
  # A provider canary runs after the lease claim. Close the exact exported
  # session-stream envelope before refusing the launch, so another certified
  # driver is not blocked behind this failed cold start until its TTL expires.
  launcher_close_driver_lease || true
}

# True when process $1 is in the foreground process group of this shell's
# controlling terminal. A terminal INT (Ctrl-C) is delivered by the kernel to
# that whole group, the provider included, so relaying it would deliver it a
# second time. No controlling terminal (tpgid -1) or an unreadable record is
# not this case. The command name in stat(5) is parenthesised and can contain
# spaces, parentheses or newlines: strip through its last ") ". A builtin read
# keeps a vanished process non-fatal and forks nothing.
launcher_driver_child_in_foreground() {
  local own="" child="" tpgid="" child_pgrp=""
  { IFS= read -r -d '' own < "/proc/$$/stat"; } 2>/dev/null || true
  { IFS= read -r -d '' child < "/proc/$1/stat"; } 2>/dev/null || true
  [ -n "$own" ] && [ -n "$child" ] || return 1
  # Fields after the name: state ppid pgrp session tty_nr tpgid.
  read -r _ _ _ _ _ tpgid _ <<< "${own##*) }"
  read -r _ _ child_pgrp _ <<< "${child##*) }"
  [[ "$tpgid" =~ ^[1-9][0-9]*$ ]] && [ "$child_pgrp" = "$tpgid" ]
}

launcher_forward_driver_signal() {
  local signal="$1"
  local exit_code="$2"
  # The scope waiter can relay the terminal signal again during close. Keep
  # that signal non-fatal until the client returns and EXIT cleanup is cleared;
  # otherwise EXIT can close again before the successful-close flag is set.
  trap '' "$signal"
  if [ -n "${LC_DRIVER_CHILD_PID:-}" ] && kill -0 "$LC_DRIVER_CHILD_PID" 2>/dev/null; then
    # A foreground provider already has the terminal's INT; only the kernel
    # delivers it (#9624). The provider subshell refuses to start after an INT
    # recorded before it could receive one, so this never waits on a provider
    # that missed it. TERM/HUP and INT without a foreground terminal are relayed.
    if [ "$signal" != INT ] || ! launcher_driver_child_in_foreground "$LC_DRIVER_CHILD_PID"; then
      kill -s "$signal" "$LC_DRIVER_CHILD_PID" 2>/dev/null || true
    fi
    wait "$LC_DRIVER_CHILD_PID" 2>/dev/null || true
  fi
  LC_DRIVER_CHILD_PID=""
  session_supervisor_stop_inbox_watch
  launcher_stop_driver_renew
  launcher_close_driver_lease || true
  trap - EXIT INT TERM HUP
  exit "$exit_code"
}

# Test seam: tests may widen the check-to-wait window; production leaves this a no-op.
launcher_driver_wait_hook() { :; }

launcher_exec_command() {
  if ! launcher_drop_unneeded_secrets; then
    if [ "${LC_CODEX_CTO:-0}" = 1 ]; then launcher_close_failed_driver_lease; fi
    exit 1
  fi
  # Interactive sessions retain the direct exec contract. A lease-owning
  # driver keeps this small supervisor shell alive so normal exit and
  # termination signals can atomically close the exact fenced session.
  if [ "$LC_MODE" != "driver" ] \
      || [ "${LC_DRIVER_LEASE_ENABLED:-1}" != "1" ] \
      || [ "${LC_DRIVER_LEASE_CLAIMED:-0}" != "1" ]; then
    exec "${LC_CHILD_ENV_COMMAND[@]}" "$@"
  fi

  local provider_rc=0
  local close_rc=0
  # Record the executable while the initial provider's PATH is still available.
  LC_DRIVER_PROVIDER_COMMAND="${1##*/}"
  LC_DRIVER_PROVIDER_EXECUTABLE="$(type -P -- "$1")" || LC_DRIVER_PROVIDER_EXECUTABLE=""
  if [ -n "$LC_DRIVER_PROVIDER_EXECUTABLE" ]; then
    LC_DRIVER_PROVIDER_EXECUTABLE="$(cd -- "$(dirname -- "$LC_DRIVER_PROVIDER_EXECUTABLE")" && pwd)/${LC_DRIVER_PROVIDER_EXECUTABLE##*/}"
  fi
  LC_DRIVER_CHILD_PID=""
  LC_DRIVER_LEASE_CLOSED=0
  LC_DRIVER_RENEW_PID=""
  LC_DRIVER_PENDING_SIGNAL=""
  LC_DRIVER_PENDING_EXIT=0
  LC_SUPERVISORY_FAILURE_REASON=""
  trap 'exec 213>&-; session_supervisor_stop_inbox_watch; launcher_close_driver_lease || true' EXIT
  # Bash may deliver a trap between an asynchronous spawn and its $! capture.
  # Defer shutdown until every child has an owned PID, or cleanup can orphan
  # the watcher/renewal process and leave inherited output pipes open.
  trap 'LC_DRIVER_PENDING_SIGNAL=INT; LC_DRIVER_PENDING_EXIT=130' INT
  trap 'LC_DRIVER_PENDING_SIGNAL=TERM; LC_DRIVER_PENDING_EXIT=143' TERM
  trap 'LC_DRIVER_PENDING_SIGNAL=HUP; LC_DRIVER_PENDING_EXIT=129' HUP

  # Explicitly duplicate stdin: Bash otherwise redirects asynchronous commands
  # from /dev/null when job control is disabled, which would break TUIs. Reset
  # the background subshell's inherited signal dispositions before exec so
  # forwarded INT/TERM/HUP reach the provider rather than being ignored.
  # An INT recorded before this fork never reached the provider, and the
  # forwarder does not relay INT to a foreground child: end the subshell with
  # status 130 instead of starting a provider that would wait for a second
  # Ctrl-C.
  (
    trap - INT TERM HUP
    [ "$LC_DRIVER_PENDING_SIGNAL" != INT ] || exit 130
    exec "${LC_CHILD_ENV_COMMAND[@]}" "$@"
  ) 0<&0 &
  LC_DRIVER_CHILD_PID=$!
  launcher_driver_renew_loop "$LC_DRIVER_CHILD_PID"
  if ! session_supervisor_start_inbox_watch; then
    session_supervisor_stop_provider_for_wake
    provider_rc=1
  fi
  trap 'launcher_forward_driver_signal INT 130' INT
  trap 'launcher_forward_driver_signal TERM 143' TERM
  trap 'launcher_forward_driver_signal HUP 129' HUP
  if [ -n "$LC_DRIVER_PENDING_SIGNAL" ]; then
    launcher_forward_driver_signal "$LC_DRIVER_PENDING_SIGNAL" "$LC_DRIVER_PENDING_EXIT"
  fi
  if [ "$provider_rc" -eq 0 ]; then
    # A trapped USR1 must not interrupt a child wait: Bash can reap the exiting
    # watcher inside it and lose its status, leaving the later watcher wait
    # blocked in waitpid(-1) forever (#7824). Read bounded slices on an anonymous
    # FIFO instead: the trap runs, read -t finishes its timeout, then we re-check.
    # These libraries do not require Bash 4; reserve fd 213 instead of {var} FDs.
    local wait_fifo wait_fd=""
    if wait_fifo="$(mktemp -u)" && mkfifo "$wait_fifo"; then
      if { exec 213<>"$wait_fifo"; }; then
        wait_fd=213
      fi
      rm -f "$wait_fifo"
    fi
    # Cleanup that waits or exits inside a trapped read can abort Bash. Record
    # termination here and forward it only after the bounded slice returns.
    trap 'LC_DRIVER_PENDING_SIGNAL=INT; LC_DRIVER_PENDING_EXIT=130' INT
    trap 'LC_DRIVER_PENDING_SIGNAL=TERM; LC_DRIVER_PENDING_EXIT=143' TERM
    trap 'LC_DRIVER_PENDING_SIGNAL=HUP; LC_DRIVER_PENDING_EXIT=129' HUP
    local wake_rc watcher_finished=0
    while kill -0 "$LC_DRIVER_CHILD_PID" 2>/dev/null; do
      # Failure exits intentionally send no USR1. Observe child death as well
      # as notifications, and never wait on a still-running watcher after USR1.
      if [ -n "${LC_SUPERVISORY_WATCH_PID:-}" ] && ! kill -0 "$LC_SUPERVISORY_WATCH_PID" 2>/dev/null; then
        wake_rc=0
        session_supervisor_read_wake || wake_rc=$?
        if [ "$wake_rc" -eq 0 ] && ! session_supervisor_preflight_successor; then
          # A refused successor must leave the provider and lease alive. Resume
          # inbox supervision so a later wake can retry after the CLI is fixed.
          LC_SUPERVISORY_DELIVERY=""
          session_supervisor_stop_inbox_watch
          if session_supervisor_start_inbox_watch; then
            continue
          fi
          wake_rc=1
        fi
        if [ "$wake_rc" -ne 76 ]; then
          watcher_finished=1
          provider_rc=$wake_rc
          [ "$wake_rc" -eq 0 ] || LC_SUPERVISORY_DELIVERY=""
          break
        fi
      fi
      launcher_driver_wait_hook
      if [ -n "$wait_fd" ]; then
        read -r -t 0.1 -u "$wait_fd" _ 2>/dev/null || true
      else
        # FIFO setup failed: retain the old slice (and its race) rather than spin.
        sleep 0.1 & wait "$!" 2>/dev/null || true
      fi
      if [ -n "$LC_DRIVER_PENDING_SIGNAL" ]; then
        exec 213>&-
        launcher_forward_driver_signal "$LC_DRIVER_PENDING_SIGNAL" "$LC_DRIVER_PENDING_EXIT"
      fi
    done
    exec 213>&-
    trap 'launcher_forward_driver_signal INT 130' INT
    trap 'launcher_forward_driver_signal TERM 143' TERM
    trap 'launcher_forward_driver_signal HUP 129' HUP
    # Include a signal recorded between the last slice and restoring the traps.
    if [ -n "$LC_DRIVER_PENDING_SIGNAL" ]; then
      launcher_forward_driver_signal "$LC_DRIVER_PENDING_SIGNAL" "$LC_DRIVER_PENDING_EXIT"
    fi
    if [ "$watcher_finished" != 1 ]; then
      wait "$LC_DRIVER_CHILD_PID" || provider_rc=$?
    fi
  fi
  if [ "${watcher_finished:-0}" = 1 ]; then
    session_supervisor_stop_provider_for_wake
  fi
  LC_DRIVER_CHILD_PID=""
  session_supervisor_stop_inbox_watch
  launcher_stop_driver_renew
  launcher_close_driver_lease || close_rc=$?
  trap - EXIT INT TERM HUP

  if [ -n "${LC_SUPERVISORY_FAILURE_REASON:-}" ]; then
    session_supervisor_publish_start_failure "${SESSION_STREAM_ID:-}" \
      "${SESSION_STREAM_GENERATION:-}" "$LC_SUPERVISORY_FAILURE_REASON"
  fi
  if [ "$close_rc" -ne 0 ] && [ "$provider_rc" -eq 0 ]; then
    return "$close_rc"
  fi
  if [ "$close_rc" -eq 0 ] && [ -n "${LC_SUPERVISORY_DELIVERY:-}" ]; then
    session_supervisor_exec_successor
    return 1
  fi
  return "$provider_rc"
}

launcher_forward_args_have_agent() {
  local arg
  for arg in "${LC_FORWARD_ARGS[@]}"; do
    case "$arg" in
      --agent|--agent=*) return 0 ;;
    esac
  done
  return 1
}

launcher_inject_driver_agent() {
  # Claude Code selects its system prompt and model from --agent. Routine
  # interactive settings have no default agent, so resolve the lane's
  # driver_agent_type from scripts/config/area_assignments.yaml and inject it
  # unless the caller chose an agent explicitly.
  [ "$LC_PROVIDER" = "claude" ] || return 0
  [ -n "${LC_EPIC:-}" ] || return 0
  if launcher_forward_args_have_agent; then
    return 0
  fi
  # The one project interpreter (R66); a worktree-local .venv is never tried
  # (#9118, #9121).
  local py agent_type="" rc=0
  py="$(launcher_project_python 2>/dev/null)" || return 0
  agent_type="$(cd "$LC_SESSION_ROOT" && project_python_run "$py" -m "$LC_MACHINERY_PACKAGE.orchestration.driver_agent_type" --lane "$LC_EPIC" 2>/dev/null)" || rc=$?
  if [ "$rc" -eq 2 ]; then
    launcher_error "refusing to launch ${LC_PROVIDER}: consumer profile or area_assignments config is invalid."
    return 2
  fi
  if [ "${1:-}" = "--check-only" ]; then
    return 0
  fi
  if [ -z "$agent_type" ]; then
    printf 'launcher: no driver_agent_type for lane %s in area_assignments.yaml; no named agent selected; using the launcher model or project settings (Sonnet 5.5)\n' "$LC_EPIC" >&2
    return 0
  fi
  LC_FORWARD_ARGS=(--agent "$agent_type" "${LC_FORWARD_ARGS[@]}")
  if [ "$LC_DRY_RUN" = "1" ]; then
    printf 'launcher: would select agent %s for lane %s\n' "$agent_type" "$LC_EPIC"
  fi
}

launcher_provider_option_arity() {
  # Set LC_OPTION_ARITY to one, many, optional or boolean for the final route.
  # Return 1 when the option is unclassified on a route with a table.
  LC_OPTION_ARITY=''
  case "$LC_PROVIDER:$LC_HARNESS" in
    codex:codex)
      case "$1" in
        -c|--config|--enable|--disable|--remote|--remote-auth-token-env|--local-provider|-p|--profile|-s|--sandbox|-C|--cd|--add-dir|-a|--ask-for-approval) LC_OPTION_ARITY=one ;;
        -i|--image) LC_OPTION_ARITY=many ;;
        --strict-config|--oss|--approve-for-me|--dangerously-bypass-approvals-and-sandbox|--dangerously-bypass-hook-trust|--worktree|--search|--no-alt-screen|--no-daemon|--skip-git-repo-check|--trust|--ephemeral|--ignore-user-config|--ignore-rules|--json) LC_OPTION_ARITY=boolean ;;
        *) return 1 ;;
      esac
      ;;
    claude:claude-code|codex:claude-code)
      case "$1" in
        --agent|--agents|--append-system-prompt|--append-system-prompt-file|--autocompact|--debug-file|--environment|--fallback-model|--input-format|--json-schema|--max-budget-usd|-n|--name|--output-format|--permission-mode|--permission-prompts|--plugin-dir|--plugin-url|--remote-control-session-name-prefix|--session-id|--setting-sources|--settings|--system-prompt|--system-prompt-file|--system-prompt-snapshot) LC_OPTION_ARITY=one ;;
        --add-dir|--allowedTools|--allowed-tools|--betas|--disallowedTools|--disallowed-tools|--file|--mcp-config|--tools) LC_OPTION_ARITY=many ;;
        -c|--continue|--dangerously-skip-permissions) LC_OPTION_ARITY=boolean ;;
        --cloud|-d|--debug|--from-pr|--prompt-suggestions|--remote-control|-r|--resume|--teleport|-w|--worktree) LC_OPTION_ARITY=optional ;;
        *) return 1 ;;
      esac
      ;;
    gemini:agy)
      case "$1" in
        --add-dir|--agent|--conversation|-i|--input-format|--json-schema|--log-file|--mode|--new-project|--output-format|-p|--print|--print-timeout|--project|--prompt|--prompt-interactive|--settings) LC_OPTION_ARITY=one ;;
        *) return 1 ;;
      esac
      ;;
    *)
      # Routes without a table keep their own adapter refusal (Muse) and their existing forwarding.
      LC_OPTION_ARITY=none
      ;;
  esac
  return 0
}

launcher_validate_provider_option_arity() {
  # Run before any lease, canary, import or seed side effect so a refused
  # launch cannot strand a claimed stream lease. No caller text means no
  # ambiguity, so the no-caller forwarding contract is unchanged.
  [ "${#LC_CALLER_PROMPT_ARGS[@]}" -gt 0 ] || return 0
  local index=0 arg post_separator=999999
  if [ "${LC_POST_SEPARATOR_INDEX:--1}" -ge 0 ]; then
    post_separator=$((LC_POST_SEPARATOR_INDEX + ${#LC_WRAPPER_PROVIDER_ARGS[@]}))
  fi
  for arg in "${LC_FORWARD_ARGS[@]}"; do
    if [ "$index" -lt "$post_separator" ] && [[ "$arg" == -* ]] && [[ "$arg" != *=* ]]; then
      if ! launcher_provider_option_arity "$arg"; then
        launcher_refuse_unclassified_provider_option "$arg"
        return 1
      fi
    fi
    index=$((index + 1))
  done
}

launcher_bind_drive_epic() {
  local fleet_clause skill_dir=.agents/skills
  # Deployment follows the launcher provider, including Codex on Claude Code.
  if [ "${LC_PROVIDER:-}" = claude ]; then skill_dir=.claude/skills; fi
  # The CTO seat holds the epics lease, but its state lane is cto and its entry
  # point is the cto skill, not drive-epic (#12496).
  local state_lane="$LC_EPIC" entry_skill=drive-epic
  local work_clause=' Consult the Work API projection (http://127.0.0.1:8765/api/work/v1/projection) for orientation and treat grok-bot QA-observer issues as a queue input — the skill covers both.'
  if [ "${0##*/}" = start-claude-cto.sh ] || [ "${LC_CODEX_CTO:-0}" = 1 ]; then
    state_lane=cto entry_skill=cto work_clause=''
  fi
  if [ -r "$LC_MACHINERY_DIR/lib/fleet_comms_cold_start.sh" ]; then
    # shellcheck source=scripts/lib/fleet_comms_cold_start.sh
    source "$LC_MACHINERY_DIR/lib/fleet_comms_cold_start.sh"
  fi
  if command -v fleet_comms_resolve_plane_mode >/dev/null 2>&1; then
    # shellcheck disable=SC2155  # export of resolved plane mode is intentional
    export FLEET_COMMS_PLANE_MODE="${FLEET_COMMS_PLANE_MODE:-$(fleet_comms_resolve_plane_mode)}"
  fi
  if command -v fleet_comms_cold_clause >/dev/null 2>&1; then
    fleet_clause="$(fleet_comms_cold_clause "$entry_skill")"
  else
    fleet_clause='Fleet-comms: read the rules at /api/rules?scope=task:fleet-comms and run plane-status; cross-family review is direct ask-<lane> per the skill (§6). PRs may open so CI runs; enqueue only after independent exact-head cross-family APPROVE and same-head green CI Gate. The worker that owns the brief (or the driver, when no brief owns the PR) enqueues through the merge queue and runs closeout; authority mode is durable state and ACP is provider transport.'
  fi
  local canary_status='not run' state_python='.venv/bin/python'
  # A workspace has no .venv: name the exported project interpreter instead.
  if [ -n "${LC_WORKSPACE_ROOT:-}" ]; then state_python='"$LU_PYTHON" -I'; fi
  # A successful hook alone is no execution evidence; dry runs never run a probe.
  if [ "${LC_PROVIDER_CANARY_RAN:-0}" = 1 ] && [ "$LC_DRY_RUN" != 1 ]; then canary_status='ran'; fi
  LC_DRIVER_PROMPT="First run lu-driver-state render --lane ${state_lane}, then lu-driver-state check --lane ${state_lane}. Read the newest full-content DB handoff_note as authority for goals, tasks, decisions and handoff state. Load ${skill_dir}/${entry_skill}/SKILL.md from the workspace root before continuing. The launcher already claimed the ${LC_EPIC} lease; provider canary: ${canary_status}; do not claim, renew, or reopen the lease. ${fleet_clause}${work_clause} Obtain independent cross-family review. The .claude/${LC_EPIC}-epic/DRIVER-STATE.md pointer holds only pinned provider/stream facts and DB render instructions; keep it under 4 KiB and do not update it when a goal lands. After any compaction or doubt, first repeat lu-driver-state render --lane ${state_lane} and lu-driver-state check --lane ${state_lane}; use ${state_python} -m ${LC_MACHINERY_PACKAGE}.driver_state whoami only as a pinned-identity diagnostic. For each handoff, write exactly one full-content DB handoff_note carrying rollover/lineage IDs, full live task IDs/run nonces, open order message IDs, PR heads and the next three actions. A temporary path or markdown content cannot substitute. Follow its standing decision policy: decide and execute reversible rule-following choices yourself, never ask for overrides, do listed actions in the same turn, escalate only deletes, money, security or rule changes (final message starts CTO-ESCALATION:), and end each turn with the privately configured worker target met and a wake-up armed."
  if [ "${LC_PROVIDER:-}" = codex ]; then
    LC_DRIVER_PROMPT+=" Hand off after the fourth compaction and before the eighth; native automatic compaction remains enabled."
  fi
  local caller arg index=0 caller_index=0 is_caller value_mode='' post_separator=999999
  if [ "${LC_POST_SEPARATOR_INDEX:--1}" -ge 0 ]; then
    post_separator=$((LC_POST_SEPARATOR_INDEX + ${#LC_WRAPPER_PROVIDER_ARGS[@]}))
  fi
  if [ "${#LC_CALLER_PROMPT_ARGS[@]}" -gt 0 ]; then
    local -a forwarded=() callers=()
    # Indices distinguish prompt text from identical option values. Wrappers
    # prepend their fixed provider arguments after parsing.
    for arg in "${LC_FORWARD_ARGS[@]}"; do
      is_caller=0
      if [ "$caller_index" -lt "${#LC_CALLER_PROMPT_INDICES[@]}" ] \
        && [ "$index" -eq "$((LC_CALLER_PROMPT_INDICES[caller_index] + ${#LC_WRAPPER_PROVIDER_ARGS[@]}))" ]; then
        is_caller=1
        caller_index=$((caller_index + 1))
      fi
      if [ "$value_mode" = one ] || { [ -n "$value_mode" ] && [[ "$arg" != -* ]]; }; then
        forwarded+=("$arg")
        if [ "$value_mode" != many ]; then value_mode=''; fi
      elif [ "$is_caller" = 1 ]; then
        callers+=("$arg")
      else
        forwarded+=("$arg")
        value_mode=''
        # Resolve option arity only now: a later --harness can change it
        # (Codex -c takes a value; Claude -c is boolean). Arguments after
        # `--` keep their original boundaries and need no classification.
        # The pre-claim validation has already refused unclassified options.
        # This composition keeps the classified value boundaries and repeats
        # the refusal as a guard for direct callers of this function.
        if [ "$index" -lt "$post_separator" ] && [[ "$arg" == -* ]] && [[ "$arg" != *=* ]]; then
          if ! launcher_provider_option_arity "$arg"; then
            launcher_refuse_unclassified_provider_option "$arg"
            exit 2
          fi
          case "$LC_OPTION_ARITY" in
            one) value_mode=one ;;
            many) value_mode=many ;;
            optional) value_mode=optional ;;
            *) value_mode='' ;;
          esac
        fi
      fi
      index=$((index + 1))
    done
    LC_FORWARD_ARGS=("${forwarded[@]}")
    if [ "${#callers[@]}" -gt 0 ]; then
      LC_DRIVER_PROMPT+=$'\n\nCaller instructions:'
      for caller in "${callers[@]}"; do
        LC_DRIVER_PROMPT+=$'\n'"$caller"
      done
    fi
    # The shared binding owns caller text now; adapters must not prepend it.
    LC_CALLER_PROMPT_ARGS=()
  fi
  launcher_inject_driver_agent || return $?
  LC_FORWARD_ARGS+=("$LC_DRIVER_PROMPT")
  if [ "$LC_DRY_RUN" = "1" ]; then
    printf 'launcher: would bind %s after lease; provider canary: %s\n' "$entry_skill" "$canary_status"
  fi
}

launcher_publication_path() {
  local shim_path="$LC_MACHINERY_DIR/agent_runtime/shims" real_path="" entry
  if [[ -z "${AGENT_REAL_GH:-}" ]]; then
    IFS=':' read -r -a publication_paths <<< "${PATH:-}"
    for entry in "${publication_paths[@]}"; do
      [[ "$entry" == */"$LC_MACHINERY_PACKAGE"/agent_runtime/shims ]] && continue
      if [[ -x "$entry/gh" ]]; then
        real_path="$(cd "$entry" && pwd)/gh"
        break
      fi
    done
    export AGENT_REAL_GH="$real_path"
  fi
  export AGENT_ORIGINAL_PATH="${AGENT_ORIGINAL_PATH:-${PATH:-}}"
  export PATH="$shim_path:${PATH:-}"
  unset LU_OPSEC_OVERRIDE
}

# Shared read-only account meter check. The real start owns the cap handoff.
launcher_claude_weekly_gate() {
  LC_CLAUDE_WEEKLY_PCT=unknown
  LC_CLAUDE_WEEKLY_STOP=99
  if [ "${LU_CLAUDE_CAP_OVERRIDE:-0}" = 1 ]; then
    LC_CLAUDE_WEEKLY_PCT=override
    printf 'launcher: warning: Claude weekly 99%% stop bypassed by operator override; model restrictions still apply.\n' >&2
    return 0
  fi
  local py pct
  py="$(launcher_project_python 2>/dev/null || true)"
  pct=unknown; [ -n "$py" ] && pct="$("$py" -I "$@" "$LC_MACHINERY_DIR/lib/claude_weekly_used.py" 2>/dev/null || echo unknown)"
  # Any non-negative decimal is usage; overshoot above 100% still stops.
  if ! [[ "$pct" =~ ^[0-9]+([.][0-9]+)?$ ]] || ! awk -v p="$pct" 'BEGIN{exit !(p>=0)}'; then
    printf 'launcher: warning: Claude weekly usage unknown or invalid; allowing launch without a usage check.\n' >&2
    return 0
  fi
  LC_CLAUDE_WEEKLY_PCT="$pct"
  if awk -v p="$pct" -v t="$LC_CLAUDE_WEEKLY_STOP" 'BEGIN{exit !(p>=t)}'; then
    return 7
  fi
}

# Claude weekly cap guard (operator policy, constants in code): every Claude
# launch stops at 99% weekly used; only explicit CTO epics escalation admits Opus.
# A defaulted Opus driver switches to Sonnet. The operator override bypasses only
# the 99% stop. Unavailable telemetry warns and preserves model restrictions.
launcher_claude_cap_guard() {
  [ "$LC_PROVIDER" = claude ] || return 0
  # Provider settings and fallback selectors can replace the admitted model.
  # Refuse these paths, including CLI abbreviations, before checking usage.
  # Startup models must pass through the launcher model selection.
  local arg selector
  for arg in "${LC_FORWARD_ARGS[@]+"${LC_FORWARD_ARGS[@]}"}"; do
    case "$arg" in
      -max-tokens|-max-tokens=*) ;;
      # Attached short-option values (-mopus) are selectors too.
      -m*|--m|--m=*|--mo|--mo=*|--mod|--mod=*|--mode|--mode=*|--model|--model=*)
        launcher_error "Claude model selectors must use the launcher --model, not forwarded provider arguments."
        exit 2
        ;;
      --*)
        selector="${arg%%=*}"
        if [ "$selector" != -- ] && { [[ --settings == "$selector"* ]] || [[ --fallback-model == "$selector"* ]]; }; then
          launcher_error "Claude model selectors must use the launcher --model, not forwarded settings or fallback arguments."
          exit 2
        fi
        if [ "$selector" != -- ] && [ "${0##*/}" = start-claude-cto.sh ] && [[ --effort == "$selector"* ]]; then
          launcher_error 'CTO_DESIGNATION_EFFORT_MISMATCH: Claude CTO effort selectors must use the launcher --effort, not forwarded provider arguments.'
          exit 2
        fi
        ;;
    esac
  done
  # The explicit CTO epics exception never bypasses the weekly usage stop.
  case "$LC_MODEL" in
    *opus*)
      if [ "${LC_CLAUDE_MODEL_DEFAULTED:-0}" = 1 ] && [ "$LC_MODEL" = 'claude-opus-5-5[1m]' ]; then
        printf 'launcher: Opus is blocked; driver default switched from Opus to claude-sonnet-5-5\n' >&2
        LC_MODEL='claude-sonnet-5-5'
      elif [ "${0##*/}" = start-claude-cto.sh ] \
          && [ "$LC_MODE" = driver ] \
          && [ "$(launcher_selector_lane "$LC_EPIC")" = epics ] \
          && [ "${LC_MODEL_CLI:-0}" = 1 ] \
          && [ "${LC_DRIVER_FORCE:-0}" = 0 ]; then
        :
      else
        launcher_error "Opus is blocked by operator policy. Use --model sonnet."
        exit 7
      fi
      ;;
  esac
  local LC_CLAUDE_WEEKLY_PCT LC_CLAUDE_WEEKLY_STOP
  if ! launcher_claude_weekly_gate; then
    local handoff="" py
    py="$(launcher_project_python 2>/dev/null || true)"
    if [ -n "$py" ] && [ -f "$LC_MACHINERY_DIR/fleet/routing_policy.py" ]; then
      handoff="$(project_python_run "$py" -m "$LC_MACHINERY_PACKAGE.fleet.routing_policy" --handoff 2>/dev/null || true)"
    fi
    if [ -n "$handoff" ]; then
      printf 'launcher: cap-handoff %s branch=%s task=%s\n' "$handoff" "${LC_BRANCH:-}" "${LC_TASK_ID:-}" >&2
    fi
    launcher_error "Claude weekly usage is ${LC_CLAUDE_WEEKLY_PCT}% (stop at ${LC_CLAUDE_WEEKLY_STOP}%). No Claude launch until the weekly reset; use start-codex-driver.sh (Sol) or agy."
    exit 7
  fi
}

launcher_check_cto_inherited_overrides() {
  [ "${LC_CLAUDE_CTO_WORKSPACE:-0}" = 1 ] || return 0
  if [ -n "${ANTHROPIC_BASE_URL:-}${ANTHROPIC_AUTH_TOKEN:-}${ANTHROPIC_API_KEY:-}" ] \
    || [ -n "${ANTHROPIC_MODEL:-}${ANTHROPIC_DEFAULT_OPUS_MODEL:-}${ANTHROPIC_DEFAULT_SONNET_MODEL:-}" ] \
    || [ -n "${ANTHROPIC_DEFAULT_HAIKU_MODEL:-}${ANTHROPIC_DEFAULT_FABLE_MODEL:-}" ] \
    || [ -n "${CLAUDE_CODE_SUBAGENT_MODEL:-}${CLAUDE_CODE_EFFORT_LEVEL:-}" ] \
    || [ -n "${CLAUDE_CODE_USE_BEDROCK:-}${CLAUDE_CODE_USE_VERTEX:-}${CLAUDE_CODE_USE_FOUNDRY:-}" ] \
    || [ -n "${CLAUDE_CODE_USE_MANTLE:-}${CLAUDE_CODE_USE_ANTHROPIC_AWS:-}" ] \
    || [ -n "${CODEX_CANONICAL_REPO_ROOT:-}${HANDOFF_ISSUE_STREAMS_YAML:-}${SESSION_STREAM_ID:-}" ] \
    || [ -n "${LEARN_UKRAINIAN_DISPATCH_TASK_ID:-}${LU_WRITE_BOUNDARY_BROKER:-}" ] \
    || { [ -n "${LAUNCHER_HARNESS:-}" ] && [ "$LAUNCHER_HARNESS" != claude-code ]; } \
    || [ "${LC_DRIVER_LEASE_ENABLED:-1}" != 1 ]; then
    launcher_error 'CTO_DESIGNATION_OVERRIDE_REFUSED: inherited overrides cannot select this CTO seat.'
    exit 2
  fi
  local arg selector
  for arg in "${LC_FORWARD_ARGS[@]+"${LC_FORWARD_ARGS[@]}"}"; do
    case "$arg" in
      --*)
        selector="${arg%%=*}"
        if [ "$selector" != -- ] && [[ --effort == "$selector"* ]]; then
          launcher_error 'CTO_DESIGNATION_EFFORT_MISMATCH: forwarded effort selectors are refused on the CTO route.'
          exit 2
        fi
        ;;
    esac
  done
}

launcher_extract_claude_cto_role() {
  local arg index=0 found=-1 shaped=0 separator=0 count="${#LC_FORWARD_ARGS[@]}"
  LC_CTO_EXTRACTED_ROLE=""
  while [ "$index" -lt "$count" ]; do
    arg="${LC_FORWARD_ARGS[index]}"
    case "$arg" in
      --append-system-prompt|--append-system-prompt=*) found="$index"; shaped=$((shaped + 1)) ;;
      --append-system-prompt-file*) shaped=$((shaped + 1)) ;;
      --) separator=1 ;;
    esac
    index=$((index + 1))
  done
  if [ "$shaped" != 1 ] || [ "$separator" = 1 ] || [ "$found" -lt 0 ]; then
    return 1
  fi
  arg="${LC_FORWARD_ARGS[found]}"
  if [ "$arg" = --append-system-prompt ]; then
    [ "$((found + 1))" -lt "$count" ] || return 1
    LC_CTO_EXTRACTED_ROLE="${LC_FORWARD_ARGS[found + 1]}"
  else
    LC_CTO_EXTRACTED_ROLE="${arg#*=}"
  fi
}

launcher_verify_cto_designation() {
  if [ "${LC_CLAUDE_CTO_WORKSPACE:-0}" != 1 ] && [ "${LC_CODEX_CTO:-0}" != 1 ]; then
    return 0
  fi
  local py resolved_line rc=0
  py="$(launcher_project_python)" || exit 4
  local -a args=(
    -m "${LC_MACHINERY_PACKAGE}.session_supervisor"
    resolve-cto-designation
    --provider "$LC_PROVIDER"
    --model "$LC_MODEL"
    --effort "$LC_EFFORT"
    --workspace "$LC_ROOT"
    --entrypoint "$0"
    --require-package-entrypoint
    --format tsv
  )
  if [ -n "${CTO_START_EXPECTED_REVISION:-}" ]; then
    args+=(--expected-revision "$CTO_START_EXPECTED_REVISION")
  fi
  if [ -n "${CTO_START_EXPECTED_DIGEST:-}" ]; then
    args+=(--expected-digest "$CTO_START_EXPECTED_DIGEST")
  fi
  if [ -n "${CTO_START_EXPECTED_ROLE_SHA256:-}" ]; then
    args+=(--expected-role-sha256 "$CTO_START_EXPECTED_ROLE_SHA256")
  fi
  if [ "${LC_CODEX_CTO:-0}" = 1 ]; then
    args+=(--account "$LC_CTO_ACCOUNT" --role-file "$LC_CTO_ROLE_FILE")
    resolved_line="$(project_python_run "$py" "${args[@]}")" || rc=$?
  else
    if [ "${LC_MODEL_CLI:-0}" != 1 ]; then
      if [ "$LC_MODEL" = claude-opus-5-5 ]; then
        launcher_error 'CTO_DESIGNATION_OVERRIDE_REFUSED: explicit --model is required for the package CTO launcher.'
        exit 2
      fi
      launcher_error 'CTO_DESIGNATION_MODEL_MISMATCH: no fallback model is admitted for the CTO seat.'
      exit 4
    fi
    if ! launcher_extract_claude_cto_role; then
      launcher_error 'CTO_DESIGNATION_ROLE_MISMATCH: exact operator CTO role prompt is required.'
      exit 4
    fi
    args+=(--claude-config-dir "${CLAUDE_CONFIG_DIR:-}" --role-text-stdin)
    resolved_line="$(printf '%s' "$LC_CTO_EXTRACTED_ROLE" | project_python_run "$py" "${args[@]}")" || rc=$?
    unset LC_CTO_EXTRACTED_ROLE
  fi
  if [ "$rc" -ne 0 ]; then
    exit 4
  fi
  local _prov _acct _mod _eff rev dig tdig _state role_sha _adir
  IFS=$'\t' read -r _prov _acct _mod _eff rev dig tdig _state role_sha _adir <<< "$resolved_line"
  if [ -z "$rev" ] || [ -z "$dig" ] || [ -z "$tdig" ] || [ -z "$role_sha" ]; then
    launcher_error 'CTO_DESIGNATION_POLICY_UNVERIFIED: designation resolver returned incomplete state.'
    exit 4
  fi
  export CTO_DESIGNATION_REVISION="$rev"
  export CTO_DESIGNATION_DIGEST="$dig"
  export CTO_DESIGNATION_TUPLE_DIGEST="$tdig"
  export CTO_DESIGNATION_ROLE_SHA256="$role_sha"
}

launcher_main() {
  LC_PROVIDER="$1"
  LC_MODE="$2"
  LC_PROVIDER_CANARY_RAN=0
  LC_CODEX_CTO=0
  LC_CLAUDE_CTO_WORKSPACE=0
  if [ "$LC_PROVIDER:$LC_MODE:$0" = "codex:driver:$LC_MACHINERY_DIR/start-codex-cto.sh" ]; then
    LC_CODEX_CTO=1
  elif [ "$LC_PROVIDER:$LC_MODE:${0##*/}" = "claude:driver:start-claude-cto.sh" ] && [ -n "${LC_WORKSPACE_ROOT:-}" ]; then
    LC_CLAUDE_CTO_WORKSPACE=1
  fi
  shift 2
  # The caller's argv, without the wrapper's fixed arguments, which the
  # replayed wrapper adds again. Consumed by session_supervisor_exec_successor.
  # shellcheck disable=SC2034
  LC_DRIVER_ORIGINAL_ARGS=("$@")
  # Re-entry must retain --force for the first actual lease acquisition;
  # successor arguments intentionally drop it later in this same startup.
  LC_SCOPE_ORIGINAL_ARGS=("$@")
  # Keep route selection self-contained for minimal/synthetic launchers while
  # sourcing the richer cold-start clause whenever the full checkout is
  # present. Neither path starts an ACP process.
  export LU_AGENT_COMM_TRANSPORT="${LU_AGENT_COMM_TRANSPORT:-acp}"
  if [ -r "$LC_MACHINERY_DIR/lib/fleet_comms_cold_start.sh" ]; then
    # shellcheck source=scripts/lib/fleet_comms_cold_start.sh
    source "$LC_MACHINERY_DIR/lib/fleet_comms_cold_start.sh"
  fi
  launcher_check_cto_inherited_overrides
  launcher_clear_foreign_route_state
  launcher_defaults
  if [ "$LC_CODEX_CTO" = 1 ]; then
    LC_EPIC=epics
    # shellcheck disable=SC2034 # Read by the Codex adapter.
    LC_CTO_ACCOUNT="$2"
    # shellcheck disable=SC2034 # Read by the Codex adapter.
    LC_CTO_ROLE_FILE="$4"
  else
    launcher_parse ${LC_WRAPPER_LAUNCHER_ARGS[@]+"${LC_WRAPPER_LAUNCHER_ARGS[@]}"} "$@"
  fi
  if [ -n "$LC_WRAPPER_FIXED_EPIC" ] && [ "$LC_EPIC" != "$LC_WRAPPER_FIXED_EPIC" ]; then
    launcher_error "${0##*/} fixes the lane '$LC_WRAPPER_FIXED_EPIC'; refusing the caller's lane '$LC_EPIC'."
    exit 2
  fi
  LC_FORWARD_ARGS=(
    ${LC_WRAPPER_PROVIDER_ARGS[@]+"${LC_WRAPPER_PROVIDER_ARGS[@]}"}
    ${LC_FORWARD_ARGS[@]+"${LC_FORWARD_ARGS[@]}"}
  )
  if [ "$LC_PROVIDER" = muse ] && [ "$LC_MODEL" != muse-wonder-full-1.0 ]; then
    launcher_error 'MUSE_MODEL_UNCERTIFIED'
    exit 4
  fi
  # Defaults and parsing set the model before this guard reads it. Reject an
  # uncertified Gemini driver model before scope entry, root resolution, adapter
  # preflight, deployment, or any continuity/lease/canary/provider work. Help
  # remains a read-only request.
  launcher_refuse_uncertified_gemini_driver
  launcher_drop_force_from_successor_args
  launcher_normalize_effort
  launcher_resolve_roots
  if [ "$LC_CODEX_CTO" = 1 ]; then
    # Verify the Codex-specific workspace deployment before any account probe,
    # scope entry, or lease. A live Claude-only workspace cannot select Codex.
    # shellcheck disable=SC1090
    source "$LC_MACHINERY_DIR/launchers/codex.sh"
    launcher_codex_cto_workspace_check || exit 3
    launcher_codex_cto_route || exit 4
  fi
  launcher_publication_path
  launcher_normalize_model
  # shellcheck source=scripts/lib/handoff_identity.sh
  source "$LC_MACHINERY_DIR/lib/handoff_identity.sh"
  # Muse admission runs before generic slot errors and any scope, deploy,
  # lease or CLI activity. Its real-session guard gate has no override.
  if [ "$LC_PROVIDER" = muse ]; then
    source "$LC_MACHINERY_DIR/launchers/muse.sh"
    launcher_adapter_validate
    launcher_adapter_preflight
  fi
  launcher_validate_mode
  launcher_validate_driver_certification
  # Bind package CTO entrypoints to the approved designation before cap, scope or lease.
  launcher_verify_cto_designation
  # Usage errors and certification refusals come first; then the weekly cap.
  launcher_claude_cap_guard
  # Every admitted session, driver or interactive, enters before expensive
  # preparation, import and lease (#9624).
  if [ "$LC_DRY_RUN" = 1 ]; then
    if [ "$LC_MODE" = driver ]; then
      printf 'LAUNCHER_DRY_RUN=1: would enter a verified per-driver memory-limited scope in lu-driver.slice\n'
    else
      printf 'LAUNCHER_DRY_RUN=1: would enter a verified per-session memory-limited scope in lu-driver.slice\n'
    fi
  else
    # shellcheck source=scripts/lib/driver_scope.sh
    source "$LC_MACHINERY_DIR/lib/driver_scope.sh" || exit 6
    launcher_enter_driver_scope || exit 6
  fi
  # Before any adapter check, plane probe or deploy: no core, no launch.
  launcher_load_rules_core
  launcher_export_git_identity || exit 3
  # shellcheck disable=SC1090
  source "$LC_MACHINERY_DIR/launchers/${LC_PROVIDER}.sh"
  launcher_adapter_validate
  # Refuse an unclassified provider option before deploy, import, lease,
  # canary or seed can leave side effects behind a failed launch.
  if [ "$LC_MODE" = "driver" ] && [ "$LC_GOVERNOR" = "0" ]; then
    launcher_validate_provider_option_arity || exit 2
  fi
  # Build Claude's one system-prompt addition or Codex's one developer_instructions
  # setting now, so a refusal cannot follow a deploy, lease or canary.
  if [ "$LC_HARNESS" = claude-code ]; then
    launcher_claude_system_prompt
  elif [ "$LC_HARNESS" = codex ] && [ "$LC_CODEX_CTO" != 1 ]; then
    launcher_codex_developer_instructions
  fi
  launcher_adapter_preflight

  if [ "$LC_DRY_RUN" != "1" ]; then
    if declare -F fleet_comms_warn_if_plane_unreachable >/dev/null 2>&1; then
      fleet_comms_warn_if_plane_unreachable
    fi
  fi

  # Refuse stale hooks and rules. Only enrolled checkouts still deploy at launch.
  # Dry-run reports the planned operation without needing a deployment.
  if [ "$LC_CODEX_CTO" = 1 ]; then
    : # Already verified above, before probing the route.
  elif [ "$LC_DRY_RUN" = "1" ]; then
    if [ -n "${LC_WORKSPACE_ROOT:-}" ]; then
      echo "LAUNCHER_DRY_RUN=1: would verify agent extensions (workspace $LC_ROOT)"
    else
      echo "LAUNCHER_DRY_RUN=1: would deploy agent extensions (agents:deploy)"
    fi
  else
    # shellcheck source=scripts/lib/deploy_extensions.sh
    source "$LC_MACHINERY_DIR/lib/deploy_extensions.sh"
    if [ -n "${LC_WORKSPACE_ROOT:-}" ]; then
      if ! verify_agent_workspace "$LC_ROOT" "$LU_PYTHON"; then
        launcher_error "refusing to launch ${LC_PROVIDER}: workspace agent-extensions verification failed."
        exit 1
      fi
    elif ! deploy_agent_extensions "$LC_ROOT" agents:deploy; then
      launcher_error "refusing to launch ${LC_PROVIDER}: the agent-extensions deploy failed."
      exit 1
    fi
  fi

  if [ "$LC_MODE" = "driver" ] && [ "$LC_GOVERNOR" = "0" ]; then
    local canary_rc=0
    LC_CTO_ROLLOVER_LOCK_FD=""
    launcher_prepare_driver_identity
    if [ "$LC_DRY_RUN" != "1" ] && { [ "$LC_CLAUDE_CTO_WORKSPACE" = 1 ] || [ "$LC_CODEX_CTO" = 1 ]; }; then
      # Fence final receipt/designation verification and Monitor lease claim under
      # the same short lock used by cancel-cto and designation mutations (strict
      # order: optional start.lock -> .cto-rollover.lock), then release before provider exec.
      local cto_lock_root="${LU_STATE_ROOT:-${LEARN_UKRAINIAN_STATE_ROOT:-$LC_DURABLE_HELPER_ROOT}}"
      local cto_lock_dir="$cto_lock_root/.agent/thread-rollovers"
      local cto_lock_path="$cto_lock_dir/.cto-rollover.lock"
      if ! mkdir -p "$cto_lock_dir" || [ -L "$cto_lock_path" ]; then
        launcher_error 'CTO_ROLLOVER_LOCK_UNAVAILABLE: cannot open CTO rollover lock before lease claim.'
        exit 1
      fi
      if ! exec {LC_CTO_ROLLOVER_LOCK_FD}>>"$cto_lock_path"; then
        launcher_error 'CTO_ROLLOVER_LOCK_UNAVAILABLE: cannot open CTO rollover lock before lease claim.'
        exit 1
      fi
      if ! flock -w 30 "$LC_CTO_ROLLOVER_LOCK_FD"; then
        launcher_release_cto_rollover_lock
        launcher_error 'CTO_ROLLOVER_LOCK_TIMEOUT: timed out waiting for CTO rollover lock before lease claim.'
        exit 1
      fi
    fi
    if declare -F launcher_adapter_prelease >/dev/null 2>&1; then
      # Continuity refusal (rollover ambiguity / already-resumed packet) is the
      # legacy public exit 1 — NOT 5, which is reserved for transport
      # degradation (#5958 CI fix; e2e callers pin this contract). Under a dry
      # run the adapter only reports its read-only rollover check (#12567).
      launcher_adapter_prelease || exit 1
    fi
    if [ "${LC_DRIVER_LEASE_ENABLED:-1}" != "1" ]; then
      launcher_release_cto_rollover_lock
      if [ "$LC_CODEX_CTO" = 1 ]; then
        launcher_error 'CTO_CODEX_LEASE_REQUIRED: refusing an unleased CTO session.'
        exit 3
      fi
      printf 'Skipping stream lease and provider canary (untrusted %s route).\n' "$LC_PROVIDER" >&2
      launcher_adapter_exec
      return
    fi
    launcher_inject_driver_agent --check-only || exit 2
    launcher_claim_driver_lease || exit 1
    launcher_release_cto_rollover_lock
    launcher_adapter_canary || canary_rc=$?
    if [ "$canary_rc" -ne 0 ]; then
      launcher_close_failed_driver_lease
      exit "$canary_rc"
    fi
    if [ "$LC_CODEX_CTO" != 1 ]; then launcher_seed_driver_state; fi
    if ! launcher_bind_drive_epic; then
      launcher_close_failed_driver_lease
      exit 2
    fi
  fi
  if [ "$LC_MODE" = "driver" ] && [ "$LC_GOVERNOR" = "1" ] && [ "$LC_DRY_RUN" = "1" ]; then
    printf 'launcher: governor SESSION_EPIC=%s\n' "${SESSION_EPIC:-<unset>}"
  fi
  launcher_adapter_exec
}
