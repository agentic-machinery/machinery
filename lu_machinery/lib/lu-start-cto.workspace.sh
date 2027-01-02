#!/usr/bin/env bash
# lu-start-cto [claude|codex|grok] [a|b] or lu-start-cto --restart
# Render placeholder fields as one quoted shell literal each. Only the service
# launches the provider. The package probe shares the same read-only checks.
cto_start_codex_opt_in() {
  [ "$1" = 1 ] || { echo CTO_CODEX_OPT_IN_REQUIRED >&2; return 4; }
}

cto_start_codex_launcher() {
  [ -n "$1" ] && [[ "$2" == /* ]] && [ -x "$2" ] && [ ! -L "$2" ] \
    || { echo CTO_CODEX_LAUNCHER_UNAVAILABLE >&2; return 4; }
}

cto_start_grok_launcher() {
  [[ "$1" == /* ]] && [ -x "$1" ] && [ ! -L "$1" ] \
    || { echo CTO_GROK_LAUNCHER_UNAVAILABLE >&2; return 4; }
}

cto_start_saved_account() {
  local account
  [ -f "$1" ] && [ ! -L "$1" ] && account=$(< "$1") && [[ "$account" = a || "$account" = b ]] \
    || { echo CTO_ACCOUNT_INVALID >&2; return 4; }
  echo "$account"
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

ACCOUNT_A=@ACCOUNT_A@
ACCOUNT_B=@ACCOUNT_B@

# --here and --recover are compatibility spellings while callers upgrade.
args=()
while (( $# )); do
  case "$1" in
    --restart|--here|--recover) ;;
    --provider) [ "$#" -ge 2 ] || exit 2; shift; args+=(--provider "$1") ;;
    claude|codex|grok) args+=(--provider "$1") ;;
    a|b) args+=(--account "$1") ;;
    -h|--help) head -n 2 "$0" | tail -n 1; exit 0 ;;
    *) echo CTO_PROVIDER_ARGUMENT_INVALID >&2; exit 2 ;;
  esac
  shift
done
exec "${LU_PYTHON:?}" -I -m lu_machinery.ops.cto_service restart "${args[@]}"
