#!/usr/bin/env bash
# Package entrypoint for an explicitly provisioned Codex CTO workspace (#2570).
set -euo pipefail
PACKAGE_DIR="$(CDPATH='' cd -P -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
if [ "${BASH_SOURCE[0]}" != "$PACKAGE_DIR/start-codex-cto.sh" ] || [ -L "${BASH_SOURCE[0]}" ]; then
  printf '%s\n' 'CTO_CODEX_ENTRYPOINT_INVALID: invoke the package launcher by its absolute physical path.' >&2
  exit 3
fi
if [ "$#" = 1 ] && [[ "$1" == --help || "$1" == -h ]]; then
  printf '%s\n' 'Usage: start-codex-cto.sh --account LABEL --role-file ABSOLUTE_PATH' \
    'Requires a verified Codex-enabled CTO workspace. The native harness, Astra model, high effort and epics stream are fixed.'
  exit 0
fi
if [ "$#" != 4 ] || [ "$1" != --account ] || [ -z "$2" ] || [ "$3" != --role-file ] || [[ "$4" != /* ]]; then
  printf '%s\n' 'CTO_CODEX_ARGUMENTS_REFUSED: use --help for the package launch contract.' >&2
  exit 2
fi
if [ -z "${LC_WORKSPACE_ROOT:-}" ]; then
  printf '%s\n' 'LC_WORKSPACE_ROOT_REQUIRED: the package Codex CTO launcher requires its workspace.' >&2
  exit 3
fi
if [ -n "${LAUNCHER_MODEL:-}${LAUNCHER_EFFORT:-}${LAUNCHER_HARNESS:-}${CODEX_CANONICAL_REPO_ROOT:-}" ] \
  || [ -n "${HANDOFF_ISSUE_STREAMS_YAML:-}${SESSION_STREAM_ID:-}" ] \
  || [ -n "${LEARN_UKRAINIAN_DISPATCH_TASK_ID:-}${LU_WRITE_BOUNDARY_BROKER:-}" ]; then
  printf '%s\n' 'CTO_CODEX_ROUTE_CONFLICT: inherited overrides or a dispatched worker cannot select this seat.' >&2
  exit 2
fi
if [ "${LC_DRIVER_LEASE_ENABLED:-1}" != 1 ]; then
  printf '%s\n' 'CTO_CODEX_LEASE_REQUIRED: the package CTO seat requires its fenced lease.' >&2
  exit 2
fi
unset SESSION_EPIC SESSION_SEAT SESSION_HANDOFF_AGENT LU_INBOX_WORKER
unset CLAUDE_NON_INTERACTIVE LEARN_UKRAINIAN_PIPELINE GEMINI_SESSION GROK_AGENT
unset SESSION_BOUNDED_RUNNER CLAUDE_PROFILE_RESOLVER_SH CLAUDE_HANDOFF_IDENTITY_SH
source "$PACKAGE_DIR/lib/launcher_core.sh"
launcher_main codex driver "$@"
