"""Report readiness of a configured CTO provider with read-only checks."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import TYPE_CHECKING, TypedDict

from lu_machinery.common.repo_root import machinery_path
from lu_machinery.session_supervisor import cto_start_policy

if TYPE_CHECKING:
    from lu_machinery.host_context import HostContext

# The only scripts sourced here are the package's own function definitions.
# The rendered workspace launcher and selector profile are executable inputs to
# a real start. The probe reads the former as data and uses the caller's host binding.
_SHELL = r'''
package=$1; shift
source "$package/lib/lu-start-cto.workspace.sh" || exit 3
source "$package/lib/launcher_core.sh" || exit 3
project_python_run() {
  local interpreter=$1; shift
  project_python_command "$interpreter" || return
  "$interpreter" -B "${PROJECT_PYTHON_COMMAND[@]:1}" "$@"
}
probe_claude_weekly() {
  export CLAUDE_CONFIG_DIR=$1
  launcher_claude_weekly_gate -B || return
  printf '%s\n' "$LC_CLAUDE_WEEKLY_PCT"
}
probe_codex() {
  source "$package/launchers/codex.sh" || return 3
  LC_CTO_ACCOUNT=$1 LC_SESSION_ROOT=$PWD
  # Verify deployment with the same installed runtime the host start uses.
  if ! "$LU_PYTHON" -IB -m lu_machinery.agent_deploy --workspace --project-root "$PWD" \
      --check --require-codex-cto >/dev/null 2>&1; then
    echo CTO_CODEX_WORKSPACE_UNVERIFIED >&2
    return 3
  fi
  launcher_codex_cto_route || return
  local profile
  profile=$("$LU_PYTHON" -IB "$package/lib/context_profiles.py" \
    --profile native_codex_cto --model "$LC_MODEL" --seat cto) || return 3
  LEARN_UKRAINIAN_TRUSTED=$(jq -er 'if .trusted then "1" else "0" end' <<< "$profile") || return 3
  LEARN_UKRAINIAN_AUTO_COMPACT_CAPACITY_TOKENS=$(jq -er .auto_compact_capacity_tokens <<< "$profile") || return 3
  launcher_codex_cto_config && launcher_codex_cto_account_check && launcher_codex_cto_verify_native
}
"$@"
'''
_REFUSAL = re.compile(r"^(?:Error: |CODEX_ACCOUNT_REFUSED: )?"
                      r"(CTO_[A-Z_]+|cto-codex-[a-z-]+|codex_account_[a-z_]+)(?=[:\s]|$)", re.MULTILINE)


class Check(TypedDict):
    code: str
    ok: bool
    detail: str


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Check whether the selected CTO provider passes its read-only preflight.\n"
        "Use in the configured host launch environment before a handoff or install readiness decision.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  .venv/bin/python -m lu_machinery.orchestration.cto_start_probe --provider claude
  .venv/bin/python -m lu_machinery.orchestration.cto_start_probe --provider codex --workspace /work/cto
Outputs: One JSON object on stdout. No sessions are started and no leases or files are changed.
Readiness covers the provider's read-only gates. Transport execution, Claude trust changes and launch
coordination (including start locks) take place only during a real start.
Exit codes: 0 ready; 3 a check failed; 2 invalid command usage.
Related: lu_machinery/lib/lu-start-cto.workspace.sh; machinery #2649.""",
    )
    parser.add_argument("--provider", choices=("claude", "codex"), required=True, help="CTO provider to check.")
    parser.add_argument("--workspace", type=Path, help="Absolute CTO workspace path, e.g. /work/cto. "
                        "Defaults to the configured CTO workspace.")
    parser.add_argument("--format", choices=("json",), default="json", help="Verdict format (default: json).")
    return parser


def _call(workspace: Path, function: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items()
           if key not in {"BASH_ENV", "ENV", "SHELLOPTS", "BASHOPTS"} and not key.startswith("BASH_FUNC_")}
    return subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        ["timeout", "-k", "2s", "55s", "bash", "--noprofile", "--norc", "-c", _SHELL, "cto-start-probe",
         str(machinery_path("lib/launcher_core.sh").parents[1]), function, *args],
        cwd=workspace, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True,
        errors="replace", timeout=60, check=False,
    )


def _check(workspace: Path, code: str, function: str, *args: str) -> Check:
    try:
        result = _call(workspace, function, *args)
    except (OSError, subprocess.SubprocessError):
        return {"code": code, "ok": False, "detail": "Check could not complete."}
    ok = result.returncode == 0
    detail = "Passed." if ok else "Refused by the shared start check."
    if code == "claude-weekly-usage" and ok:
        usage = result.stdout.strip()
        if usage == "unknown":
            ok = False
            detail = "Weekly usage unknown. The launcher can start with a warning."
        elif usage == "override":
            detail = "Weekly stop bypassed by the operator override."
        elif re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", usage):
            detail = f"Weekly usage {usage}%."
    elif code == "claude-weekly-usage" and result.returncode == 7:
        detail = "The Claude weekly usage stop refused launch."
    if not ok and (refused := _REFUSAL.search(result.stderr)):
        code = refused[1]
        if function == "cto_start_rollover" and code == "CTO_ROLLOVER_WRONG_DESTINATION":
            destination = "Codex" if args[0] == "claude" else "Claude"
            detail = f"A CTO handoff to {destination} is pending. Complete that designated handoff first."
    return {"code": code, "ok": ok, "detail": detail}


def probe(provider: str, workspace: Path | None) -> list[Check]:
    try:
        policy = cto_start_policy(Path.home() / ".local/bin/lu-start-cto")
        root = Path(policy["REPO"])
        if (not root.is_absolute() or str(root) != policy["REPO"] or root.resolve(strict=True) != root
                or root == root.parent or not root.is_dir()
                or any((path / ".git").exists(follow_symlinks=False) for path in (root, *root.parents))
                or (workspace is not None and workspace != root)):
            raise ValueError("unverified CTO workspace")
    except (KeyError, OSError, RuntimeError, ValueError):
        return [{"code": "cto-start-policy-unverified", "ok": False, "detail": "CTO workspace policy unavailable."}]

    checks: list[Check] = []
    if provider == "codex":
        checks.extend((
            _check(root, "CTO_CODEX_OPT_IN_REQUIRED", "cto_start_codex_opt_in", policy["CODEX_ENABLED"]),
            _check(root, "CTO_CODEX_LAUNCHER_UNAVAILABLE", "cto_start_codex_launcher",
                   policy["CODEX_ACCOUNT"], policy["CODEX_LAUNCHER"]),
        ))
    if policy["CODEX_ENABLED"] == "1":
        checks.append(_check(root, "CTO_PROVIDER_PREFLIGHT_REFUSED", "cto_start_rollover", provider, "-B"))

    if provider == "codex" and all(check["ok"] for check in checks[:2]):
        checks.append(_check(root, "cto-codex-native", "probe_codex", policy["CODEX_ACCOUNT"]))
    checks.append(_check(root, "cto-role-readable", "cto_start_role", str(Path(policy["CFG"]) / "CTO-ROLE-PROMPT.txt")))
    if provider == "claude":
        launcher = Path(policy["LAUNCHER"])
        try:
            available = (
                launcher.is_absolute() and str(launcher) == policy["LAUNCHER"]
                and not launcher.is_symlink() and launcher.resolve(strict=True) == launcher
                and launcher.is_file() and os.access(launcher, os.X_OK)
            )
        except (OSError, RuntimeError):
            available = False
        checks.append({"code": "claude-launcher", "ok": available, "detail": "Package launcher availability."})
        try:
            selected = _call(root, "cto_start_saved_account", str(Path(policy["CFG"]) / "claude-account"))
            account = selected.stdout.strip()
            if selected.returncode != 0 or account not in {"a", "b"}:
                raise ValueError("unverified account")
            directory = policy["ACCOUNT_" + account.upper()]
        except (KeyError, OSError, ValueError, subprocess.SubprocessError):
            checks.append({"code": "claude-account", "ok": False, "detail": "Account selection unavailable."})
        else:
            checks.append(_check(root, "claude-account", "cto_start_claude_auth", account, directory))
            checks.append(_check(root, "claude-weekly-usage", "probe_claude_weekly", directory))
    return checks


def require_unpaused(context: HostContext) -> None:
    """Full and cleanup-only pauses both forbid stopping and launching."""
    from lu_machinery.common.github_client import loads_strict_json

    path = context.cto.lane_pause_file
    if path is None:
        return
    try:
        try:
            fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_CLOEXEC)
        except FileNotFoundError:
            return
        with os.fdopen(fd, "rb") as handle:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError
            raw = handle.read(65537)
        if len(raw) > 65536:
            raise ValueError
        lanes = loads_strict_json(raw, max_depth=16)["lanes"]
        if not isinstance(lanes, dict):
            raise ValueError
        if "cto" not in lanes:
            return
        lane = lanes["cto"]
        until = datetime.fromisoformat(lane["until"])
        if until.tzinfo is None or any(type(lane.get(key, False)) is not bool
                                      for key in ("cleanup_until_handoff", "handoff_done")):
            raise ValueError
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
        raise ValueError("CTO_ROLLOVER_PAUSE_UNVERIFIED") from exc
    if datetime.now(UTC) < until:
        raise ValueError("CTO_ROLLOVER_PAUSED")


def _require_collected(unit: str) -> None:
    if not re.fullmatch(r"lu-driver-(?:claude|codex)-epics-[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}\.scope", unit):
        raise ValueError("CTO_ROLLOVER_SCOPE_UNVERIFIED")
    result = subprocess.run(
        ["systemctl", "--user", "show", unit, "-p", "Id", "-p", "LoadState", "-p", "ActiveState"],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=2, check=False,
    )
    lines = result.stdout.splitlines()
    if (result.returncode or len(lines) != 3 or f"Id={unit}" not in lines or "ActiveState=inactive" not in lines
            or not {"LoadState=loaded", "LoadState=not-found"}.intersection(lines)):
        raise ValueError("CTO_ROLLOVER_SCOPE_UNVERIFIED")


def _new_terminal(start: DirectedStart) -> None:
    """Give the starter a new terminal, including when a shell-only session survived."""
    exists = subprocess.run(["tmux", "has-session", "-t", "=cto"], env=start.env, stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=3, check=False)
    if exists.returncode not in (0, 1):
        raise ValueError("CTO_ROLLOVER_TERMINAL_UNAVAILABLE")
    target = ["new-window", "-d", "-t", "=cto:"] if not exists.returncode else ["new-session", "-d", "-s", "cto"]
    # Multiple arguments use direct exec. Drop any server-side provider overrides.
    env = [f"{k}={v}" for k, v in start.env.items() if k not in {"TMUX", "TMUX_PANE"}]
    command = ["/usr/bin/env", "-i", *env, *("--pane" if arg == "--here" else arg for arg in start.argv)]
    command = [arg[:-1] + r"\;" if arg.endswith(";") else arg for arg in command]
    subprocess.run(["tmux", *target, *command], env=start.env, stdin=subprocess.DEVNULL,
                   capture_output=True, timeout=5, check=True)


def recover_directed(did: str) -> None:
    """Keeper entry after waiter loss. Recheck everything again in the new pane."""
    from lu_machinery.fleet_comms.authority import AuthorityService, cto_transfer_projection
    from lu_machinery.orchestration.thread_handoff import cto_closed_source, cto_rollover_stream
    from lu_machinery.session_supervisor.remote import RemoteEpicClient

    with AuthorityService() as service:
        transfer = cto_transfer_projection(service.store.connection, cto_rollover_stream())
        if not transfer or transfer["delivery_id"] != did or transfer["excluded"]:
            raise ValueError("CTO_ROLLOVER_BINDING_MISMATCH")
        try:
            receipt = transfer["cto_receipt"]
            start = directed_start(transfer["destination"], receipt, parent_only=True)
            if not cto_closed_source(service, RemoteEpicClient(), did, receipt, record=True):
                raise ValueError("CTO_ROLLOVER_CLOSE_UNVERIFIED")
            _require_collected(transfer["source_scope_unit"])
            _new_terminal(start)
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
            service.hold_cto_ready(did, "recovery")
            raise


def recover_directed_cli(did: str) -> int:
    """The keeper distinguishes a refused transfer from an occupied start lock."""
    try:
        recover_directed(did)
    except (OSError, RuntimeError, ValueError, TypeError, KeyError, sqlite3.Error, subprocess.SubprocessError) as exc:
        reason = str(exc)
        print(reason if re.fullmatch(r"CTO_ROLLOVER_[A-Z_]+", reason)
              else "CTO_ROLLOVER_RECOVERY_UNVERIFIED", file=sys.stderr)
        return 4
    return 0


def verify_directed_claim(provider: str, receipt: str) -> None:
    """The ordinary starter must never consume the generation reserved for a transfer."""
    from lu_machinery.fleet_comms.authority import AuthorityService, cto_transfer_projection
    from lu_machinery.orchestration.thread_handoff import cto_rollover_stream

    with AuthorityService() as service:
        transfer = cto_transfer_projection(service.store.connection, cto_rollover_stream())
        if transfer is None:
            if os.environ.get("LU_DIRECTED_SIGNATURE"):
                raise ValueError("CTO_ROLLOVER_BINDING_MISMATCH")
            return
        if (transfer["delivery_id"] != os.environ.get("SESSION_SUPERVISOR_WAKE_DELIVERY")
                or not transfer["consumed"] or transfer["excluded"]):
            raise ValueError("CTO_ROLLOVER_DELIVERY_UNVERIFIED")
        start = directed_start(provider, receipt)
        if start.signature != os.environ.get("LU_DIRECTED_SIGNATURE"):
            raise ValueError("CTO_ROLLOVER_DESTINATION_CHANGED")
        _require_collected(transfer["source_scope_unit"])


@dataclass(frozen=True)
class DirectedStart:
    """One destination, shared by admission, waiter exec and recovery."""

    workspace: Path
    argv: tuple[str, ...]
    env: dict[str, str]
    signature: str
    source_scope_unit: str

    def preflight(self) -> None:
        # The signed starter uses the probe's own checks. Continue through
        # the real adapter (including native hooks and transport), then exit
        # before trust writes, scope entry, lease acquisition or CLI exec.
        result = subprocess.run(
            ["timeout", "-k", "2s", "180s", *self.argv],
            env={**self.env, "LU_CTO_ADMISSION_ONLY": "1"}, cwd=self.workspace,
            stdin=subprocess.DEVNULL, capture_output=True,
            timeout=185, check=False,
        )
        if result.returncode or result.stdout.splitlines()[-1:] != [b"directed-admission-ok"]:
            if refused := _REFUSAL.search(result.stderr.decode(errors="replace")):
                raise ValueError(refused[1])
            raise ValueError("CTO_ROLLOVER_PREFLIGHT_REFUSED")


def _destination_environment(context: HostContext, delivery: str, stream: str, receipt: str) -> dict[str, str]:
    """Rebuild from the host binding. No provider, scope or launcher overrides survive."""
    from lu_machinery.host_context import hook_environment

    terminal = (
        "HOME", "USER", "LOGNAME", "SHELL", "LANG", "TERM", "COLORTERM", "TERM_PROGRAM",
        "TMUX", "TMUX_PANE", "XDG_RUNTIME_DIR", "DBUS_SESSION_BUS_ADDRESS", "LU_HOST_CONTEXT",
    )
    env = {name: os.environ[name] for name in terminal if name in os.environ}
    paths = [item for item in os.environ["PATH"].split(os.pathsep)
             if item.startswith("/") and not item.endswith("/agent_runtime/shims")]
    env.update(hook_environment(context))
    env.update(
        PATH=os.pathsep.join(paths), LU_FLEET_REPO_SELECTOR_FILE=str(context.selector_file),
        LU_MONITOR_LOOPBACK=context.monitor_url,
        SESSION_SUPERVISOR_WAKE_DELIVERY=delivery, SESSION_SUPERVISOR_WAKE_STREAM=stream,
        SESSION_SUPERVISOR_UNATTENDED="1", CTO_START_EXPECTED_RECEIPT=receipt,
    )
    return env


def _require_start_lock(lock: Path, *, parent_only: bool = False) -> None:
    """Check kernel ownership of the exact inode, including the detached pane's flock."""
    import psutil

    if lock.is_symlink() or not lock.is_file():
        raise ValueError("CTO_ROLLOVER_START_LOCK_UNVERIFIED")
    parents = psutil.Process().parents()
    try:
        for parent in parents[:1] if parent_only else parents:
            if parent.name() != "flock":
                continue
            args = parent.cmdline()[1:]
            if not any(args[:len(mode) + 4] == [*mode, "-E", "3", "-o", str(lock)]
                       for mode in (["-n"], ["-w", "30"])):
                continue
            proc = Path("/proc") / str(parent.pid)
            for descriptor in (proc / "fd").iterdir():
                if not descriptor.is_file() or not descriptor.samefile(lock):
                    continue
                info = (proc / "fdinfo" / descriptor.name).read_text()
                if re.search(r"^lock:\s+\d+: FLOCK\s+ADVISORY\s+WRITE\s+" + str(parent.pid) + r"\s", info, re.M):
                    return
    except psutil.Error as exc:
        raise ValueError("CTO_ROLLOVER_START_LOCK_UNVERIFIED") from exc
    raise ValueError("CTO_ROLLOVER_START_LOCK_UNVERIFIED")


def directed_start(provider: str, receipt: str, *, parent_only: bool = False) -> DirectedStart:
    """Freeze the rendered starter and the inputs that will expand into provider argv."""
    from lu_machinery.fleet_comms.authority import AuthorityService, cto_transfer_projection
    from lu_machinery.host_context import HostContext, load_host_context
    from lu_machinery.orchestration.thread_handoff import cto_rollover_stream
    from lu_machinery.session_supervisor import codex_cto_role, cto_start_policy

    context = load_host_context(role="all")
    if not isinstance(context, HostContext) or context.cto.handoff_protocol != "fleet-ready-v1":
        raise ValueError("CTO_ROLLOVER_PROTOCOL_UNAVAILABLE")
    cto = context.cto
    _require_start_lock(cto.config_dir / "start.lock", parent_only=parent_only)
    require_unpaused(context)
    stream = cto_rollover_stream()
    with AuthorityService() as service:
        transfer = cto_transfer_projection(service.store.connection, stream)
    if (not transfer or transfer["excluded"] or transfer["destination"] != provider
            or transfer["cto_receipt"] != receipt or provider not in {"claude", "codex"}):
        raise ValueError("CTO_ROLLOVER_BINDING_MISMATCH")
    env = _destination_environment(context, transfer["delivery_id"], stream, receipt)
    policy = cto_start_policy(cto.starter, directed=True)
    package = machinery_path("lib/launcher_core.sh").parents[1]
    entry = package / f"start-{provider}-cto.sh"
    selector = Path(policy["SELECTOR_PROFILE"])
    binary = shutil.which(provider, path=env["PATH"])
    if (
        policy["REPO"] != str(cto.workspace) or policy["CFG"] != str(cto.config_dir)
        or policy["LAUNCHER"] != str(package / "start-claude-cto.sh")
        or policy["CODEX_LAUNCHER"] != str(package / "start-codex-cto.sh")
        or policy["CODEX_ENABLED"] not in {"0", "1"}
        or (provider == "codex" and policy["CODEX_ENABLED"] != "1")
        or (provider == "claude" and (policy["MODEL"] != "claude-opus-5-5" or policy["EFFORT"] != "high"))
        or not binary or not selector.is_absolute()
        or not all(path.is_file() and path.resolve(strict=True) == path and os.access(path, os.X_OK)
                   for path in (cto.starter, entry))
    ):
        raise ValueError("CTO_ROLLOVER_DESTINATION_UNVERIFIED")
    role = codex_cto_role(cto.config_dir / "CTO-ROLE-PROMPT.txt", cto.workspace)
    argv: tuple[str, ...] = (str(cto.starter), "--provider", provider, "--here")
    if provider == "claude":
        account_file = cto.config_dir / "claude-account"
        try:
            account = account_file.read_text().strip()
        except FileNotFoundError:
            account = "a"
        if account not in {"a", "b"} or not Path(policy["ACCOUNT_" + account.upper()]).is_absolute():
            raise ValueError("CTO_ROLLOVER_ACCOUNT_UNVERIFIED")
        argv += (account,)
    # The CLI can be a large binary. Bind its resolved identity and metadata,
    # including ctime, without reading its contents on every check.
    cli = Path(binary).resolve(strict=True)
    info = cli.stat()
    digest = hashlib.sha256(json.dumps([
        argv, role, str(cli), info.st_dev, info.st_ino, info.st_size, info.st_ctime_ns,
        context.runtime.wheel_sha256, transfer["source_scope_unit"],
        sorted((k, v) for k, v in env.items() if k not in {"TMUX", "TMUX_PANE", "TERM", "COLORTERM"}),
    ]).encode())
    for path in (cto.starter, entry, selector, context.selector_file, package / "launchers" / f"{provider}.sh"):
        if not path.is_file() or path.is_symlink():
            raise ValueError("CTO_ROLLOVER_DESTINATION_UNVERIFIED")
        with path.open("rb") as handle:
            digest.update(hashlib.file_digest(handle, "sha256").digest())
    env["LU_DIRECTED_SIGNATURE"] = digest.hexdigest()
    return DirectedStart(cto.workspace, argv, env, digest.hexdigest(), transfer["source_scope_unit"])


def launch_directed(wake: str, unit: str) -> None:
    """Called by exec from the outside waiter, after collecting its UUID scope."""
    from lu_machinery.ai_agent_bridge._inbox_watch import supervisory_launch_plan
    from lu_machinery.fleet_comms.authority import AuthorityService
    from lu_machinery.orchestration.thread_handoff import cto_rollover_stream
    from lu_machinery.session_supervisor.remote import RemoteEpicClient

    marker, did, fence, signature = wake.split(":")
    with AuthorityService() as service:
        binding = service.cto_binding(did)
        if marker != "cto-handoff" or binding is None or service.get_delivery(did).fence_token != int(fence):
            raise ValueError("CTO_ROLLOVER_DELIVERY_UNVERIFIED")
        try:
            plan = supervisory_launch_plan(service, RemoteEpicClient(), did, cto_rollover_stream())
            if plan is None or plan.action != marker or plan.cto_receipt != binding.receipt:
                raise ValueError("CTO_ROLLOVER_CLOSE_UNVERIFIED")
            start = directed_start(binding.request.destination, binding.receipt, parent_only=True)
            if signature != start.signature or unit != start.source_scope_unit:
                raise ValueError("CTO_ROLLOVER_DESTINATION_CHANGED")
        except (OSError, RuntimeError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
            service.hold_cto_ready(did, "launch")
            raise
    os.chdir(start.workspace)
    # directed_start verified the physical host starter and rebuilt its environment.
    # Only the signed command matching the watcher's frozen digest reaches exec.
    os.execve(start.argv[0], start.argv, start.env)  # nosemgrep: python.lang.security.audit.dangerous-os-exec-audit


def _report(provider: str, checks: list[Check]) -> int:
    ready = bool(checks) and all(check["ok"] for check in checks)
    print(json.dumps({
        "provider": provider,
        "ready": ready,
        "checks": checks,
        "release": version("lu-machinery"),
        "checked_at": datetime.now(UTC).isoformat(),
    }))
    return 0 if ready else 3


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.workspace is not None and not args.workspace.is_absolute():
        parser.error("--workspace must be absolute")
    return _report(args.provider, probe(args.provider, args.workspace))


if __name__ == "__main__":
    raise SystemExit(main())
