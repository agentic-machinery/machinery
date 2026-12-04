"""Offline local collection for per-host project state (no network, no SSH)."""

from __future__ import annotations

import os
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lu_machinery.api.codexbar_usage import SUBSCRIPTION_PROVIDERS, fetch_codexbar_usage
from lu_machinery.api.fleet_workers_collect import collect_local_workers_for_reporter
from lu_machinery.api.project_state_sanitize import sanitize_lane_usage_entry
from lu_machinery.common.git_context import sanitized_git_env
from lu_machinery.common.release_layout import is_release_root
from lu_machinery.common.repo_root import configured_product_root
from lu_machinery.orchestration.fleet_repos import FleetRepoError, load_fleet_repos

_FULL_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_GIT_TIMEOUT_S = 4.0
_SERVICE_ORDER = ("sources", "api", "astro", "work")

ServiceStateFn = Callable[[str], str]
ListenerPidFn = Callable[[str], int | None]
ProcessCwdFn = Callable[[int], Path | None]


@dataclass(frozen=True)
class ServiceDefinition:
    name: str
    port: int
    match: str
    repo: str


SERVICE_DEFINITIONS: tuple[ServiceDefinition, ...] = (
    ServiceDefinition("sources", 8766, ".mcp/servers/sources/server.py", "learn-ukrainian"),
    ServiceDefinition(
        "api",
        8765,
        f"{Path(__file__).parents[1].name}.{Path(__file__).parent.name}.main:app",
        "learn-ukrainian",
    ),
    ServiceDefinition("astro", 4321, "astro", "learn-ukrainian"),
    ServiceDefinition("work", 8769, "-m work_projection", "sibling"),
)


def _git(cwd: Path, *args: str) -> str | None:
    try:
        result = subprocess.run(
            ["git", "--no-optional-locks", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=_GIT_TIMEOUT_S,
            check=False,
            env=sanitized_git_env(),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def resolve_primary_repo_root(start: Path) -> Path:
    """Return the human primary checkout (mirrors services.sh PUBLIC_PRIMARY_ROOT)."""
    start = start.resolve()
    common = _git(start, "rev-parse", "--path-format=absolute", "--git-common-dir")
    if common and Path(common).name == ".git":
        return Path(common).parent.resolve()
    return start


def default_collection_root() -> Path:
    """The checkout a collection reads when none is given: the configured product root.

    The reporter unit runs from that checkout, but the Monitor API runs from its state
    directory, which is not a checkout (#2118). Without a configured root, the process
    directory is used, as the reporter command line does.
    """
    return configured_product_root() or Path.cwd()


def resolve_work_private_root(primary_root: Path) -> Path:
    configured = os.environ.get("LEARN_UKRAINIAN_INFRA_PRIVATE_ROOT", "").strip()
    if configured:
        return Path(configured).expanduser().resolve()
    repo = load_fleet_repos().get("infra-private")
    if repo is None or not re.fullmatch(r"[A-Za-z0-9_-]+", repo.local_name):
        raise FleetRepoError("fleet registry must give infra-private a sibling checkout name")
    return (primary_root.parent / repo.local_name).resolve()


def origin_main_age_s(repo_root: Path) -> float | None:
    """Seconds since the last fetch (FETCH_HEAD mtime), or ``None`` when the checkout was never fetched."""
    fetch_head = repo_root / ".git" / "FETCH_HEAD"
    if not fetch_head.is_file():
        # Absolute: a relative --git-dir would resolve against this process's cwd, not repo_root.
        git_dir = _git(repo_root, "rev-parse", "--absolute-git-dir")
        if git_dir:
            fetch_head = Path(git_dir) / "FETCH_HEAD"
    if not fetch_head.is_file():
        return None
    return max(0.0, time.time() - fetch_head.stat().st_mtime)


def collect_primary_state(repo_root: Path) -> dict[str, Any] | None:
    head = _git(repo_root, "rev-parse", "HEAD")
    origin_main = _git(repo_root, "rev-parse", "refs/remotes/origin/main")
    if not origin_main:
        origin_main = _git(repo_root, "rev-parse", "origin/main")
    if not head or not origin_main or not _FULL_SHA_RE.fullmatch(head) or not _FULL_SHA_RE.fullmatch(origin_main):
        return None
    counts = _git(repo_root, "rev-list", "--left-right", "--count", "origin/main...HEAD")
    if counts is None:
        return None
    try:
        behind, ahead = map(int, counts.split())
    except ValueError:
        return None
    status = _git(repo_root, "status", "--porcelain")
    if status is None:
        return None
    dirty_count = sum(1 for line in status.splitlines() if line.strip())
    age = origin_main_age_s(repo_root)
    return {
        "head_sha": head,
        "origin_main_sha": origin_main,
        "origin_main_age_s": None if age is None else round(age, 2),
        "ahead": ahead,
        "behind": behind,
        "dirty_count": dirty_count,
    }


def collect_worktree_count(repo_root: Path) -> int | None:
    """Registered worktree count, or ``None`` when ``git worktree list`` failed.

    An empty successful listing is zero. A failure is not a count.
    """
    listing = _git(repo_root, "worktree", "list", "--porcelain")
    if listing is None:
        return None
    return sum(1 for line in listing.splitlines() if line.startswith("worktree "))


def classify_serving_root(cwd: Path) -> dict[str, Any]:
    try:
        resolved = cwd.resolve()
    except OSError:
        return _unresolved_serving("cwd_unreadable")
    if is_release_root(resolved):
        sha = resolved.name
        if _FULL_SHA_RE.fullmatch(sha):
            return {
                "serving_mode": "release",
                "serving_sha": sha,
                "checkout_sha": None,
            }
    head = _git(resolved, "rev-parse", "HEAD")
    if head and _FULL_SHA_RE.fullmatch(head):
        return {
            "serving_mode": "checkout",
            "serving_sha": None,
            "checkout_sha": head,
        }
    if _git(resolved, "rev-parse", "--git-dir") is None:
        return _unresolved_serving("cwd_not_git_repo")
    return _unresolved_serving("head_unresolvable")


def _unresolved_serving(reason: str) -> dict[str, Any]:
    """Serving fields for a running service whose code identity cannot be resolved (#8591)."""
    return {
        "serving_mode": "unknown",
        "serving_sha": None,
        "checkout_sha": None,
        "unresolved_reason": reason,
    }


def _default_listener_pid(port: int) -> int | None:
    lsof = os.environ.get("SVC_LSOF_BIN", "lsof")
    try:
        result = subprocess.run(
            [lsof, "-tiTCP:" + str(port), "-sTCP:LISTEN"],  # lock-lint: ok SVC_LSOF_BIN overrides lsof
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        line = line.strip()
        if line.isdigit():
            return int(line)
    return None


def _default_process_cwd(pid: int) -> Path | None:
    proc_cwd = Path(f"/proc/{pid}/cwd")
    if proc_cwd.exists():
        try:
            return proc_cwd.resolve()
        except OSError:
            return None
    lsof = os.environ.get("SVC_LSOF_BIN", "lsof")
    try:
        result = subprocess.run(
            [lsof, "-p", str(pid), "-d", "cwd", "-Fn"],  # lock-lint: ok SVC_LSOF_BIN overrides lsof
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    for line in result.stdout.splitlines():
        if line.startswith("n") and len(line) > 1:
            candidate = Path(line[1:])
            if candidate.is_dir():
                return candidate.resolve()
    return None


def _cmdline_for_pid(pid: int) -> str:
    proc_cmdline = Path(f"/proc/{pid}/cmdline")
    if proc_cmdline.is_file():
        try:
            raw = proc_cmdline.read_bytes().replace(b"\0", b" ").decode("utf-8", errors="replace").strip()
            if raw:
                return raw
        except OSError:
            pass
    try:
        result = subprocess.run(
            ["ps", "-o", "args=", "-p", str(pid)],
            capture_output=True,
            text=True,
            timeout=2.0,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return result.stdout.strip()


def _default_service_state(name: str, definition: ServiceDefinition) -> str:
    pid = _default_listener_pid(definition.port)
    if pid is None:
        if name == "work":
            try:
                private = resolve_work_private_root(resolve_primary_repo_root(default_collection_root()))
            except ValueError:  # FleetRepoError, or an unusable configured product root
                return "unavailable"
            if not (private / ".git").exists() and not (private / ".git").is_file():
                return "unavailable"
            # Intentional: the private work-service checkout, not this repo.
            if not (private / ".venv" / "bin" / "python").is_file():
                return "unavailable"
            if not (private / "work_projection").is_dir():
                return "unavailable"
        return "stopped"
    cmdline = _cmdline_for_pid(pid)
    if definition.match not in cmdline:
        return "blocked"
    return "running"


def collect_service_row(
    definition: ServiceDefinition,
    *,
    service_state: ServiceStateFn | None = None,
    listener_pid: Callable[[str], int | None] | None = None,
    process_cwd: ProcessCwdFn | None = None,
) -> dict[str, Any]:
    def _default_pid(name: str) -> int | None:
        for item in SERVICE_DEFINITIONS:
            if item.name == name:
                return _default_listener_pid(item.port)
        return None

    pid_fn = listener_pid or _default_pid
    cwd_fn = process_cwd or _default_process_cwd

    if service_state is None:
        state = _default_service_state(definition.name, definition)
    else:
        state = service_state(definition.name)
    row: dict[str, Any] = {
        "name": definition.name,
        "state": state,
        "repo": definition.repo,
        "serving_mode": "checkout",
        "serving_sha": None,
        "checkout_sha": None,
    }
    if state != "running":
        return row

    # A running service is never reported as checkout-without-sha: when its
    # code identity cannot be resolved the row says so explicitly instead of
    # failing validation of the whole report (#8591).
    pid = pid_fn(definition.name)
    if pid is None:
        row.update(_unresolved_serving("no_listener_pid"))
        return row
    cwd = cwd_fn(pid)
    if cwd is None:
        row.update(_unresolved_serving("cwd_unreadable"))
        return row
    row.update(classify_serving_root(cwd))
    return row


# Account keys from slice A. ``codex`` in SUBSCRIPTION_PROVIDERS stays account a.
# ``codex:b`` is account b. The sanitizer drops a lane token it does not allow.
_CODEX_ACCOUNT_USAGE_KEYS = ("codex:b",)


def _lane_usage_row_from_provider(provider: str) -> dict[str, Any] | None:
    data = fetch_codexbar_usage(provider)
    if not isinstance(data, dict) or data.get("status") != "healthy":
        return None
    weekly_used = data.get("weekly_used_pct")
    resets_at = data.get("weekly_resets_at")
    if weekly_used is None or not isinstance(resets_at, str):
        return None
    lane = provider if provider in _CODEX_ACCOUNT_USAGE_KEYS else (data.get("lane") or provider)
    return sanitize_lane_usage_entry(
        {
            "lane": lane,
            "window": "weekly",
            "used_pct": weekly_used,
            "resets_at": resets_at,
        }
    )


def collect_lane_usage() -> list[dict[str, Any]] | None:
    rows: list[dict[str, Any]] = []
    for provider in (*SUBSCRIPTION_PROVIDERS, *_CODEX_ACCOUNT_USAGE_KEYS):
        row = _lane_usage_row_from_provider(provider)
        if row is not None:
            rows.append(row)
    return rows or None


def collect_local_document(
    host_id: str,
    *,
    repo_root: Path | None = None,
    service_state: ServiceStateFn | None = None,
    listener_pid: Callable[[str], int | None] | None = None,
    process_cwd: ProcessCwdFn | None = None,
    include_lane_usage: bool = False,
) -> dict[str, Any] | None:
    start = (repo_root or default_collection_root()).resolve()
    primary_root = resolve_primary_repo_root(start)
    primary = collect_primary_state(primary_root)
    if primary is None:
        return None
    worktree_count = collect_worktree_count(primary_root)
    if worktree_count is None:
        return None

    services = [
        collect_service_row(
            definition,
            service_state=service_state,
            listener_pid=listener_pid,
            process_cwd=process_cwd,
        )
        for definition in SERVICE_DEFINITIONS
    ]
    document: dict[str, Any] = {
        "host_id": host_id,
        "primary": primary,
        "worktrees": {"count": worktree_count},
        "services": services,
        "workers": collect_local_workers_for_reporter(),
        "collected_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
    }
    if include_lane_usage:
        lane_usage = collect_lane_usage()
        if lane_usage is not None:
            document["lane_usage"] = lane_usage
    return document
