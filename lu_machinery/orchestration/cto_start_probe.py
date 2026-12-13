"""Report candidate capability and advisory admission readiness of a CTO provider with read-only checks.

The probe is strictly read-only (never starts a provider, creates files, or takes Monitor lease actions).
Local rollover and designation state are fenced across the whole check window and CLI verdict emission
under a shared read-only lock on ``.cto-rollover.lock``; Monitor's atomic ``claim_remote_session`` and
``release_remote_session`` endpoints remain the authoritative action-time lease fence.
"""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import math
import os
import re
import signal
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from importlib.metadata import version
from pathlib import Path
from typing import Any, TypedDict
from urllib.parse import urlsplit

from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import machinery_path
from lu_machinery.common.repo_root import state_root as shared_state_root
from lu_machinery.orchestration.thread_handoff import (
    _verify_bootstrap_incumbent_tuple,
    cto_rollover_stream,
)
from lu_machinery.session_canary.handoff_select import cto_driver_state_cli
from lu_machinery.session_streams.model import parse_timestamp
from lu_machinery.session_supervisor import (
    ClaudeTrustRefusedError,
    CtoDesignationRefused,
    SupervisorError,
    _validated_policy_paths,
    claude_workspace_trust,
    codex_cto_role,
    cto_start_policy,
    cto_tuple_digest,
    default_cto_start_wrapper,
    read_cto_designation_file,
    validate_cto_tuple,
)
from lu_machinery.session_supervisor.remote import monitor_url

DEFAULT_PROBE_TIMEOUT_SECONDS = 15.0
_MAX_PROBE_TIMEOUT_SECONDS = 15.0
_WEEKLY_STOP_PCT = 99.0
_ROUTING_BUDGET_MAX_AGE_SECONDS = 900.0
_EPICS_SCHEMA = "remote-epic-lifecycle.v1"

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
  unset LU_CLAUDE_CAP_OVERRIDE
  launcher_claude_weekly_gate -B || return
  printf '%s\n' "$LC_CLAUDE_WEEKLY_PCT"
}
probe_claude_hooks() {
  if ! "$LU_PYTHON" -IB -m lu_machinery.agent_deploy --workspace --project-root "$PWD" \
      --check >/dev/null 2>&1; then
    echo CTO_CLAUDE_WORKSPACE_UNVERIFIED >&2
    return 3
  fi
}
probe_claude_profile() {
  local profile window
  profile=$("$LU_PYTHON" -IB "$package/lib/context_profiles.py" \
    --profile native_claude --model "$1") || { echo CTO_CLAUDE_PROFILE_UNTRUSTED >&2; return 3; }
  if [ "$(jq -er 'if .trusted then "1" else "0" end' <<< "$profile" 2>/dev/null)" != 1 ]; then
    echo CTO_CLAUDE_PROFILE_UNTRUSTED >&2
    return 3
  fi
  window=$(jq -er '.main_context_window_tokens // 0' <<< "$profile" 2>/dev/null) || window=0
  if ! [[ "$window" =~ ^[1-9][0-9]{5,}$ ]]; then
    echo CTO_CLAUDE_PROFILE_UNTRUSTED >&2
    return 3
  fi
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
_REFUSAL = re.compile(
    r"^(?:Error: |CODEX_ACCOUNT_REFUSED: )?"
    r"(CTO_[A-Z_]+|cto-[a-z0-9-]+|codex_account_[a-z_]+)(?=[:\s]|$)",
    re.MULTILINE,
)


class Check(TypedDict):
    code: str
    ok: bool
    detail: str


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        raise ValueError("redirect refused")


def _sha256_path(path: Path | str) -> str:
    return hashlib.sha256(str(path).encode("utf-8")).hexdigest()


def _canonical_interpreter(path: Path) -> Path:
    """Resolve parent symlinks (e.g. .venv -> .releases/runtime/X) without collapsing venv bin/python to base CPython."""
    if not path.is_absolute():
        raise ValueError("interpreter path must be absolute")
    candidate = path.parent.resolve(strict=True) / path.name
    if not candidate.is_file() or not os.access(candidate, os.X_OK):
        raise OSError("interpreter is not executable")
    return candidate


_VALID_PROVIDERS = frozenset({"claude", "codex"})
_VALID_ACCOUNT_LABELS = frozenset({"a", "b", "sub", "b-sub"})
_AMBIENT_CTO_ENV_VARS = frozenset({
    "CTO_DESIGNATION_REVISION",
    "CTO_DESIGNATION_DIGEST",
    "CTO_DESIGNATION_TUPLE_DIGEST",
    "CTO_DESIGNATION_ROLE_SHA256",
    "CTO_START_EXPECTED_REVISION",
    "CTO_START_EXPECTED_DIGEST",
    "CTO_START_EXPECTED_ROLE_SHA256",
    "CTO_START_EXPECTED_RECEIPT",
})


def _clean_subprocess_env(*, strip_cap_override: bool = False) -> dict[str, str]:
    drop = {"BASH_ENV", "ENV", "SHELLOPTS", "BASHOPTS", *_AMBIENT_CTO_ENV_VARS}
    if strip_cap_override:
        drop.add("LU_CLAUDE_CAP_OVERRIDE")
    return {
        key: value
        for key, value in os.environ.items()
        if key not in drop and not key.startswith("BASH_FUNC_")
    }


def _pgroup_alive(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _kill_process_group(pid: int, deadline: float) -> None:
    try:
        os.killpg(pid, signal.SIGTERM)
    except (ProcessLookupError, OSError):
        return
    grace = min(0.25, max(0.05, deadline - time.monotonic()))
    end = time.monotonic() + grace
    leader_reaped = False
    while time.monotonic() < end:
        if not leader_reaped:
            try:
                done_pid, _status = os.waitpid(pid, os.WNOHANG)
                if done_pid == pid:
                    leader_reaped = True
            except ChildProcessError:
                leader_reaped = True
        if not _pgroup_alive(pid):
            return
        time.sleep(0.02)  # nosemgrep: python.lang.best-practice.arbitrary-sleep
    with contextlib.suppress(ProcessLookupError, OSError):
        os.killpg(pid, signal.SIGKILL)
    if not leader_reaped:
        with contextlib.suppress(ChildProcessError, OSError):
            os.waitpid(pid, os.WNOHANG)


def _run_bounded(
    argv: list[str],
    *,
    cwd: Path | None,
    env: Mapping[str, str],
    deadline: float,
    stdin_text: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run one child in its own process group and kill all descendants before ``deadline``."""
    remaining = deadline - time.monotonic()
    if remaining <= 0.05:
        raise subprocess.TimeoutExpired(argv, 0)  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
    reserve = min(0.4, remaining * 0.25)
    wait_budget = max(0.05, remaining - reserve)
    proc = subprocess.Popen(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        argv,
        cwd=cwd,
        env=dict(env),
        stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    stdin_bytes = stdin_text.encode("utf-8") if stdin_text is not None else None
    try:
        raw_stdout, raw_stderr = proc.communicate(input=stdin_bytes, timeout=wait_budget)
    except BaseException:
        _kill_process_group(proc.pid, deadline)
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(OSError):
                proc.kill()
                proc.wait(timeout=0.5)
        raise
    stdout = raw_stdout.decode("utf-8", errors="replace") if raw_stdout else ""
    stderr = raw_stderr.decode("utf-8", errors="replace") if raw_stderr else ""
    return subprocess.CompletedProcess(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        argv, proc.returncode, stdout, stderr
    )


_PINNED_MODULE_BOOTSTRAP = (
    "import importlib.util, os, runpy, sys\n"
    "root, name, target = sys.argv[1:4]\n"
    "del sys.argv[1:4]\n"
    "pkg = os.path.join(root, name)\n"
    "init = os.path.join(pkg, '__init__.py')\n"
    "if not os.path.isfile(init):\n"
    "    sys.exit(3)\n"
    "spec = importlib.util.spec_from_file_location(name, init, submodule_search_locations=[pkg])\n"
    "if spec is None or spec.loader is None:\n"
    "    sys.exit(3)\n"
    "mod = importlib.util.module_from_spec(spec)\n"
    "sys.modules[name] = mod\n"
    "spec.loader.exec_module(mod)\n"
    "runpy.run_module(target, run_name='__main__', alter_sys=True)\n"
)


def _verify_incumbent_bounded(
    *,
    state_root: Path,
    policy: Mapping[str, str],
    current_lease: Mapping[str, Any],
    provider: str,
    account: str,
    model: str,
    effort: str,
    deadline: float,
) -> bool:
    """Run incumbent capsule and /proc verification inside an isolated, read-only bounded child."""
    payload = json.dumps(
        {
            "state_root": str(state_root),
            "policy": dict(policy),
            "current_lease": dict(current_lease),
            "provider": provider,
            "account": account,
            "model": model,
            "effort": effort,
        },
        separators=(",", ":"),
    )
    package_parent = Path(__file__).resolve().parents[2]
    child_env = {
        key: value
        for key, value in _clean_subprocess_env(strip_cap_override=True).items()
        if not key.startswith("PYTHON")
    }
    result = _run_bounded(
        [
            sys.executable,
            "-IB",
            "-c",
            _PINNED_MODULE_BOOTSTRAP,
            str(package_parent),
            "lu_machinery",
            "lu_machinery.orchestration.cto_start_probe",
            "--verify-incumbent-stdin",
        ],
        cwd=None,
        env=child_env,
        deadline=deadline,
        stdin_text=payload,
    )
    return result.returncode == 0


def _run_verify_incumbent_stdin() -> int:
    """Internal read-only subprocess entrypoint for deadline-bounded incumbent verification."""
    try:
        raw = sys.stdin.read(65537)
        if not raw or len(raw) > 65536:
            return 3
        payload = json_depth.loads(raw, max_depth=32)
        if not isinstance(payload, dict):
            return 3
        state_root_raw = payload.get("state_root")
        policy = payload.get("policy")
        current_lease = payload.get("current_lease")
        provider = payload.get("provider")
        account = payload.get("account")
        model = payload.get("model")
        effort = payload.get("effort")
        if (
            not isinstance(state_root_raw, str)
            or not isinstance(policy, dict)
            or not isinstance(current_lease, dict)
            or not isinstance(provider, str)
            or not isinstance(account, str)
            or not isinstance(model, str)
            or not isinstance(effort, str)
        ):
            return 3
        _verify_bootstrap_incumbent_tuple(
            state_root=Path(state_root_raw),
            policy=policy,
            current_lease=current_lease,
            provider=provider,
            account=account,
            model=model,
            effort=effort,
        )
    except (KeyError, OSError, RecursionError, TypeError, ValueError):
        return 3
    return 0


def _call(
    workspace: Path,
    function: str,
    *args: str,
    deadline: float | None = None,
    extra_env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    eff_deadline = time.monotonic() + DEFAULT_PROBE_TIMEOUT_SECONDS if deadline is None else deadline
    env = _clean_subprocess_env(strip_cap_override=True)
    if extra_env:
        env.update(extra_env)
    return _run_bounded(
        [
            "bash",
            "--noprofile",
            "--norc",
            "-c",
            _SHELL,
            "cto-start-probe",
            str(machinery_path("lib/launcher_core.sh").parents[1]),
            function,
            *args,
        ],
        cwd=workspace,
        env=env,
        deadline=eff_deadline,
    )


def _check(
    workspace: Path,
    code: str,
    function: str,
    *args: str,
    deadline: float | None = None,
) -> Check:
    try:
        if deadline is None:
            result = _call(workspace, function, *args)
        else:
            result = _call(workspace, function, *args, deadline=deadline)
    except subprocess.TimeoutExpired:
        return {"code": "cto-probe-timeout", "ok": False, "detail": "Check exceeded the probe timeout."}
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
            ok = False
            detail = "Usage overrides are not permitted during a readiness probe."
        elif re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", usage):
            detail = f"Weekly usage {usage}%."
        else:
            ok = False
            detail = "Weekly usage output was invalid."
    elif code == "claude-weekly-usage" and result.returncode == 7:
        detail = "The Claude weekly usage stop refused launch."
    if not ok and (refused := _REFUSAL.search(result.stderr)):
        code = refused[1]
    return {"code": code, "ok": ok, "detail": detail}


def _http_get_json(path: str, deadline: float) -> tuple[int, dict[str, Any] | None, str | None]:
    """Read one Monitor loopback JSON endpoint without proxies, redirects or raw URLs in errors."""
    remaining = deadline - time.monotonic()
    if remaining <= 0.05:
        return 0, None, "cto-probe-timeout"
    try:
        base = monitor_url()
        parsed = urlsplit(base)
        if parsed.scheme != "http" or parsed.hostname not in {"127.0.0.1", "localhost"}:
            return 0, None, "cto-monitor-unhealthy"
    except Exception:
        return 0, None, "cto-monitor-unhealthy"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    req = urllib.request.Request(f"{base}{path}", headers={"Accept": "application/json"}, method="GET")
    timeout = max(0.1, min(4.0, remaining - 0.05))
    try:
        with opener.open(req, timeout=timeout) as response:
            status = int(getattr(response, "status", 200))
            raw = response.read(2 * 1024 * 1024)
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            return exc.code, None, "cto-monitor-denied"
        return exc.code, None, "cto-monitor-unhealthy"
    except TimeoutError:
        return 0, None, "cto-probe-timeout"
    except (OSError, ValueError):
        return 0, None, "cto-monitor-unhealthy"
    if status != 200:
        return status, None, "cto-monitor-denied" if status == 403 else "cto-monitor-unhealthy"
    try:
        data = json_depth.loads(raw, max_depth=512)
    except (ValueError, RecursionError):
        return status, None, "cto-monitor-unhealthy"
    if not isinstance(data, dict):
        return status, None, "cto-monitor-unhealthy"
    return status, data, None


def _check_tracker(deadline: float) -> Check:
    cli = cto_driver_state_cli()
    if cli is None:
        return {
            "code": "cto-tracker-unavailable",
            "ok": False,
            "detail": "Configured absolute tracker executable is missing or not executable.",
        }
    env = _clean_subprocess_env(strip_cap_override=True)
    try:
        result = _run_bounded(
            [cli, "list", "--lane", "cto", "--kind", "handoff_note", "--json"],
            cwd=None,
            env=env,
            deadline=deadline,
        )
    except subprocess.TimeoutExpired:
        return {"code": "cto-probe-timeout", "ok": False, "detail": "Tracker read exceeded the probe timeout."}
    except (OSError, subprocess.SubprocessError):
        return {"code": "cto-tracker-unreadable", "ok": False, "detail": "Tracker read failed."}
    if result.returncode != 0:
        return {"code": "cto-tracker-unreadable", "ok": False, "detail": "Tracker command returned a non-zero exit."}
    try:
        payload = json_depth.loads(result.stdout, max_depth=512)
    except (ValueError, RecursionError):
        return {"code": "cto-tracker-unreadable", "ok": False, "detail": "Tracker output was not valid JSON."}
    if not isinstance(payload, list) or not all(isinstance(item, dict) for item in payload):
        return {"code": "cto-tracker-unreadable", "ok": False, "detail": "Tracker output had an unexpected schema."}
    return {"code": "cto-tracker-read", "ok": True, "detail": f"Tracker read ok ({len(payload)} note(s))."}


def _holder_matches_provider(lease: Mapping[str, Any], provider: str) -> bool:
    holder = lease.get("holder")
    if not isinstance(holder, Mapping):
        return False
    expected_harness = "codex-cli" if provider == "codex" else "claude-code"
    if holder.get("agent") != provider or holder.get("harness") != expected_harness:
        return False
    return provider != "codex" or holder.get("task_id") == "launcher-codex-cto"


def _open_rollover_dir_readonly(state_root: Path) -> int | None:
    """Open ``<state_root>/.agent/thread-rollovers`` strictly read-only without following symlinks."""
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    try:
        root_fd = os.open(state_root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    except OSError as exc:
        raise ValueError("CTO_ROLLOVER_LOCK_UNAVAILABLE") from exc
    agent_fd: int | None = None
    try:
        try:
            agent_fd = os.open(".agent", dir_flags, dir_fd=root_fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ValueError("CTO_ROLLOVER_LOCK_UNAVAILABLE") from exc
        try:
            return os.open("thread-rollovers", dir_flags, dir_fd=agent_fd)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ValueError("CTO_ROLLOVER_LOCK_UNAVAILABLE") from exc
    finally:
        if agent_fd is not None:
            os.close(agent_fd)
        os.close(root_fd)


def _stat_rollover_lock_readonly(state_root: Path) -> tuple[int, int] | None:
    """Return ``(st_dev, st_ino)`` of ``.cto-rollover.lock`` if present, ``None`` if absent."""
    rollovers_fd = _open_rollover_dir_readonly(state_root)
    if rollovers_fd is None:
        return None
    try:
        try:
            st = os.stat(".cto-rollover.lock", dir_fd=rollovers_fd, follow_symlinks=False)
        except FileNotFoundError:
            return None
        except OSError as exc:
            raise ValueError("CTO_ROLLOVER_LOCK_UNAVAILABLE") from exc
        if not stat.S_ISREG(st.st_mode):
            raise ValueError("CTO_ROLLOVER_LOCK_UNAVAILABLE")
        return (st.st_dev, st.st_ino)
    finally:
        os.close(rollovers_fd)


def _open_rollover_lock_readonly(state_root: Path) -> tuple[int | None, tuple[int, int] | None]:
    """Open existing ``.cto-rollover.lock`` read-only without symlinks; never creates files."""
    rollovers_fd = _open_rollover_dir_readonly(state_root)
    if rollovers_fd is None:
        return None, None
    try:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | getattr(os, "O_NONBLOCK", 0)
        try:
            fd = os.open(".cto-rollover.lock", flags, dir_fd=rollovers_fd)
        except FileNotFoundError:
            return None, None
        except OSError as exc:
            raise ValueError("CTO_ROLLOVER_LOCK_UNAVAILABLE") from exc
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise ValueError("CTO_ROLLOVER_LOCK_UNAVAILABLE")
        except BaseException:
            os.close(fd)
            raise
        return fd, (st.st_dev, st.st_ino)
    finally:
        os.close(rollovers_fd)


class _RolloverReadLock:
    """Shared read-only lock handle for ``.cto-rollover.lock`` across the probe check window."""

    def __init__(self, state_root: Path, fd: int | None, identity: tuple[int, int] | None) -> None:
        self._state_root = state_root
        self._fd = fd
        self._identity = identity

    @property
    def state_root(self) -> Path:
        return self._state_root

    @property
    def locked(self) -> bool:
        return self._fd is not None and self._identity is not None

    def verify_unchanged(self) -> str | None:
        """Verify lock existence/inode did not change during the probe check window."""
        try:
            current = _stat_rollover_lock_readonly(self._state_root)
        except ValueError:
            return "CTO_ROLLOVER_LOCK_UNAVAILABLE"
        if self._identity is None:
            return None if current is None else "CTO_ROLLOVER_CONCURRENT_MUTATION"
        return None if current == self._identity else "CTO_ROLLOVER_CONCURRENT_MUTATION"

    def close(self) -> None:
        if self._fd is not None:
            fd = self._fd
            self._fd = None
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


def _acquire_rollover_read_lock(deadline: float) -> _RolloverReadLock:
    """Acquire ``LOCK_SH`` on existing ``.cto-rollover.lock`` within ``deadline``; never creates it."""
    if time.monotonic() >= deadline:
        raise TimeoutError("cto-probe-timeout")
    try:
        state_root = shared_state_root().resolve()
    except (OSError, ValueError) as exc:
        raise ValueError("CTO_ROLLOVER_LOCK_UNAVAILABLE") from exc
    fd, identity = _open_rollover_lock_readonly(state_root)
    if fd is None:
        return _RolloverReadLock(state_root, None, None)
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    raise TimeoutError("cto-probe-timeout") from None
                time.sleep(min(0.02, remaining))  # nosemgrep: python.lang.best-practice.arbitrary-sleep
            except OSError as exc:
                raise ValueError("CTO_ROLLOVER_LOCK_UNAVAILABLE") from exc
        if _stat_rollover_lock_readonly(state_root) != identity:
            with contextlib.suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_UN)
            raise ValueError("CTO_ROLLOVER_CONCURRENT_MUTATION")
    except BaseException:
        os.close(fd)
        raise
    return _RolloverReadLock(state_root, fd, identity)


def _designation_drifted(
    cfg: Path,
    policy: Mapping[str, str],
    designation: Mapping[str, Any] | None,
) -> bool:
    """Return True when the on-disk designation diverged from the frozen check-window snapshot."""
    if designation is None:
        return False
    try:
        latest = read_cto_designation_file(cfg, policy=policy, check_enabled=False)
    except (CtoDesignationRefused, OSError, ValueError):
        return True
    return bool(
        latest["revision"] != designation["revision"]
        or latest["designation_digest"] != designation["designation_digest"]
    )


def _parse_rollover_output(raw: str) -> tuple[str, tuple[str, int, str] | None] | None:
    """Parse ``cto_start_rollover --with-source`` output purely in memory."""
    if raw == "none":
        return "none", None
    parts = raw.split("\t")
    if len(parts) != 4:
        return None
    receipt, src_provider, src_gen_raw, src_digest = parts
    if (
        not re.fullmatch(r"[0-9a-f]{64}", receipt)
        or src_provider not in _VALID_PROVIDERS
        or not re.fullmatch(r"[1-9][0-9]*", src_gen_raw)
        or not re.fullmatch(r"[0-9a-f]{64}", src_digest)
    ):
        return None
    return receipt, (src_provider, int(src_gen_raw), src_digest)


def _check_monitor(
    deadline: float,
    designation: Mapping[str, Any] | None,
) -> tuple[list[Check], dict[str, Any] | None]:
    checks: list[Check] = []
    _status, health, err = _http_get_json("/api/epics/v1/health", deadline)
    if err is not None or health is None:
        checks.append({
            "code": err or "cto-monitor-unhealthy",
            "ok": False,
            "detail": "Monitor health check failed.",
        })
        return checks, None
    if (
        health.get("schema") != _EPICS_SCHEMA
        or health.get("ok") is not True
        or health.get("store_reachable") is not True
    ):
        checks.append({
            "code": "cto-monitor-unhealthy",
            "ok": False,
            "detail": "Monitor health response did not prove a healthy store.",
        })
        return checks, None
    checks.append({"code": "cto-monitor-health", "ok": True, "detail": "Monitor health ok."})

    try:
        stream_id = cto_rollover_stream()
    except Exception:
        checks.append({
            "code": "cto-monitor-stream-invalid",
            "ok": False,
            "detail": "Authoritative CTO stream could not be resolved.",
        })
        return checks, None

    _status, stream_data, err = _http_get_json(f"/api/epics/v1/{stream_id}?limit=1", deadline)
    if err is not None or stream_data is None:
        checks.append({
            "code": err or "cto-monitor-stream-invalid",
            "ok": False,
            "detail": "Authoritative stream read failed.",
        })
        return checks, None
    digest = stream_data.get("digest")
    if (
        stream_data.get("schema") != _EPICS_SCHEMA
        or stream_data.get("stream_id") != stream_id
        or not isinstance(digest, dict)
        or digest.get("stream_id") != stream_id
    ):
        checks.append({
            "code": "cto-monitor-stream-invalid",
            "ok": False,
            "detail": "Monitor stream schema or stream identity did not match.",
        })
        return checks, None

    lease = stream_data.get("lease")
    session_state = stream_data.get("session_state")
    if lease is not None:
        if (
            not isinstance(lease, dict)
            or lease.get("stream_id") != stream_id
            or lease.get("state") not in {"active", "released", "expired", "closed"}
            or type(lease.get("generation")) is not int
            or lease["generation"] < 1
            or not isinstance(lease.get("lease_digest"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", lease["lease_digest"])
        ):
            checks.append({
                "code": "cto-monitor-stream-invalid",
                "ok": False,
                "detail": "Monitor lease projection failed schema validation.",
            })
            return checks, None
        if lease["state"] == "expired" or session_state == "expired":
            checks.append({
                "code": "cto-monitor-lease-stale",
                "ok": False,
                "detail": "Monitor reports an expired CTO stream lease.",
            })
            return checks, lease
        if lease["state"] == "active":
            try:
                expires_at = parse_timestamp(lease["expires_at"])
            except (KeyError, TypeError, ValueError):
                checks.append({
                    "code": "cto-monitor-stream-invalid",
                    "ok": False,
                    "detail": "Active Monitor lease is missing a valid expiry.",
                })
                return checks, lease
            if expires_at <= datetime.now(UTC):
                checks.append({
                    "code": "cto-monitor-lease-stale",
                    "ok": False,
                    "detail": "Active Monitor lease is past its expiry.",
                })
                return checks, lease
        if designation is not None:
            floor = (
                designation["source"]["stream_generation"]
                if designation["state"] == "pending_transfer"
                else designation["confirmed_generation"]
            )
            if isinstance(floor, int) and lease["generation"] < floor:
                checks.append({
                    "code": "cto-monitor-lease-stale",
                    "ok": False,
                    "detail": "Monitor lease generation is behind the approved designation.",
                })
                return checks, lease
    checks.append({"code": "cto-monitor-stream", "ok": True, "detail": "Authoritative stream projection ok."})
    return checks, lease if isinstance(lease, dict) else None


def _check_codex_quota(account: str, deadline: float) -> Check:
    _status, budget, err = _http_get_json("/api/state/routing-budget", deadline)
    if err is not None or budget is None:
        return {
            "code": "codex-weekly-usage" if err != "cto-probe-timeout" else "cto-probe-timeout",
            "ok": False,
            "detail": "Codex quota telemetry is unavailable.",
        }
    try:
        generated_raw = budget["generated_at"]
        if not isinstance(generated_raw, str):
            raise ValueError("missing generated_at")
        generated_at = datetime.fromisoformat(generated_raw.replace("Z", "+00:00"))
        if generated_at.tzinfo is None:
            raise ValueError("missing timezone")
        age_s = (datetime.now(UTC) - generated_at).total_seconds()
        if not -60.0 <= age_s <= _ROUTING_BUDGET_MAX_AGE_SECONDS:
            raise ValueError("stale snapshot")
        pool_key = "codex:a" if account == "sub" else "codex:b"
        codex_accounts = budget.get("codex_accounts")
        row = codex_accounts.get(pool_key) if isinstance(codex_accounts, dict) else None
        if row is None and account == "sub":
            agents = budget.get("agents")
            row = agents.get("codex") if isinstance(agents, dict) else None
        if not isinstance(row, dict):
            raise ValueError("missing codex account row")
        if row.get("stale") is True:
            raise ValueError("stale account row")
        if row.get("status") in {"unknown", "unavailable", "need_login", "blocked", "expired"}:
            raise ValueError("unusable status")
        bar = row.get("codexbar")
        if isinstance(bar, dict):
            if bar.get("stale") is True or bar.get("freshness") in {
                "stale", "stale_last_good", "unavailable", "unknown",
            }:
                raise ValueError("stale codexbar")
            pct = bar.get("weekly_used_pct")
        else:
            pct = row.get("weekly_used_pct")
        if pct is None and isinstance(row.get("weekly"), dict):
            left = row["weekly"].get("left_pct")
            if not isinstance(left, bool) and isinstance(left, (int, float)) and 0 <= left <= 100:
                pct = 100.0 - float(left)
        if isinstance(pct, bool) or not isinstance(pct, (int, float)) or not math.isfinite(pct) or pct < 0:
            raise ValueError("invalid percentage")
        pct_val = min(float(pct), 100.0)
    except (KeyError, TypeError, ValueError):
        return {
            "code": "codex-weekly-usage",
            "ok": False,
            "detail": "Codex weekly usage is unknown, stale or invalid.",
        }
    if pct_val >= _WEEKLY_STOP_PCT:
        return {
            "code": "codex-weekly-usage",
            "ok": False,
            "detail": f"Codex weekly usage stop refused launch ({pct_val:g}%).",
        }
    return {"code": "codex-weekly-usage", "ok": True, "detail": f"Weekly usage {pct_val:g}%."}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Check CTO candidate capability and admission readiness with read-only checks.\n"
        "Use in the configured host launch environment before a handoff or install readiness decision.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""Examples:
  .venv/bin/python -m lu_machinery.orchestration.cto_start_probe --provider claude
  .venv/bin/python -m lu_machinery.orchestration.cto_start_probe --provider codex --mode capability --account sub
Outputs: One JSON object on stdout. No sessions are started and no leases or files are changed.
Exit codes: 0 ready; 3 a check failed; 2 invalid command usage.
Related: lu_machinery/lib/lu-start-cto.workspace.sh; machinery #2662.""",
    )
    parser.add_argument(
        "--provider",
        choices=("claude", "codex"),
        default=None,
        help="CTO provider to check (defaults to the approved designation's provider).",
    )
    parser.add_argument(
        "--account",
        default=None,
        help="Explicit candidate account label (a|b for Claude; sub|b-sub for Codex).",
    )
    parser.add_argument(
        "--mode",
        choices=("admission", "exit", "capability"),
        default="admission",
        help="admission (default): require approved designation, claimable stream lease, and start permission; "
        "exit: verify live incumbent exit permission; "
        "capability: evaluate read-only candidate capability separately from start/exit permission.",
    )
    parser.add_argument(
        "--workspace",
        type=Path,
        help="Absolute CTO workspace path, e.g. /work/cto. Defaults to the configured CTO workspace.",
    )
    parser.add_argument("--expected-revision", type=int, default=None, help="Require exact designation revision.")
    parser.add_argument("--expected-digest", default=None, help="Require exact designation digest.")
    parser.add_argument("--expected-release", default=None, help="Require exact lu-machinery release version.")
    parser.add_argument(
        "--expected-interpreter",
        type=Path,
        default=None,
        help="Require exact physical Python interpreter path.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_PROBE_TIMEOUT_SECONDS,
        help=f"Whole-probe timeout in seconds (0 < timeout <= {_MAX_PROBE_TIMEOUT_SECONDS:g}).",
    )
    parser.add_argument("--format", choices=("json",), default="json", help="Verdict format (default: json).")
    parser.add_argument("--verify-incumbent-stdin", action="store_true", help=argparse.SUPPRESS)
    return parser


def probe_report(
    provider: str | None,
    workspace: Path | None,
    *,
    account: str | None = None,
    mode: str = "admission",
    expected_revision: int | None = None,
    expected_digest: str | None = None,
    expected_release: str | None = None,
    expected_interpreter: Path | None = None,
    timeout_seconds: float = DEFAULT_PROBE_TIMEOUT_SECONDS,
    wrapper: Path | None = None,
    on_verdict: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    """Run read-only candidate capability and advisory admission checks under one monotonic deadline.

    Holds ``LOCK_SH`` on the existing ``.cto-rollover.lock`` across the entire state-reading window
    and any ``on_verdict`` emission callback; Monitor's atomic claim/release remains the authoritative
    action-time lease fence.
    """
    deadline = time.monotonic() + min(max(timeout_seconds, 0.1), _MAX_PROBE_TIMEOUT_SECONDS)
    release = version("lu-machinery")
    actual_interpreter = _canonical_interpreter(Path(sys.executable))
    cap_checks: list[Check] = []
    adm_checks: list[Check] = []

    def _finish(
        *,
        target_provider: str | None,
        target_account: str | None,
        target_model: str | None,
        target_effort: str | None,
        root: Path | None,
        designation: Mapping[str, Any] | None,
        lease_claimable: bool = False,
        exit_permitted: bool = False,
    ) -> dict[str, Any]:
        if time.monotonic() >= deadline and not any(
            c["code"] == "cto-probe-timeout" for c in (*cap_checks, *adm_checks)
        ):
            (cap_checks if mode == "capability" else adm_checks).append({
                "code": "cto-probe-timeout",
                "ok": False,
                "detail": "Probe exceeded its 15-second budget.",
            })
        checks = [*cap_checks, *adm_checks]
        timed_out = any(c["code"] == "cto-probe-timeout" for c in checks)
        cap_ok = bool(cap_checks) and all(c["ok"] for c in cap_checks) and not timed_out
        adm_base_ok = (
            bool(adm_checks)
            and all(
                c["ok"]
                for c in adm_checks
                if c["code"] not in {"cto-monitor-lease-active", "cto-monitor-lease-inactive"}
            )
            and not timed_out
        )
        start_ok = cap_ok and adm_base_ok and lease_claimable
        exit_ok = cap_ok and adm_base_ok and exit_permitted
        if mode == "capability":
            ready = cap_ok
        elif mode == "exit":
            ready = exit_ok
        else:
            ready = start_ok
        safe_provider = target_provider if target_provider in _VALID_PROVIDERS else None
        safe_account = target_account if target_account in _VALID_ACCOUNT_LABELS else None
        tuple_dig = (
            cto_tuple_digest(safe_provider, safe_account, target_model, target_effort)
            if safe_provider and safe_account and target_model and target_effort
            else None
        )
        verdict = {
            "schema_version": 2,
            "mode": mode,
            "provider": safe_provider,
            "account": safe_account,
            "model": target_model,
            "effort": target_effort,
            "tuple_digest": tuple_dig,
            "designation_revision": designation["revision"] if designation else None,
            "designation_digest": designation["designation_digest"] if designation else None,
            "designation_state": designation["state"] if designation else None,
            "workspace_sha256": _sha256_path(root) if root is not None else None,
            "interpreter_sha256": _sha256_path(actual_interpreter),
            "release": release,
            "capability_ready": cap_ok,
            "start_permitted": start_ok,
            "exit_permitted": exit_ok,
            "ready": ready,
            "checks": checks,
            "checked_at": datetime.now(UTC).isoformat(),
        }
        if on_verdict is not None:
            on_verdict(verdict)
        return verdict

    # 1. Bind release & interpreter.
    if expected_release is not None and expected_release != release:
        cap_checks.append({"code": "cto-release-mismatch", "ok": False, "detail": "Installed release did not match."})
    else:
        cap_checks.append({"code": "cto-release", "ok": True, "detail": f"Release {release}."})

    interp_ok = True
    lu_py = os.environ.get("LU_PYTHON", "")
    if lu_py:
        try:
            if _canonical_interpreter(Path(lu_py)) != actual_interpreter:
                interp_ok = False
        except (OSError, ValueError):
            interp_ok = False
    if expected_interpreter is not None:
        try:
            if _canonical_interpreter(expected_interpreter) != actual_interpreter:
                interp_ok = False
        except (OSError, ValueError):
            interp_ok = False
    cap_checks.append({
        "code": "cto-interpreter" if interp_ok else "cto-interpreter-mismatch",
        "ok": interp_ok,
        "detail": "Interpreter binding verified." if interp_ok else "Interpreter binding did not match.",
    })

    # 2. Bind host policy & workspace.
    try:
        wrapper_path = default_cto_start_wrapper() if wrapper is None else wrapper
        policy = cto_start_policy(wrapper_path)
        root, cfg = _validated_policy_paths(policy)
        if workspace is not None and workspace != root:
            raise ValueError("workspace mismatch")
    except (KeyError, OSError, RuntimeError, ValueError):
        cap_checks.append({
            "code": "cto-start-policy-unverified",
            "ok": False,
            "detail": "CTO workspace policy unavailable.",
        })
        return _finish(
            target_provider=provider,
            target_account=account,
            target_model=None,
            target_effort=None,
            root=None,
            designation=None,
        )

    # 3. Fence the whole state-reading check window under a read-only shared lock on
    #    the existing `.cto-rollover.lock` (never creating the lock file).
    try:
        rollover_lock = _acquire_rollover_read_lock(deadline)
    except TimeoutError:
        cap_checks.append({
            "code": "cto-probe-timeout",
            "ok": False,
            "detail": "Timed out waiting for CTO rollover lock.",
        })
        return _finish(
            target_provider=provider,
            target_account=account,
            target_model=None,
            target_effort=None,
            root=root,
            designation=None,
        )
    except ValueError as exc:
        cap_checks.append({
            "code": str(exc) or "CTO_ROLLOVER_LOCK_UNAVAILABLE",
            "ok": False,
            "detail": "CTO rollover lock could not be safely acquired.",
        })
        return _finish(
            target_provider=provider,
            target_account=account,
            target_model=None,
            target_effort=None,
            root=root,
            designation=None,
        )

    try:
        # 3a. Read current designation (read-only; never mutates).
        designation: dict[str, Any] | None = None
        designation_error: str | None = None
        try:
            designation = read_cto_designation_file(cfg, policy=policy, check_enabled=False)
        except CtoDesignationRefused as exc:
            designation_error = exc.code
        except Exception:
            designation_error = "CTO_DESIGNATION_SCHEMA_INVALID"

        target_provider = provider or (designation["provider"] if designation else None)
        if target_provider not in {"claude", "codex"}:
            adm_checks.append({
                "code": designation_error or "CTO_DESIGNATION_MISSING",
                "ok": False,
                "detail": "CTO provider could not be resolved from designation.",
            })
            return _finish(
                target_provider=None,
                target_account=account,
                target_model=None,
                target_effort=None,
                root=root,
                designation=designation,
            )

        target_model = "claude-opus-5-5" if target_provider == "claude" else "gpt-6.3-astra"
        target_effort = "high"
        target_account = account
        if target_account is None:
            if designation is not None and designation["provider"] == target_provider:
                target_account = designation["account"]
            elif target_provider == "codex":
                target_account = policy["CODEX_ACCOUNT"]
            else:
                # Never substitute account a for absent or corrupt required account data.
                selected = _check(root, "CTO_LEGACY_ACCOUNT_INVALID", "cto_start_saved_account", str(cfg / "claude-account"), deadline=deadline)
                if selected["ok"]:
                    try:
                        raw_acct = _call(root, "cto_start_saved_account", str(cfg / "claude-account"), deadline=deadline)
                        acct_val = raw_acct.stdout.strip()
                        if raw_acct.returncode == 0 and acct_val in {"a", "b"}:
                            target_account = acct_val
                    except (OSError, subprocess.SubprocessError):
                        target_account = None

        # Validate candidate tuple against catalog and host policy.
        tuple_ok = False
        if target_account is None:
            cap_checks.append({
                "code": "CTO_DESIGNATION_ACCOUNT_INVALID",
                "ok": False,
                "detail": "Required account selection is absent or invalid.",
            })
        else:
            try:
                validate_cto_tuple(
                    target_provider,
                    target_account,
                    target_model,
                    target_effort,
                    policy=policy,
                    check_enabled=True,
                )
                tuple_ok = True
                cap_checks.append({"code": "cto-target-tuple", "ok": True, "detail": "Candidate tuple verified."})
            except CtoDesignationRefused as exc:
                cap_checks.append({"code": exc.code, "ok": False, "detail": "Candidate tuple refused by catalog or policy."})

        # 4. Unconditional role check.
        try:
            codex_cto_role(cfg / "CTO-ROLE-PROMPT.txt", root)
        except SupervisorError:
            cap_checks.append({"code": "cto-role-readable", "ok": False, "detail": "CTO role prompt is missing or unsafe."})
        else:
            cap_checks.append({"code": "cto-role-readable", "ok": True, "detail": "Passed."})

        # 5. Unconditional tracker executable & real tracker read.
        if time.monotonic() >= deadline:
            cap_checks.append({"code": "cto-probe-timeout", "ok": False, "detail": "Probe exceeded its 15-second budget."})
            return _finish(
                target_provider=target_provider,
                target_account=target_account,
                target_model=target_model,
                target_effort=target_effort,
                root=root,
                designation=designation,
            )
        cap_checks.append(_check_tracker(deadline))

        # 6. Unconditional Monitor health & authoritative stream schema.
        if time.monotonic() >= deadline:
            cap_checks.append({"code": "cto-probe-timeout", "ok": False, "detail": "Probe exceeded its 15-second budget."})
            return _finish(
                target_provider=target_provider,
                target_account=target_account,
                target_model=target_model,
                target_effort=target_effort,
                root=root,
                designation=designation,
            )
        monitor_checks, live_lease = _check_monitor(deadline, designation)
        cap_checks.extend(monitor_checks)

        # 7. Provider-specific read-only capability checks.
        if time.monotonic() < deadline:
            if target_provider == "codex":
                opt_in = _check(root, "CTO_CODEX_OPT_IN_REQUIRED", "cto_start_codex_opt_in", policy["CODEX_ENABLED"], deadline=deadline)
                launcher_chk = _check(
                    root,
                    "CTO_CODEX_LAUNCHER_UNAVAILABLE",
                    "cto_start_codex_launcher",
                    target_account or "",
                    policy["CODEX_LAUNCHER"],
                    deadline=deadline,
                )
                cap_checks.extend((opt_in, launcher_chk))
                if opt_in["ok"] and launcher_chk["ok"] and target_account and time.monotonic() < deadline:
                    cap_checks.append(_check(root, "cto-codex-native", "probe_codex", target_account, deadline=deadline))
                if target_account and time.monotonic() < deadline:
                    cap_checks.append(_check_codex_quota(target_account, deadline))
            else:
                launcher = Path(policy["LAUNCHER"])
                available = (
                    launcher.is_absolute()
                    and not launcher.is_symlink()
                    and launcher.is_file()
                    and os.access(launcher, os.X_OK)
                )
                cap_checks.append({"code": "claude-launcher", "ok": available, "detail": "Package launcher availability."})
                if time.monotonic() < deadline:
                    cap_checks.append(_check(root, "claude-workspace-hooks", "probe_claude_hooks", deadline=deadline))
                if time.monotonic() < deadline:
                    cap_checks.append(_check(root, "claude-profile", "probe_claude_profile", target_model, deadline=deadline))
                if tuple_ok and target_account in {"a", "b"}:
                    directory = policy["ACCOUNT_" + target_account.upper()]
                    try:
                        trust_state = claude_workspace_trust(
                            str(root),
                            {**os.environ, "CLAUDE_CONFIG_DIR": directory},
                            write=False,
                        )
                        if trust_state == "trusted":
                            cap_checks.append({"code": "claude-trust", "ok": True, "detail": "Workspace trusted."})
                        else:
                            cap_checks.append({
                                "code": "cto-claude-workspace-untrusted",
                                "ok": False,
                                "detail": "Workspace is not trusted in the selected Claude config.",
                            })
                    except ClaudeTrustRefusedError as exc:
                        cap_checks.append({
                            "code": f"cto-claude-trust-{exc.reason}",
                            "ok": False,
                            "detail": "Claude workspace trust check refused.",
                        })
                    if time.monotonic() < deadline:
                        cap_checks.append(
                            _check(root, "claude-account", "cto_start_claude_auth", target_account, directory, deadline=deadline)
                        )
                    if time.monotonic() < deadline:
                        cap_checks.append(
                            _check(root, "claude-weekly-usage", "probe_claude_weekly", directory, deadline=deadline)
                        )

        # 8. Admission checks: rollover lock required for actionable start/exit, designation match,
        #    and rollover gate (unconditional, even with Codex disabled).
        if not rollover_lock.locked:
            adm_checks.append({
                "code": "CTO_ROLLOVER_LOCK_ABSENT",
                "ok": False,
                "detail": "Rollover lock file is absent; read-only probe withholds start and exit permission.",
            })
        if designation is None:
            adm_checks.append({
                "code": designation_error or "CTO_DESIGNATION_MISSING",
                "ok": False,
                "detail": "Approved CTO designation is missing or invalid.",
            })
        else:
            des_code = "cto-designation"
            des_ok = True
            des_detail = "Approved designation matches target."
            if designation["provider"] != target_provider:
                des_code, des_ok, des_detail = "CTO_DESIGNATION_PROVIDER_MISMATCH", False, "Designation names another provider."
            elif target_account is None or designation["account"] != target_account:
                des_code, des_ok, des_detail = "CTO_DESIGNATION_ACCOUNT_MISMATCH", False, "Designation names another account."
            elif designation["model"] != target_model:
                des_code, des_ok, des_detail = "CTO_DESIGNATION_MODEL_MISMATCH", False, "Designation names another model."
            elif designation["effort"] != target_effort:
                des_code, des_ok, des_detail = "CTO_DESIGNATION_EFFORT_MISMATCH", False, "Designation names another effort."
            elif expected_revision is not None and designation["revision"] != expected_revision:
                des_code, des_ok, des_detail = "CTO_DESIGNATION_REVISION_CHANGED", False, "Designation revision changed."
            elif expected_digest is not None and designation["designation_digest"] != expected_digest:
                des_code, des_ok, des_detail = "CTO_DESIGNATION_DIGEST_MISMATCH", False, "Designation digest did not match."
            adm_checks.append({"code": des_code, "ok": des_ok, "detail": des_detail})

        lease_active = live_lease is not None and live_lease.get("state") == "active"
        lease_claimable = live_lease is None or live_lease.get("state") in {"released", "closed"}
        emit_lease_status = True
        exit_permitted = False

        if time.monotonic() >= deadline:
            adm_checks.append({"code": "cto-probe-timeout", "ok": False, "detail": "Probe exceeded its 15-second budget."})
        else:
            rollover_env: dict[str, str] = {}
            if designation is not None:
                rollover_env["CTO_DESIGNATION_REVISION"] = str(designation["revision"])
                rollover_env["CTO_DESIGNATION_DIGEST"] = str(designation["designation_digest"])
            try:
                rollover_proc = _call(
                    root, "cto_start_rollover", "--with-source", target_provider, "-B",
                    deadline=deadline, extra_env=rollover_env,
                )
            except subprocess.TimeoutExpired:
                adm_checks.append({"code": "cto-probe-timeout", "ok": False, "detail": "Rollover check timed out."})
            except (OSError, subprocess.SubprocessError):
                adm_checks.append({
                    "code": "CTO_PROVIDER_PREFLIGHT_UNAVAILABLE",
                    "ok": False,
                    "detail": "Rollover check could not complete.",
                })
            else:
                if rollover_proc.returncode == 0:
                    parsed_rollover = _parse_rollover_output(rollover_proc.stdout.strip())
                    if parsed_rollover is None:
                        adm_checks.append({
                            "code": "CTO_PROVIDER_PREFLIGHT_REFUSED",
                            "ok": False,
                            "detail": "Rollover check returned an unexpected receipt payload.",
                        })
                    else:
                        receipt, pkt_src = parsed_rollover
                        lock_err = rollover_lock.verify_unchanged()
                        if lock_err is not None:
                            adm_checks.append({
                                "code": lock_err,
                                "ok": False,
                                "detail": "Concurrent CTO rollover mutation detected during probe check window.",
                            })
                        elif _designation_drifted(cfg, policy, designation):
                            adm_checks.append({
                                "code": "CTO_DESIGNATION_REVISION_CHANGED",
                                "ok": False,
                                "detail": "Designation changed while evaluating rollover admission.",
                            })
                        elif time.monotonic() >= deadline:
                            adm_checks.append({
                                "code": "cto-probe-timeout",
                                "ok": False,
                                "detail": "Probe exceeded its 15-second budget.",
                            })
                        else:
                            adm_checks.append({"code": "CTO_PROVIDER_PREFLIGHT_REFUSED", "ok": True, "detail": "Passed."})
                            # Verify live CTO incumbent tuple evidence BEFORE the final Monitor read through
                            # the bounded subprocess helper so slow capsule or /proc reads cannot exceed the
                            # probe deadline or hold LOCK_SH past budget, and _check_monitor below stays the
                            # very last I/O operation before emitting the verdict while LOCK_SH remains held.
                            # Monitor's atomic claim/release is the authoritative action-time lease fence.
                            incumbent_timed_out = False
                            verified_undirected_lease: tuple[int, str] | None = None
                            if (
                                pkt_src is None
                                and designation is not None
                                and designation["state"] == "confirmed"
                                and receipt == "none"
                                and live_lease is not None
                                and live_lease.get("state") == "active"
                                and isinstance(live_lease.get("generation"), int)
                                and isinstance(live_lease.get("lease_digest"), str)
                            ):
                                try:
                                    verified_ok = _verify_incumbent_bounded(
                                        state_root=rollover_lock.state_root,
                                        policy=policy,
                                        current_lease=live_lease,
                                        provider=designation["provider"],
                                        account=designation["account"],
                                        model=designation["model"],
                                        effort=designation["effort"],
                                        deadline=deadline,
                                    )
                                except subprocess.TimeoutExpired:
                                    incumbent_timed_out = True
                                    verified_ok = False
                                except (OSError, subprocess.SubprocessError, ValueError):
                                    verified_ok = False
                                if verified_ok:
                                    verified_undirected_lease = (
                                        int(live_lease["generation"]),
                                        str(live_lease["lease_digest"]),
                                    )

                            if incumbent_timed_out:
                                adm_checks.append({
                                    "code": "cto-probe-timeout",
                                    "ok": False,
                                    "detail": "Probe exceeded its 15-second budget.",
                                })
                                lease_active = False
                                lease_claimable = False
                                exit_permitted = False
                                emit_lease_status = False
                            else:
                                # Final authoritative Monitor read (last I/O before in-memory verdict + stdout flush).
                                fresh_checks, fresh_lease = _check_monitor(deadline, designation)
                                fresh_failed = [c for c in fresh_checks if not c["ok"]]
                                if fresh_failed:
                                    adm_checks.extend(fresh_failed)
                                    lease_active = False
                                    lease_claimable = False
                                    exit_permitted = False
                                    emit_lease_status = False
                                elif time.monotonic() >= deadline:
                                    adm_checks.append({
                                        "code": "cto-probe-timeout",
                                        "ok": False,
                                        "detail": "Probe exceeded its 15-second budget.",
                                    })
                                    lease_active = False
                                    lease_claimable = False
                                    exit_permitted = False
                                    emit_lease_status = False
                                else:
                                    live_lease = fresh_lease
                                    lease_active = live_lease is not None and live_lease.get("state") == "active"
                                    lease_claimable = live_lease is None or live_lease.get("state") in {"released", "closed"}
                                    if lease_active and designation is not None and live_lease is not None:
                                        if pkt_src is not None:
                                            # Directed exit permission binds to the exact source incumbent carried
                                            # from the bounded rollover detection (cross-provider and same-seat).
                                            exit_permitted = (
                                                live_lease.get("generation") == pkt_src[1]
                                                and live_lease.get("lease_digest") == pkt_src[2]
                                                and _holder_matches_provider(live_lease, pkt_src[0])
                                            )
                                        elif designation["state"] == "confirmed" and receipt == "none":
                                            # Confirmed undirected exit permission requires the exact lease-bound
                                            # CTO tuple verified above at or above confirmed_generation.
                                            src = designation.get("source")
                                            src_map = src if isinstance(src, Mapping) else {}
                                            conf_gen = designation.get("confirmed_generation")
                                            on_source_gen = live_lease.get("generation") == src_map.get("stream_generation")
                                            digest_ok = (not on_source_gen) or (
                                                live_lease.get("lease_digest") == src_map.get("stream_lease_digest")
                                            )
                                            exit_permitted = (
                                                verified_undirected_lease is not None
                                                and live_lease.get("generation") == verified_undirected_lease[0]
                                                and live_lease.get("lease_digest") == verified_undirected_lease[1]
                                                and isinstance(conf_gen, int)
                                                and isinstance(live_lease.get("generation"), int)
                                                and live_lease["generation"] >= conf_gen
                                                and digest_ok
                                                and _holder_matches_provider(live_lease, designation["provider"])
                                            )
                                    if mode == "exit" and lease_active and not exit_permitted:
                                        adm_checks.append({
                                            "code": "cto-exit-incumbent-mismatch",
                                            "ok": False,
                                            "detail": "Active Monitor lease does not match the authorized incumbent for exit.",
                                        })
                else:
                    refused = _REFUSAL.search(rollover_proc.stderr)
                    adm_checks.append({
                        "code": refused[1] if refused else "CTO_PROVIDER_PREFLIGHT_REFUSED",
                        "ok": False,
                        "detail": "Refused by the shared start check.",
                    })

        if emit_lease_status:
            if lease_active:
                if mode == "admission":
                    adm_checks.append({
                        "code": "cto-monitor-lease-active",
                        "ok": False,
                        "detail": "An active CTO incumbent holds the stream lease; start requires a released lease.",
                    })
                elif mode == "exit":
                    adm_checks.append({
                        "code": "cto-monitor-lease-active",
                        "ok": True,
                        "detail": "Active CTO incumbent stream lease verified for exit.",
                    })
            elif mode == "exit":
                adm_checks.append({
                    "code": "cto-monitor-lease-inactive",
                    "ok": False,
                    "detail": "No active CTO incumbent holds the stream lease.",
                })

        return _finish(
            target_provider=target_provider,
            target_account=target_account,
            target_model=target_model,
            target_effort=target_effort,
            root=root,
            designation=designation,
            lease_claimable=lease_claimable,
            exit_permitted=exit_permitted,
        )
    finally:
        rollover_lock.close()


def probe(provider: str, workspace: Path | None) -> list[Check]:
    """Compatibility helper returning the check list for ``provider``."""
    checks: list[Check] = probe_report(provider, workspace)["checks"]
    return checks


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
    if args.verify_incumbent_stdin:
        return _run_verify_incumbent_stdin()
    if args.workspace is not None and not args.workspace.is_absolute():
        parser.error("--workspace must be absolute")
    if args.expected_interpreter is not None and not args.expected_interpreter.is_absolute():
        parser.error("--expected-interpreter must be absolute")
    if not (0 < args.timeout <= _MAX_PROBE_TIMEOUT_SECONDS):
        parser.error(f"--timeout must be between 0 and {_MAX_PROBE_TIMEOUT_SECONDS:g} seconds")
    if (
        args.provider is not None
        and args.account is None
        and args.mode == "admission"
        and args.expected_revision is None
        and args.expected_digest is None
        and args.expected_release is None
        and args.expected_interpreter is None
        and args.timeout == DEFAULT_PROBE_TIMEOUT_SECONDS
        and probe is not _ORIG_PROBE
    ):
        return _report(args.provider, probe(args.provider, args.workspace))
    verdict = probe_report(
        args.provider,
        args.workspace,
        account=args.account,
        mode=args.mode,
        expected_revision=args.expected_revision,
        expected_digest=args.expected_digest,
        expected_release=args.expected_release,
        expected_interpreter=args.expected_interpreter,
        timeout_seconds=args.timeout,
        on_verdict=lambda payload: print(json.dumps(payload), flush=True),
    )
    return 0 if verdict["ready"] else 3


_ORIG_PROBE = probe


if __name__ == "__main__":
    raise SystemExit(main())
