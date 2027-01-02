"""One service owns the CTO terminal. Only the launcher owns a stream claim."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import select
import shlex
import stat
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lu_machinery.common import json_depth
from lu_machinery.host_context import HostContext, hook_environment, load_host_context
from lu_machinery.lib.session_record import read_record, validate_session_id
from lu_machinery.orchestration.cto_start_probe import pause_remaining
from lu_machinery.orchestration.issue_stream_audit import load_registry
from lu_machinery.orchestration.process_identity import CommandResult, run_command
from lu_machinery.orchestration.task_family.storage import atomic_write_json, atomic_write_text
from lu_machinery.session_streams.hooks import lease_from_environment
from lu_machinery.session_streams.model import Lease, parse_timestamp
from lu_machinery.session_supervisor import cto_start_policy
from lu_machinery.session_supervisor.remote import RemoteEpicClient, RemoteSupervisorError, lease_digest

UNIT = "lu-cto.service"
PACKAGE = Path(__file__).resolve().parents[1]
START_SECONDS = 600
PROBE_SECONDS = 5
SCOPES = ("lu-driver-claude-epics-*.scope", "lu-driver-codex-epics-*.scope", "lu-driver-grok-epics-*.scope")
PROVIDERS = ("claude", "codex", "grok")  # not-a-parameter: fixed CTO provider enum
_GROK_UNOPENED_DETAIL = (
    "Grok 5 is not open yet; enter its observed name at "
    "models.xai-grok5.observed_name in lu_machinery/config/model_catalog.yaml (docs/runbooks/grok-5.md)."
)


class Refused(RuntimeError):
    """Only public reason codes go to the journal and status output."""

    def __init__(self, code: str, detail: str | None = None) -> None:
        self.code = code
        self.detail = detail
        super().__init__(f"{code}: {detail}" if detail else code)


class FastModelReported(Refused):
    """A Grok session reported a banned fast variant and must stop immediately."""

    def __init__(self) -> None:
        super().__init__(
            "CTO_GROK_FAST_MODEL_REPORTED",
            "fast_model_reported: Grok session reported a fast model variant.",
        )


def _require_grok_open() -> None:
    from lu_machinery.review.model_catalog import (
        fast_variant_refusal,
        grok_wire_model,
        load_model_catalog,
        mode_refusal,
    )

    catalog = load_model_catalog()
    row = catalog.get("models", {}).get("xai-grok5")
    if not isinstance(row, dict):
        raise Refused("CTO_GROK_ROUTE_UNCERTIFIED")
    observed = row.get("observed_name")
    if observed is None:
        raise Refused("CTO_GROK_UNOPENED", _GROK_UNOPENED_DETAIL)
    for field in ("selector", "reported"):
        value = observed.get(field) if isinstance(observed, dict) else None
        if refusal := fast_variant_refusal("grok", value):
            raise Refused("CTO_GROK_FAST_MODEL_REFUSED", refusal)
    if mode_refusal("xai-grok5", "workspace-write", catalog):
        raise Refused("CTO_GROK_ROUTE_UNCERTIFIED")
    cto = row.get("cto")
    wire = grok_wire_model("xai-grok5", catalog)
    if refusal := fast_variant_refusal("grok", wire):
        raise Refused("CTO_GROK_FAST_MODEL_REFUSED", refusal)
    if (
        not isinstance(cto, dict)
        or cto.get("transport") != "native_grok"
        or cto.get("context_profile") != "native_grok_cto"
        or cto.get("effort") not in row.get("efforts", [])
        or not isinstance(wire, str)
        or not wire
    ):
        raise Refused("CTO_GROK_ROUTE_UNCERTIFIED")


def _read(path: Path) -> str:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise ValueError("invalid input file")
        raw = handle.read(16385)
        if len(raw) > 16384:
            raise ValueError("oversized input file")
        return raw.decode()


def _setting(path: Path, choices: tuple[str, ...]) -> str:
    try:
        value = _read(path).rstrip("\n")
    except FileNotFoundError:
        if path.name == "cto-provider":
            print("CTO_PROVIDER_MISSING: defaulting to claude", file=sys.stderr)
            return "claude"
    except (OSError, ValueError):
        pass
    else:
        if value in choices:
            return value
    raise Refused("CTO_PROVIDER_INVALID" if path.name == "cto-provider" else "CTO_ACCOUNT_INVALID")


def selection(ctx: HostContext, provider: str | None = None, account: str | None = None) -> tuple[str, str]:
    """Serialize readers and writers of the two existing settings. Publish the provider last."""
    cfg = ctx.cto.config_dir
    fd = os.open(cfg, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        chosen = provider or _setting(cfg / "cto-provider", PROVIDERS)
        if chosen == "codex":
            if account:
                raise Refused("CTO_CODEX_CLAUDE_ACCOUNT_CONFLICT")
            policy = cto_start_policy(ctx.cto.starter)
            if policy["CODEX_ENABLED"] != "1":
                raise Refused("CTO_CODEX_OPT_IN_REQUIRED")
            label = policy["CODEX_ACCOUNT"]
        elif chosen == "grok":
            if account:
                raise Refused("CTO_GROK_CLAUDE_ACCOUNT_CONFLICT")
            _require_grok_open()
            label = "default"
        else:
            label = account or _setting(cfg / "claude-account", ("a", "b"))
        if account:
            atomic_write_text(cfg / "claude-account", account + "\n")
        if provider:
            atomic_write_text(cfg / "cto-provider", provider + "\n")
        return chosen, label
    finally:
        os.close(fd)


def _call(*args: str) -> CommandResult:
    return run_command(list(args), cwd=PACKAGE, timeout_s=30)


@dataclass(frozen=True)
class _Pane:
    window: str
    pane: str
    pid: int
    live: bool
    previous: int | None

    @property
    def target(self) -> str:
        return f"=cto:{self.window}.{self.pane}"


def _terminal() -> tuple[bool, _Pane | None]:
    """Return session presence and its unique service pane, independent of focus.

    Match the service argv (including pre-upgrade launches) inside tmux. Never
    return the launch environment or inspect the contents of the screen.
    """
    result = _call("tmux", "list-panes", "-a", "-f", "#{==:#{session_name},cto}", "-F",
                   "#{window_id} #{pane_id} #{pane_pid} #{pane_dead} "
                   "#{m:env -i *LU_CTO_INVOCATION=* bash --noprofile --norc -c * cto * * *,#{pane_start_command}} "
                   "#{?#{m:env -i LU_CTO_PREVIOUS=* printf *,#{pane_start_command}},#{pane_start_command},-}")
    if result.returncode:
        # Distinguish an absent server from an inaccessible or wedged one.
        if result.returncode == 1 and ("no server running" in result.stderr or "No such file or directory" in result.stderr):
            return False, None
        raise Refused("CTO_TERMINAL_UNKNOWN")
    seat = None
    for line in result.stdout.splitlines():
        match = re.fullmatch(r"(@\d+) (%\d+) (\d+) ([01]) ([01]) (?:-|env -i LU_CTO_PREVIOUS=(\d+) printf .*)", line)
        if not match:
            raise Refused("CTO_TERMINAL_UNKNOWN")
        window, pane, pid, dead, launcher, previous = match.groups()
        if launcher == "0" and not previous:
            continue
        if seat:
            raise Refused("CTO_TERMINAL_AMBIGUOUS")
        seat = _Pane(window, pane, int(pid), launcher == "1" and dead == "0", int(previous) if previous else None)
    return bool(result.stdout.strip()), seat


def _live_pane() -> str | None:
    _, seat = _terminal()
    return seat.pane if seat and seat.live else None


def _require_exit(pid: int) -> None:
    # respawn-pane closes the PTY, but a process can ignore the hangup.
    try:
        fd = os.pidfd_open(pid)
    except ProcessLookupError:
        return
    try:
        poller = select.poll()
        poller.register(fd, select.POLLIN)
        if not any(events & select.POLLIN for _, events in poller.poll(2000)):
            raise Refused("CTO_PREDECESSOR_ALIVE")
    finally:
        os.close(fd)


def _scopes() -> list[str]:
    result = _call("systemctl", "--user", "list-units", "--all", "--plain", "--no-legend", "--no-pager", *SCOPES)
    if result.returncode:
        raise Refused("CTO_SCOPES_UNKNOWN")
    units = []
    for line in result.stdout.splitlines():
        fields = line.split()
        if len(fields) < 4 or not re.fullmatch(r"lu-driver-(claude|codex|grok)-epics-[a-zA-Z0-9_-]+\.scope", fields[0]):
            raise Refused("CTO_SCOPES_UNKNOWN")
        if fields[2] != "inactive":
            units.append(fields[0])
    return units


def receipt(ctx: HostContext) -> tuple[Lease, dict[str, str]] | None:
    path = ctx.cto.workspace / ".claude/epics-epic/session-lease.env"
    try:
        raw = _read(path)
    except FileNotFoundError:
        return None
    env: dict[str, str] = {}
    for line in raw.splitlines():
        export, pair = shlex.split(line)
        key, value = pair.split("=", 1)
        if export != "export" or key in env:
            raise Refused("CTO_RECEIPT_INVALID")
        env[key] = value
    if not env:
        raise Refused("CTO_RECEIPT_INVALID")
    if "LU_MONITOR_HOST_ID" not in env:
        # Older launcher receipts predate the host field. Monitor still
        # compares the digest and fences release against the entire claim.
        from lu_machinery.api.occupancy_local import resolve_launcher_host_id

        env["LU_MONITOR_HOST_ID"] = resolve_launcher_host_id()
    lease = lease_from_environment(env)
    if lease.stream_id != f"epic:{load_registry()['epics'][0]}" or (lease.holder.agent, lease.holder.harness) not in {
        ("claude", "claude-code"), ("codex", "codex-cli"), ("grok", "grok-cli"),
    }:
        raise Refused("CTO_RECEIPT_INVALID")
    return lease, env


def _held(client: RemoteEpicClient, lease: Lease) -> bool:
    current = client.stream(lease.stream_id, digest_limit=1)["lease"]
    return bool(
        current and current["state"] == "active" and current["stream_id"] == lease.stream_id
        and current["lease_digest"] == lease_digest(lease) and parse_timestamp(current["expires_at"]) > datetime.now(UTC)
    )


def _retain(target: str) -> list[str]:
    return ["set-option", "-p", "-t", target, "remain-on-exit", "on", ";",
            "set-option", "-p", "-t", target, "remain-on-exit-format", "CTO restarting..."]


def clear(ctx: HostContext) -> None:
    _, seat = _terminal()
    if seat and seat.live:
        # Keep the old PID in the stopped pane across stop-post and start-pre.
        result = _call("tmux", *_retain(seat.target), ";", "respawn-pane", "-k", "-t", seat.target,
                       "env", "-i", f"LU_CTO_PREVIOUS={seat.pid}", "printf", "CTO restarting...\n")
        if result.returncode:
            raise Refused("CTO_TERMINAL_STOP_FAILED")
    for unit in _scopes():
        _call("bash", "-c", 'source "$1" && driver_scope_collect "$2"', "collect",
              str(PACKAGE / "lib/driver_scope.sh"), unit)
    if seat and (seat.live or seat.previous is not None):
        _require_exit(seat.previous if seat.previous is not None else seat.pid)
    if _live_pane() or _scopes():
        raise Refused("CTO_PREDECESSOR_ALIVE")
    saved = receipt(ctx)
    if saved:
        client = RemoteEpicClient(base=ctx.monitor_url)
        if _held(client, saved[0]):
            client.release(saved[0])


# The pane waits for exactly one launcher. Never journal provider output or the role.
_PANE = r"""
set -eu
package=$1
source "$package/lib/lu-start-cto.workspace.sh"
shift
reason=CTO_LAUNCHER_EXITED
refuse() { reason=$1; exit 4; }
finish() {
    local rc=$? file
    if [[ "$reason" = CTO_LAUNCHER_EXITED ]]; then
        case "$rc" in
            1) reason=CTO_LAUNCH_OR_CLAIM_FAILED ;;
            2) reason=CTO_LAUNCH_ARGUMENTS_REFUSED ;;
            3) reason=CTO_PREFLIGHT_REFUSED ;;
            4) reason=CTO_MODEL_REFUSED ;;
            5) reason=CTO_TRANSPORT_UNAVAILABLE ;;
            6) reason=CTO_SCOPE_REFUSED ;;
            7) if [[ "$1" = claude ]]; then reason=CTO_CLAUDE_USAGE_REFUSED; fi ;;
        esac
    fi
    timeout 2s logger -t lu-cto -- "$reason exit=$rc" || :
    # Diagnostics only. A stale exit can never affect admission.
    if file=$(mktemp "$CFG/.cto-exit.XXXXXXXX"); then
        printf '%s %s %s\n' "$LU_CTO_INVOCATION" "$reason" "$rc" > "$file" && mv -T -- "$file" "$CFG/cto-last-exit"
    fi
    exit "$rc"
}
trap 'finish "$1"' EXIT
cd -- "$REPO"
if [[ ! -f "$SELECTOR_PROFILE" || -L "$SELECTOR_PROFILE" ]]; then refuse CTO_PROFILE_INVALID; fi
source "$SELECTOR_PROFILE" || refuse CTO_PROFILE_INVALID
[[ -n "${LU_FLEET_REPO_SELECTOR_FILE:-}" && -n "${LU_FLEET_REPO_SELECTOR_FILE//[[:space:]]/}" ]] || refuse CTO_PROFILE_INVALID
export LU_FLEET_REPO_SELECTOR_FILE LC_WORKSPACE_ROOT="$REPO"
role=$CFG/CTO-ROLE-PROMPT.txt
cto_start_role "$role" || refuse CTO_ROLE_UNREADABLE
if [ "$1" = codex ]; then
    cto_start_codex_opt_in "$CODEX_ENABLED" || refuse CTO_CODEX_OPT_IN_REQUIRED
    cto_start_codex_launcher "$2" "$CODEX_LAUNCHER" || refuse CTO_CODEX_LAUNCHER_UNAVAILABLE
    "$CODEX_LAUNCHER" --account "$2" --role-file "$role"
elif [ "$1" = grok ]; then
    grok_launcher=$package/start-grok-cto.sh
    cto_start_grok_launcher "$grok_launcher" || refuse CTO_GROK_LAUNCHER_UNAVAILABLE
    "$grok_launcher" --role-file "$role"
else
    cto_start_claude_auth "$2" "$CLAUDE_CONFIG_DIR" || refuse CTO_ACCOUNT_UNAVAILABLE
    export CLAUDE_CODE_EXPERIMENTAL_CODE_MODE=1
    # A suggested prompt in the empty input box reads as a human draft, which the idle wake never touches.
    export CLAUDE_CODE_ENABLE_PROMPT_SUGGESTION=false
    role_text=$(cat "$role") || refuse CTO_ROLE_UNREADABLE
    [[ -n "$role_text" ]] || refuse CTO_ROLE_UNREADABLE
    # The launcher reads the model from config/driver_lanes.json, not from the rendered MODEL.
    "$LAUNCHER" --epic epics --effort "$EFFORT" "$KICK" \
      -- --dangerously-skip-permissions --append-system-prompt "$role_text"
fi
"""


def launch(ctx: HostContext, provider: str, account: str) -> str:
    policy = cto_start_policy(ctx.cto.starter)
    launcher = PACKAGE / f"start-{provider}-cto.sh"
    policy_launcher_ok = (
        policy["LAUNCHER"] == str(PACKAGE / "start-claude-cto.sh")
        and launcher.is_file()
        and os.access(launcher, os.X_OK)
        if provider == "grok"  # not-a-parameter: fixed CTO provider discriminator
        else policy["CODEX_LAUNCHER" if provider == "codex" else "LAUNCHER"] == str(launcher)
    )
    if (policy["REPO"] != str(ctx.cto.workspace) or policy["CFG"] != str(ctx.cto.config_dir)
            or not policy_launcher_ok
            or not policy["SELECTOR_PROFILE"].startswith("/") or launcher.is_symlink()
            or (provider == "codex" and (policy["CODEX_ENABLED"], policy["CODEX_ACCOUNT"]) != ("1", account))):
        raise Refused("CTO_LAUNCH_POLICY_INVALID")
    env = {k: os.environ[k] for k in ("PATH", "HOME", "USER", "LANG", "SHELL", "XDG_RUNTIME_DIR",
           "DBUS_SESSION_BUS_ADDRESS", "LU_HOST_CONTEXT", "LU_CONFIG_DIR", "GROK_HOME") if k in os.environ}
    env.update(hook_environment(ctx), LU_CTO_INVOCATION=os.environ["INVOCATION_ID"],
               TERM="tmux-256color", COLORTERM="truecolor")
    env.update({key: value for key, value in policy.items() if not key.startswith("ACCOUNT_")})
    if provider == "claude":
        env["CLAUDE_CONFIG_DIR"] = policy[f"ACCOUNT_{account.upper()}"]
    args = ["-c", policy["REPO"], "env", "-i", *(f"{k}={v}" for k, v in env.items()),
            "bash", "--noprofile", "--norc", "-c", _PANE, "cto", str(PACKAGE), provider, account]
    args = [arg[:-1] + r"\;" if arg.endswith(";") else arg for arg in args]
    present, seat = _terminal()
    if seat:
        if seat.live:
            raise Refused("CTO_PREDECESSOR_ALIVE")
        if seat.previous is not None:
            _require_exit(seat.previous)
        # The launcher checks its parent against the active pane in =cto:.
        result = _call("tmux", "select-window", "-t", f"=cto:{seat.window}", ";",
                       "select-pane", "-t", seat.target, ";", "respawn-pane", "-k", "-t", seat.target, *args)
        if result.returncode:
            raise Refused("CTO_TERMINAL_START_FAILED")
        return seat.pane
    # Only new-session can start a server. It must outlive the service.
    create = (["tmux", "new-window", "-t", "=cto:"] if present else
              ["systemd-run", "--user", "--scope", "--quiet", "--collect", "--expand-environment=no",
               "--", "tmux", "new-session", "-d", "-s", "cto"])
    result = _call(*create, "-P", "-F", "#{pane_id}", *args, ";", *_retain("=cto:"))
    if result.returncode or not re.fullmatch(r"%\d+", result.stdout.strip()):
        raise Refused("CTO_TERMINAL_START_FAILED")
    return result.stdout.strip()


def _grok_has_fast_model(obj: Any) -> bool:
    if isinstance(obj, list):
        return any(_grok_has_fast_model(item) for item in obj)
    if not isinstance(obj, dict):
        return False
    for key in ("modelUsage", "models"):
        mapping = obj.get(key)
        if isinstance(mapping, dict) and (
            any("fast" in str(name).casefold() for name in mapping)
            or any(_grok_has_fast_model(entry) for entry in mapping.values())
        ):
            return True
    for key in (
        "model", "model_id", "modelId", "current_model_id", "primaryModelId",
        "served_model", "new_model_id", "requested_model", "actual_model",
    ):
        value = obj.get(key)
        if isinstance(value, str) and "fast" in value.casefold():
            return True
    for key in ("params", "_meta", "update", "session", "usage", "turn_usage", "payload", "message"):
        nested = obj.get(key)
        if isinstance(nested, dict) and _grok_has_fast_model(nested):
            return True
    for key in ("turns", "events", "updates"):
        items = obj.get(key)
        if isinstance(items, list) and any(_grok_has_fast_model(item) for item in items):
            return True
    return False


def _grok_positive_tokens(obj: Any) -> bool:
    if not isinstance(obj, dict):
        return False
    for key in ("input_tokens", "inputTokens", "output_tokens", "outputTokens", "total_tokens", "totalTokens", "modelCalls"):
        value = obj.get(key)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return True
    for key in ("session", "params", "_meta", "update", "usage", "turn_usage", "payload", "message"):
        nested = obj.get(key)
        if isinstance(nested, dict) and _grok_positive_tokens(nested):
            return True
    for key in ("modelUsage", "models"):
        mapping = obj.get(key)
        if isinstance(mapping, dict) and any(_grok_positive_tokens(entry) for entry in mapping.values()):
            return True
    turns = obj.get("turns")
    return isinstance(turns, list) and any(_grok_positive_tokens(turn) for turn in turns)


def _read_grok_json(path: Path, *, max_depth: int) -> tuple[Any, float] | None:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        with os.fdopen(fd, "rb") as handle:
            st = os.fstat(handle.fileno())
            if not stat.S_ISREG(st.st_mode):
                return None
            raw = handle.read(2 * 1024 * 1024 + 1)  # not-a-parameter: bounded session record read limit
            if len(raw) > 2 * 1024 * 1024:  # not-a-parameter: bounded session record read limit
                return None
            return json_depth.loads(raw.decode("utf-8"), max_depth=max_depth), st.st_mtime
    except (OSError, UnicodeDecodeError, ValueError, RecursionError):
        return None


def _grok_session_scan(session_dir: Path, start: datetime | None) -> bool:
    """Scan all present Grok session records for fast models (always) and fresh token usage."""
    summary_loaded = _read_grok_json(session_dir / "summary.json", max_depth=32)  # not-a-parameter: JSON parse safety bound
    if summary_loaded is not None and _grok_has_fast_model(summary_loaded[0]):
        raise FastModelReported()
    positive = False
    usage_loaded = _read_grok_json(session_dir / "usage.json", max_depth=64)  # not-a-parameter: JSON parse safety bound
    if usage_loaded is not None:
        data, mtime = usage_loaded
        if _grok_has_fast_model(data):
            raise FastModelReported()
        if start is not None and mtime >= start.timestamp() and _grok_positive_tokens(data):
            positive = True
    for stream_name in ("updates.jsonl", "events.jsonl"):
        stream_file = session_dir / stream_name
        try:
            fd = os.open(stream_file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        except OSError:
            continue
        try:
            with os.fdopen(fd, "r", encoding="utf-8") as handle:
                st = os.fstat(handle.fileno())
                if not stat.S_ISREG(st.st_mode):
                    continue
                fresh = start is not None and st.st_mtime >= start.timestamp()
                for line in handle:
                    if not line.strip():
                        continue
                    try:
                        event = json_depth.loads(line, max_depth=64)  # not-a-parameter: JSON parse safety bound
                    except (ValueError, RecursionError):
                        continue
                    if _grok_has_fast_model(event):
                        raise FastModelReported()
                    if fresh and _grok_positive_tokens(event):
                        positive = True
        except FastModelReported:
            raise
        except (OSError, UnicodeDecodeError):
            continue
    return positive


def _grok_usage(path: Path, session: str, start: datetime) -> bool:
    session_dir = path.parent
    if session_dir.is_symlink() or session_dir.name != session or path.name not in {"usage.json", "updates.jsonl", "events.jsonl"}:
        return False
    return _grok_session_scan(session_dir, start)


def _check_grok_fast_model(ctx: HostContext, session: str) -> None:
    from lu_machinery.agent_runtime.adapters.grok_build import grok_session_dir, resolve_grok_home
    from lu_machinery.review.model_catalog import fast_variant_refusal

    record = read_record(session, state_root=ctx.state_root)
    if not record:
        return
    if fast_variant_refusal("grok", record.get("observed_model_id")):
        raise FastModelReported()
    path = (
        Path(record["transcript_path"])
        if record.get("transcript_path")
        else grok_session_dir(resolve_grok_home(), ctx.cto.workspace, session) / "usage.json"
    )
    session_dir = path.parent
    if not session_dir.is_symlink() and session_dir.name == session and session_dir.is_dir():
        _grok_session_scan(session_dir, None)


def _usage(ctx: HostContext, record: dict[str, Any], provider: str, start: datetime) -> bool:
    if provider == "grok":  # not-a-parameter: fixed CTO provider discriminator
        from lu_machinery.agent_runtime.adapters.grok_build import grok_session_dir, resolve_grok_home
        from lu_machinery.review.model_catalog import fast_variant_refusal

        if fast_variant_refusal("grok", record.get("observed_model_id")):
            raise FastModelReported()
        session = record["session_id"]
        path = (
            Path(record["transcript_path"])
            if record.get("transcript_path")
            else grok_session_dir(resolve_grok_home(), ctx.cto.workspace, session) / "usage.json"
        )
        return _grok_usage(path, session, start)
    if (record.get("observed_context_used_tokens", 0) > 0
            and record.get("observed_context_used_at_epoch", 0) >= int(start.timestamp())):
        return True
    session = record["session_id"]
    if provider == "codex" and not record.get("transcript_path"):
        from lu_machinery.agent_runtime.codex_hook_probe import cto_codex_home

        policy = cto_start_policy(ctx.cto.starter)
        home = cto_codex_home(policy["CODEX_ACCOUNT"], ctx.cto.workspace)
        path, = (home / "sessions").glob(f"*/*/*/rollout-*-{session}.jsonl")
    elif record.get("transcript_path"):
        path = Path(record["transcript_path"])
    else:
        return False
    if path.is_symlink() or not path.is_file() or path.stat().st_mtime < start.timestamp():
        return False
    if provider == "claude":
        from lu_machinery.api.telemetry.transcript_tokens import parse_transcript_tokens

        return path.stem == session and parse_transcript_tokens(path) is not None
    if not path.stem.endswith("-" + session):
        return False
    with path.open(encoding="utf-8") as file:
        for line in file:
            event = json_depth.loads(line, max_depth=64)
            payload = event.get("payload")
            if event.get("type") == "event_msg" and isinstance(payload, dict) and payload.get("type") == "token_count":
                usage = (payload.get("info") or {}).get("total_token_usage") or {}
                if usage.get("input_tokens", 0) > 0:
                    return True
    return False


def back(ctx: HostContext, provider: str, start: datetime) -> str | None:
    saved = receipt(ctx)
    if not saved:
        return None
    lease, env = saved
    if lease.holder.agent != provider or env.get("LU_CTO_INVOCATION") != os.environ["INVOCATION_ID"]:
        return None
    capsule = Path(env["SESSION_SUPERVISOR_CAPSULE_PATH"])
    if capsule.parent != ctx.state_root / ".agent/session-capsules" / lease.stream_id.replace(":", "-"):
        raise Refused("CTO_CAPSULE_INVALID")
    record = json_depth.loads(_read(capsule), max_depth=8)
    session = record.get("native_session_id")
    if (not isinstance(session, str) or not validate_session_id(session)
            or record["lease_id"] != lease.lease_id or record["session_id"] != lease.session_id):
        return None
    usage = read_record(session, state_root=ctx.state_root)
    if not usage or parse_timestamp(usage["created_at"]) < start or not _usage(ctx, usage, provider, start):
        return None
    return str(session) if _held(RemoteEpicClient(base=ctx.monitor_url), lease) else None


def _status(ctx: HostContext) -> dict[str, Any]:
    try:
        data = json_depth.loads(_read(ctx.cto.config_dir / "cto-status.json"), max_depth=4)
        if (isinstance(data, dict) and set(data) == {"state", "since", "session", "provider", "release", "reason"}
                and data["state"] in ("back", "starting", "down", "paused")
                and data["provider"] in (*PROVIDERS, None)
                and (data["reason"] is None or re.fullmatch(r"CTO_[A-Z0-9_]+", data["reason"]))
                and (data["session"] is None or validate_session_id(data["session"]))
                and datetime.fromisoformat(data["since"]).tzinfo and isinstance(data["release"], str)):
            return data
    except (OSError, TypeError, ValueError):
        pass
    return {"state": "down", "since": datetime.now(UTC).isoformat(), "session": None,
            "provider": None, "release": ctx.runtime.lu_machinery, "reason": None}


def _report(ctx: HostContext, state: str, *, provider: str | None = None, session: str | None = None,
            reason: str | None = None, stderr_message: str | None = None) -> None:
    previous = _status(ctx)
    data = {"state": state, "since": datetime.now(UTC).isoformat(), "session": session,
            "provider": provider or previous["provider"], "release": ctx.runtime.lu_machinery,
            "reason": reason or (None if state == "back" else previous["reason"])}
    if (previous["state"], previous["session"], previous["reason"]) == (state, session, data["reason"]):
        data["since"] = previous["since"]
    try:
        atomic_write_json(ctx.cto.config_dir / "cto-status.json", data)
    except OSError:
        print("CTO_STATUS_UNAVAILABLE", file=sys.stderr, flush=True)
    if reason:
        print(stderr_message or reason, file=sys.stderr, flush=True)


def run(ctx: HostContext) -> None:
    paused = False
    try:
        while remaining := pause_remaining(ctx):
            if not paused:
                _report(ctx, "paused")
                paused = True
            time.sleep(min(PROBE_SECONDS, remaining))
    except ValueError as exc:
        raise Refused("CTO_PAUSE_UNVERIFIED") from exc
    provider, account = selection(ctx)
    start = datetime.now(UTC)
    forced = _status(ctx).get("reason") == "CTO_START_TIMEOUT"
    _report(ctx, "starting", provider=provider)
    pane = launch(ctx, provider, account)
    deadline = time.monotonic() + START_SECONDS
    session = None
    while _live_pane() == pane:
        remaining = float(PROBE_SECONDS)
        if not session:
            try:
                session = back(ctx, provider, start)
            except FastModelReported:
                raise
            except (OSError, ValueError, KeyError, AttributeError, TypeError, RemoteSupervisorError, Refused):
                session = None
            if session:
                _report(ctx, "back", provider=provider, session=session)
            elif not forced:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise Refused("CTO_START_TIMEOUT")
        elif provider == "grok":  # not-a-parameter: fixed CTO provider discriminator
            _check_grok_fast_model(ctx, session)
        time.sleep(min(PROBE_SECONDS, remaining))
    try:
        invocation, reason, code = _read(ctx.cto.config_dir / "cto-last-exit").split()
        if (invocation == os.environ["INVOCATION_ID"] and code.isdigit()
                and re.fullmatch(r"CTO_[A-Z_]+", reason)):
            raise Refused(reason)
    except (OSError, ValueError):
        pass
    raise Refused("CTO_TERMINAL_EXITED")


def status(ctx: HostContext) -> dict[str, Any]:
    """Never advertise a cached recovery after the unit, pane or lease was lost."""
    data = _status(ctx)
    if data["state"] == "down":
        return data
    try:
        unit = _call("systemctl", "--user", "show", UNIT, "-p", "InvocationID", "-p", "ActiveState")
        fields = dict(line.split("=", 1) for line in unit.stdout.splitlines())
        invocation = fields.get("InvocationID", "")
        if unit.returncode or fields.get("ActiveState") != "active" or not re.fullmatch(r"[a-f0-9]{32}", invocation):
            raise Refused("CTO_SERVICE_INACTIVE")
        if data["state"] == "back":
            saved = receipt(ctx)
            if (not saved or saved[1].get("LU_CTO_INVOCATION") != invocation
                    or not _live_pane()
                    or not _held(RemoteEpicClient(base=ctx.monitor_url), saved[0])):
                raise Refused("CTO_SESSION_LOST")
    except (OSError, KeyError, TypeError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        data.update(state="down", session=None, reason=str(exc) if isinstance(exc, Refused) else "CTO_STATUS_UNAVAILABLE")
    return data


def _in_unit() -> bool:
    return Path("/proc/self/cgroup").read_text().strip().endswith("/" + UNIT)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Manage the CTO user service.\nUse restart for a handover and status to check recovery.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  .venv/bin/python -I -m lu_machinery.ops.cto_service restart --provider claude --account a
  .venv/bin/python -I -m lu_machinery.ops.cto_service status
Outputs: restart saves supplied settings and queues a restart. status prints JSON.
The unit alone runs clear (collect old scopes and release the exact claim) and run (start and watch).
Exit codes: 0 success, 2 usage, 3 refusal or service retry.
Related: docs/runbooks/session-supervisor.md, #2840.""",
    )
    verbs = parser.add_subparsers(dest="verb", required=True)
    for name in ("clear", "run", "status"):
        verbs.add_parser(name, help={"clear": "Collect the old session", "run": "Start and watch",
                                     "status": "Read service state"}[name])
    restart = verbs.add_parser("restart", help="Request a nonblocking service restart")
    restart.add_argument("--provider", choices=PROVIDERS, help="Provider, e.g. claude. Default saved choice.")
    restart.add_argument("--account", choices=("a", "b"), help="Claude account, e.g. a. Default saved choice.")
    args = parser.parse_args(argv)
    ctx = None
    try:
        ctx = load_host_context(role="state")
        if not isinstance(ctx, HostContext):
            raise Refused("CTO_HOST_UNAVAILABLE")
        if args.verb == "status":
            print(json.dumps(status(ctx)))
        elif args.verb == "restart":
            if args.provider or args.account:
                selection(ctx, args.provider, args.account)
            if _call("systemctl", "--user", "restart", "--no-block", UNIT).returncode:
                raise Refused("CTO_RESTART_FAILED")
        else:
            if not _in_unit():
                raise Refused("CTO_SERVICE_REQUIRED")
            if args.verb == "clear":
                clear(ctx)
                _report(ctx, "down")
            else:
                run(ctx)
    except (KeyError, OSError, RuntimeError, TypeError, ValueError, subprocess.SubprocessError) as exc:
        reason = exc.code if isinstance(exc, Refused) else f"CTO_{args.verb.upper()}_FAILED"
        rendered = str(exc) if isinstance(exc, Refused) else reason
        if isinstance(exc, RemoteSupervisorError):
            reason = rendered = "CTO_MONITOR_UNAVAILABLE"
        if isinstance(ctx, HostContext) and args.verb in {"run", "clear"} and reason != "CTO_SERVICE_REQUIRED":
            _report(ctx, "down", reason=reason, stderr_message=rendered)
        else:
            print(rendered, file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
