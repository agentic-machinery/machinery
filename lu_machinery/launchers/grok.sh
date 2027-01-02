#!/usr/bin/env bash

# Avoid optional index refresh locks while the primary checkout is used for
# orientation. Task writes still belong in scoped dispatch worktrees.
export GIT_OPTIONAL_LOCKS=0

launcher_grok_cto_route() {
  local route rc=0
  route="$(project_python_run "$LU_PYTHON" -c '
import sys

from lu_machinery.review.model_catalog import (
    fast_variant_refusal,
    grok_wire_model,
    load_model_catalog,
    mode_refusal,
)

catalog = load_model_catalog()
row = catalog.get("models", {}).get("xai-grok5")
if not isinstance(row, dict):
    print("CTO_GROK_ROUTE_UNCERTIFIED: models.xai-grok5 is missing from the model catalog.", file=sys.stderr)
    raise SystemExit(4)
observed = row.get("observed_name")
if observed is None:
    print(
        "CTO_GROK_UNOPENED: Grok 5 is not open yet; enter its observed name at "
        "models.xai-grok5.observed_name in lu_machinery/config/model_catalog.yaml (docs/runbooks/grok-5.md).",
        file=sys.stderr,
    )
    raise SystemExit(4)
for field in ("selector", "reported"):
    value = observed.get(field) if isinstance(observed, dict) else None
    if refusal := fast_variant_refusal("grok", value):
        print(refusal, file=sys.stderr)
        raise SystemExit(4)
if refusal := mode_refusal("xai-grok5", "workspace-write", catalog):
    print(f"CTO_GROK_ROUTE_UNCERTIFIED: {refusal}", file=sys.stderr)
    raise SystemExit(4)
cto = row.get("cto")
if not isinstance(cto, dict):
    print("CTO_GROK_ROUTE_UNCERTIFIED: models.xai-grok5.cto is missing from the model catalog.", file=sys.stderr)
    raise SystemExit(4)
transport = cto.get("transport")
profile = cto.get("context_profile")
effort = cto.get("effort")
wire = grok_wire_model("xai-grok5", catalog)
if refusal := fast_variant_refusal("grok", wire):
    print(refusal, file=sys.stderr)
    raise SystemExit(4)
if (
    transport != "native_grok"
    or profile != "native_grok_cto"
    or not isinstance(effort, str)
    or effort not in row.get("efforts", [])
    or not isinstance(wire, str)
    or not wire
    or any(ch.isspace() for ch in wire)
    or any(ch.isspace() for ch in effort)
):
    print("CTO_GROK_ROUTE_UNCERTIFIED: this release requires the certified native Grok 5 CTO route.", file=sys.stderr)
    raise SystemExit(4)
print(wire, effort, profile)
')" || rc=$?
  if [ "$rc" -ne 0 ]; then
    return "$rc"
  fi
  read -r LC_MODEL LC_EFFORT LC_GROK_CTO_PROFILE <<< "$route"
}

launcher_grok_cto_instructions() {
  local instructions
  instructions="$(project_python_run "$LU_PYTHON" -c '
import sys
from pathlib import Path

from lu_machinery.driver_state import CTO_EPIC, codex_cto_pinned_facts, state_path
from lu_machinery.session_supervisor import SupervisorError, codex_cto_role

try:
    workspace = Path(sys.argv[1])
    role = codex_cto_role(Path(sys.argv[2]), workspace)
    parts = [sys.stdin.read(), role]
    pointer = state_path(CTO_EPIC, workspace)
    if pointer is not None and pointer.exists(follow_symlinks=False):
        parts.append(codex_cto_pinned_facts(workspace))
except (SupervisorError, ValueError):
    raise SystemExit(3)

policy = (
    "Grok 5 coordinator seat policy (#4323, #3980):\n"
    "- Never write, edit, review or judge Ukrainian-language content; route Ukrainian work to Opus 5.6, Sol 6.2 or Neon High.\n"
    "- Never request or accept a fast model variant; keep --no-subagents active.\n"
    "- Use the exported LU_INBOX_WORKER (claude-cto-<session UUID>) as --worker-id and --sender; durable recipient stays claude-cto.\n"  # not-a-parameter: CTO inbox protocol identity
    "- Follow .claude/skills/cto/references/grok.md for startup, waiting, compaction and handover."
)
parts.append(policy)
sys.stdout.write("\n\n".join(part for part in parts if part))
' "$LC_SESSION_ROOT" "$LC_CTO_ROLE_FILE" <<< "$LC_RULES_CORE")" || {
    launcher_error 'CTO_GROK_ROLE_UNVERIFIED: a validated role file and pinned facts are required.'
    return 3
  }
  launcher_check_arg_length "$instructions" 'CTO Grok rules'
  LC_GROK_CTO_RULES="$instructions"
  LC_GROK_CTO_RULES_READY=1
}

launcher_grok_cto_home() {
  local grok_home
  grok_home="$(project_python_run "$LU_PYTHON" -c '
import os
import stat
import sys
from pathlib import Path

workspace = Path(sys.argv[1]).resolve(strict=True)
raw_home = os.environ.get("GROK_HOME") or str(Path.home() / ".grok")
home_path = Path(raw_home)
if not home_path.is_absolute():
    print("CTO_GROK_AUTH_UNAVAILABLE: GROK_HOME must be an absolute path.", file=sys.stderr)
    raise SystemExit(3)
try:
    resolved = home_path.resolve(strict=True)
except OSError:
    print("CTO_GROK_AUTH_UNAVAILABLE: GROK_HOME directory is missing.", file=sys.stderr)
    raise SystemExit(3)
if not resolved.is_dir() or resolved.is_relative_to(workspace):
    print("CTO_GROK_AUTH_UNAVAILABLE: GROK_HOME must be a directory outside the CTO workspace.", file=sys.stderr)
    raise SystemExit(3)
auth = resolved / "auth.json"
try:
    info = os.lstat(auth)
except OSError:
    print("CTO_GROK_AUTH_UNAVAILABLE: Grok login file auth.json is missing in GROK_HOME.", file=sys.stderr)
    raise SystemExit(3)
if not stat.S_ISREG(info.st_mode) or info.st_size <= 0:
    print("CTO_GROK_AUTH_UNAVAILABLE: Grok login file auth.json is invalid or empty.", file=sys.stderr)
    raise SystemExit(3)
print(resolved)
' "$LC_SESSION_ROOT")" || return 3
  export GROK_HOME="$grok_home"
}

launcher_grok_cto_trust() {
  project_python_run "$LU_PYTHON" -c '
import os
import stat
import sys
import tomllib
from pathlib import Path

workspace = Path(sys.argv[1]).resolve(strict=True)
grok_home = Path(os.environ.get("GROK_HOME") or str(Path.home() / ".grok")).resolve(strict=True)
trust_file = grok_home / "trusted_folders.toml"
try:
    fd = os.open(trust_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("not a regular file")
        data = tomllib.loads(handle.read(131072).decode("utf-8"))  # not-a-parameter: bounded file read limit
except (OSError, UnicodeDecodeError, ValueError, tomllib.TOMLDecodeError):
    print(
        f"CTO_GROK_WORKSPACE_UNTRUSTED: workspace is not trusted in GROK_HOME/trusted_folders.toml; "
        f"run \x27grok --cwd {workspace} --trust inspect --json\x27 once (docs/runbooks/grok-5.md).",
        file=sys.stderr,
    )
    raise SystemExit(3)

folders = data.get("folders")
entry = folders.get(str(workspace)) if isinstance(folders, dict) else None
if not isinstance(entry, dict) or entry.get("trusted") is not True:
    print(
        f"CTO_GROK_WORKSPACE_UNTRUSTED: workspace is not trusted in GROK_HOME/trusted_folders.toml; "
        f"run \x27grok --cwd {workspace} --trust inspect --json\x27 once (docs/runbooks/grok-5.md).",
        file=sys.stderr,
    )
    raise SystemExit(3)
' "$LC_SESSION_ROOT" || return 3
}

launcher_grok_cto_binary() {
  LC_CTO_GROK_BINARY="$(type -P -- grok)" || {
    launcher_error 'CTO_GROK_CLI_UNAVAILABLE: native grok CLI is required.'
    return 3
  }
  project_python_run "$LU_PYTHON" -c '
import os
import sys

from lu_machinery.dispatcher.providers.grok import CliBuildError, cli_build

try:
    cli_build(sys.argv[1], os.environ)
except CliBuildError as exc:
    print(f"CTO_GROK_CLI_UNSUPPORTED: {exc}", file=sys.stderr)
    raise SystemExit(3)
' "$LC_CTO_GROK_BINARY" || return 3
}

launcher_adapter_validate() {
  if [ "${LC_GROK_CTO:-0}" != 1 ]; then
    launcher_error 'GROK_DISPATCH_ONLY: use start-grok-cto.sh for the CTO seat or dispatch --agent grok for workers.'
    exit 2
  fi
  if [ "${LU_RULES_SEAT:-}" = content ] || [ "${LC_RULES_SEAT:-}" = content ]; then
    launcher_error 'GROK_UKRAINIAN_REFUSED: Grok 5 cannot run on a Ukrainian content seat; route Ukrainian work to other models.'
    exit 2
  fi
  project_python_run "$LU_PYTHON" -c '
import sys
from lu_machinery.review.model_catalog import fast_variant_refusal

if refusal := fast_variant_refusal("grok", sys.argv[1]):
    print(refusal, file=sys.stderr)
    raise SystemExit(4)
' "$LC_MODEL" || exit $?
}

launcher_adapter_preflight() {
  export PROJECT_DIR="$LC_SESSION_ROOT"
  # shellcheck source=scripts/lib/profile_resolver.sh
  source "$LC_MACHINERY_DIR/lib/profile_resolver.sh"
  if ! resolve_context_profile "${LC_GROK_CTO_PROFILE:-native_grok_cto}" xai-grok5 cto \
    || [ "${LEARN_UKRAINIAN_TRUSTED:-0}" != 1 ]; then
    launcher_error 'CTO_GROK_PROFILE_UNTRUSTED: a trusted native Grok CTO context profile is required.'
    return 3
  fi
  export LEARN_UKRAINIAN_REQUESTED_MODEL_ID="$LC_MODEL"
  export GROK_SESSION=1
  export GROK_DISABLE_AUTOUPDATER=1
  LC_AUTH_SOURCE='grok-cli-oauth'
  LC_DRIVER_LEASE_ENABLED=1  # not-a-parameter: boolean lease-required flag
  launcher_grok_cto_instructions || return 3
  if [ "$LC_DRY_RUN" = 1 ]; then
    printf '%s\n' 'LAUNCHER_DRY_RUN=1: would verify GROK_HOME login, workspace trust and native grok 1.x binary'
    return 0
  fi
  launcher_grok_cto_home && launcher_grok_cto_trust && launcher_grok_cto_binary || return 3
}

launcher_adapter_lease_exempt() {
  return 1
}

launcher_adapter_canary() {
  if [ "$LC_DRY_RUN" = 1 ]; then
    LC_GROK_SESSION_ID='<generated-uuid>'
    export LU_INBOX_WORKER="claude-cto-${LC_GROK_SESSION_ID}"
    printf '%s\n' 'LAUNCHER_DRY_RUN=1: would mint session UUID, bind CTO capsule and initialize session record'
    return 0
  fi
  local session_id
  session_id="$(project_python_run "$LU_PYTHON" -c '
import os
import sys
import uuid
from pathlib import Path

from lu_machinery.agent_runtime.adapters.grok_build import grok_session_dir, resolve_grok_home
from lu_machinery.lib.session_record import update_session
from lu_machinery.session_streams.hooks import lease_from_environment
from lu_machinery.session_supervisor import bind_cto_capsule

workspace = Path(sys.argv[1])
wire_model = sys.argv[2]
context_window = int(sys.argv[3]) if sys.argv[3].isdigit() and int(sys.argv[3]) > 0 else 1_000_000
session_id = str(uuid.uuid4())
lease = lease_from_environment()
bind_cto_capsule(lease, session_id, "start-grok-cto.sh", bind=True)
usage_path = grok_session_dir(resolve_grok_home(), workspace, session_id) / "usage.json"
update_session(
    session_id,
    transcript_path=str(usage_path),
    source="startup",
    observed_model=wire_model,
    agent_type="cto",
    profile_id="native_grok_cto",
    observed_context_window=context_window,
    provenance="start-grok-cto",
    state_root=Path(os.environ["LU_STATE_ROOT"]),
)
print(session_id)
' "$LC_SESSION_ROOT" "$LC_MODEL" "${LEARN_UKRAINIAN_MAIN_CONTEXT_WINDOW_TOKENS:-0}")" || {  # not-a-parameter: profile resolver supplies window
    launcher_error 'CTO_GROK_SESSION_BIND_FAILED: could not bind native session ID to CTO capsule.'
    return 1
  }
  LC_GROK_SESSION_ID="$session_id"
  export LC_GROK_SESSION_ID
  export LEARN_UKRAINIAN_SESSION_ID="$session_id"
  export LU_INBOX_WORKER="claude-cto-${session_id}"
  export LEARN_UK_HOOK_RECIPIENT=claude-cto  # not-a-parameter: fixed CTO durable recipient identity
  LC_PROVIDER_CANARY_RAN=1
}

launcher_adapter_exec() {
  [ "${LC_GROK_CTO_RULES_READY:-0}" = 1 ] || {
    launcher_error 'CTO Grok rules not prepared.'
    exit 1
  }
  local rules_arg="$LC_GROK_CTO_RULES"
  if [ "$LC_DRY_RUN" = 1 ]; then
    rules_arg='<CTO policy>'
  fi
  local cmd=(
    "${LC_CTO_GROK_BINARY:-grok}"
    --cwd "$LC_SESSION_ROOT"
    -m "$LC_MODEL"
    --effort "$LC_EFFORT"
    --permission-mode bypassPermissions
    --always-approve
    --no-plan
    --no-subagents
    -s "${LC_GROK_SESSION_ID:-<generated-uuid>}"
    --rules "$rules_arg"
  )
  cmd+=("${LC_FORWARD_ARGS[@]}")
  if [ "$LC_DRY_RUN" = 1 ]; then
    printf 'LAUNCHER_DRY_RUN=1: credential_source=%s\nwould exec ' "$LC_AUTH_SOURCE"
    launcher_print_argv "${cmd[@]}"
    printf '\n'
    return 0
  fi
  launcher_exec_command "${cmd[@]}"
}
