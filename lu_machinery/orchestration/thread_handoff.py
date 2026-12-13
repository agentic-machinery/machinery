#!/usr/bin/env python
"""Prepare and guard agent-specific thread handoffs.

The Codex app can expose thread and automation tools to an agent, but a local
repo script cannot assume those app-only tools exist. This helper gathers the
durable local state, writes a handoff packet, generates the replacement-thread
bootstrap prompt, and records a lease that prevents old automation cleanup
until the replacement thread is explicitly confirmed.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import importlib.util
import json
import logging
import os
import re
import shlex
import sqlite3
import stat
import sys
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import ExitStack, closing, contextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

# Direct file-path callers need this checkout on the import path before installation.
# This selects code only; product and shared-state roots remain explicitly configured.
if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from lu_machinery.common import json_depth
from lu_machinery.common.repo_root import primary_root, product_root
from lu_machinery.common.repo_root import state_root as shared_state_root
from lu_machinery.identity import KNOWN_HARNESS_EXECUTABLES
from lu_machinery.orchestration import task_identity
from lu_machinery.orchestration.process_identity import (
    ProcessSnapshot,
    _default_machine_id,
    _default_process_snapshot,
    _process_is_alive,
    git_environment,
    run_command,
)
from lu_machinery.orchestration.task_family import codex_state as task_family_codex_state
from lu_machinery.orchestration.task_family import rollover as task_family_rollover
from lu_machinery.orchestration.task_family import rollover_registry as task_family_rollover_registry
from lu_machinery.orchestration.task_family.storage import advisory_lock as task_family_advisory_lock
from lu_machinery.session_streams.model import Lease
from lu_machinery.session_supervisor.remote import lease_digest

SCHEMA_VERSION = 2
DEFAULT_MONITOR_BASE_URL = "http://127.0.0.1:8765"
DEFAULT_AGENT = "orchestrator"
DEFAULT_ROUTER_AGENTS = ("orchestrator", "codex", "claude", "gemini")
AGENT_NAME_RE = re.compile(r"^[a-z][a-z0-9-]*$")
LINEAGE_ID_RE = re.compile(r"^[a-z][a-z0-9-]{0,63}$")
ROLLOVER_ID_RE = re.compile(r"^rollover-[a-z0-9]+(?:-[a-z0-9]+)*$")
DEFAULT_ROUTER_PATH = Path("docs/session-state/current.md")
ORCHESTRATOR_HANDOFF_PATH = Path("docs/session-state/codex-orchestrator-handoff.md")
DEFAULT_STALE_HOURS = 12
# Default warning threshold (percentage of window)
DEFAULT_CONTEXT_THRESHOLD = 88.0
THREAD_LEASE_SCHEMA_VERSION = 2
# This package's import name, from the unresolved file location: never from __package__, which a
# short import spelling (orchestration.x with scripts/ on sys.path) shortens. Rendered commands
# name it as `-m <module>`: a checkout of the product has no such file path to run.
_PACKAGE = f"{Path(os.path.abspath(__file__)).parents[1].name}.{Path(os.path.abspath(__file__)).parent.name}"
_MACHINERY = _PACKAGE.partition(".")[0]

MAX_HARNESS_ANCESTOR_HOPS = 10
# Start times are compared at whole-second resolution, not a wider tolerance.
# psutil reports sub-second precision; the `ps -o lstart=` fallback only has
# whole-second precision. Truncating both to integer epoch seconds before
# comparing is exact given that shared precision floor — a wider tolerance
# would silently accept a pid-reused process that started within the same
# multi-second window as a "match". Pid reuse within the same wall-clock
# second is not distinguished from the original process (an accepted,
# documented gap — the real precision boundary, not an arbitrary widening).


def repo_root_from_file() -> Path:
    return product_root()


def canonical_state_root(repo_root: Path) -> Path:
    """Return the configured shared-state root; repo_root is the in-tree start hint."""
    return shared_state_root(repo_root)


def resolve_roots(repo_root_arg: Path | None) -> tuple[Path, Path]:
    """Return the active checkout and the root that owns rollover runtime state.

    An explicit ``--repo-root`` keeps isolated invocations self-contained.
    Otherwise the product and shared-state anchors are resolved independently.
    """
    if repo_root_arg is not None:
        repo_root = repo_root_arg.resolve()
        return repo_root, repo_root
    repo_root = repo_root_from_file().resolve()
    return repo_root, shared_state_root()


def _resolve_cto_roots(repo_root_arg: Path | None) -> tuple[Path, Path]:
    canonical_state = shared_state_root().resolve()
    if repo_root_arg is not None:
        repo_root, state_root = resolve_roots(repo_root_arg)
        if state_root.resolve() != canonical_state:
            raise ValueError("CTO_DESIGNATION_STATE_ROOT_MISMATCH")
        return repo_root, canonical_state
    return primary_root().resolve(), canonical_state


def normalize_agent_name(value: str | None) -> str:
    agent = (value or DEFAULT_AGENT).strip().lower()
    if not AGENT_NAME_RE.fullmatch(agent):
        raise ValueError("agent names must match [a-z][a-z0-9-]* so handoff paths cannot escape the repo")
    return agent


def argparse_agent_name(value: str) -> str:
    try:
        return normalize_agent_name(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


CODEX_PROVIDER_AGENT = "codex"
LANE_SLOT_ENV = "SESSION_HANDOFF_AGENT"
CTO_ROLLOVER_SLOTS = {"claude": ("claude-epics", "claude-code"), "codex": ("codex-epics", "codex-cli")}
CTO_ROLLOVER_RECEIPT_ENV = "CTO_LAUNCHER_ROLLOVER_RECEIPT"
_CTO_NOTE_ID = re.compile(r"[A-Z]+-[0-9]+")
# Lease commands already receive the exact slot from the SessionStart hook.
_LANE_SLOT_EXEMPT_COMMANDS = frozenset(
    {"claim-thread-lease", "release-thread-lease", "refresh-thread-lease-heartbeat"}
)


def codex_lane_slot_from_env(environ: Mapping[str, str] | None = None) -> str | None:
    """Return the Codex lane's rollover namespace, or None outside a Codex lane.

    The name is decided once, by ``handoff_identity_for_codex_epic`` in
    ``scripts/lib/handoff_identity.sh``. The launcher exports it as
    ``SESSION_HANDOFF_AGENT`` and runs its pre-lease detect with the same value,
    so a packet prepared from inside the lane is found by the next launch (#12567).
    """
    env = os.environ if environ is None else environ
    slot = (env.get(LANE_SLOT_ENV) or "").strip().lower()
    if not slot.startswith(f"{CODEX_PROVIDER_AGENT}-") or not AGENT_NAME_RE.fullmatch(slot):
        return None
    return slot


def resolve_rollover_agent(
    requested: str,
    *,
    state_root: Path,
    lineage_id: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> str:
    """Map the bare ``codex`` namespace to the launching lane's slot.

    Only the bare provider name is mapped, and only inside a launcher-started
    Codex lane. A named lineage that already exists under ``codex`` and not
    under the slot stays where it was prepared, so older packets remain usable.
    """
    if requested != CODEX_PROVIDER_AGENT:
        return requested
    slot = codex_lane_slot_from_env(environ)
    if slot is None:
        return requested
    if lineage_id:
        base = state_root / ".agent" / "thread-rollovers"
        if (base / requested / lineage_id).exists() and not (base / slot / lineage_id).exists():
            return requested
    return slot


def apply_lane_slot(args: argparse.Namespace) -> None:
    """Resolve ``args.agent`` through :func:`resolve_rollover_agent` before dispatch.

    An explicit ``--state-file`` already names the packet, so its agent is kept.
    """
    agent = getattr(args, "agent", None)
    if agent != CODEX_PROVIDER_AGENT or getattr(args, "command", None) in _LANE_SLOT_EXEMPT_COMMANDS:
        return
    if getattr(args, "state_file", None):
        return
    try:
        _, state_root = resolve_roots(args.repo_root)
    except ValueError:
        return  # The command reports the root error itself.
    args.agent = resolve_rollover_agent(agent, state_root=state_root, lineage_id=getattr(args, "lineage_id", None))


def normalize_lineage_id(value: str) -> str:
    lineage_id = value.strip().lower()
    if not LINEAGE_ID_RE.fullmatch(lineage_id):
        raise ValueError("lineage ids must match [a-z][a-z0-9-]{0,63} so runtime paths cannot escape the repo")
    return lineage_id


def normalize_rollover_id(value: str) -> str:
    rollover_id = value.strip().lower()
    if rollover_id != value or not ROLLOVER_ID_RE.fullmatch(rollover_id):
        raise ValueError(
            "rollover ids must match rollover-[a-z0-9]+(-[a-z0-9]+)* so runtime paths cannot escape the repo"
        )
    return rollover_id


def argparse_lineage_id(value: str) -> str:
    try:
        return normalize_lineage_id(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def argparse_rollover_id(value: str) -> str:
    try:
        return normalize_rollover_id(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def lineage_id_for(agent: str, active_thread_id: str) -> str:
    """Derive a stable, path-safe lineage for one active runtime thread."""
    digest = hashlib.sha256(f"{agent}\0{active_thread_id.strip()}".encode()).hexdigest()
    return f"lineage-{digest[:24]}"


def runtime_dir(agent: str, lineage_id: str, generation: int, rollover_id: str) -> Path:
    return Path(".agent/thread-rollovers") / agent / lineage_id / f"generation-{generation:04d}" / rollover_id


def default_state_path(agent: str, lineage_id: str) -> Path:
    return Path(".agent/thread-rollovers") / agent / lineage_id / "lease.json"


def default_thread_lease_path(agent: str) -> Path:
    """Return the single-writer lease for one cold-start handoff slot.

    Rollover packets intentionally permit distinct lineages for the same agent.
    That is correct for replacement-thread history, but it cannot arbitrate two
    independently launched driver sessions.  This flat, per-slot lease does.
    """
    return Path(".agent") / f"{agent}-thread-lease.json"


def refuse_live_legacy_successor(state_root: Path, *, agent: str, thread_id: str) -> None:
    """Veto operator legacy disposition on positive process or heartbeat evidence."""
    import psutil

    for process in psutil.process_iter():
        try:
            with process.oneshot():
                command = process.cmdline()
                names = {process.name(), Path(command[0]).name if command else ""}
                if "codex" not in names:
                    continue
                if (
                    any(arg == thread_id or arg.partition("=")[2] == thread_id for arg in command[1:])
                    and process.status() != psutil.STATUS_ZOMBIE
                ):
                    raise ValueError("live codex process found for the exact successor thread")
        except psutil.NoSuchProcess:
            continue
        except (psutil.AccessDenied, OSError) as exc:
            raise ValueError("successor process probe unavailable") from exc
    lease_path = state_root / default_thread_lease_path(agent)
    if lease_path.is_symlink():
        raise ValueError("successor heartbeat lease must not be a symlink")
    if lease_path.exists():
        lease = json_depth.loads(lease_path.read_text(encoding="utf-8"), max_depth=512)
        if not isinstance(lease, dict):
            raise ValueError("successor heartbeat lease is malformed")
        if lease.get("owner_thread_id") == thread_id and lease.get("heartbeat_at"):
            raise ValueError("positive heartbeat found for the exact successor thread")


def default_bootstrap_path(agent: str, lineage_id: str, generation: int, rollover_id: str) -> Path:
    return runtime_dir(agent, lineage_id, generation, rollover_id) / "bootstrap.md"


def default_thread_handoff_path(agent: str, lineage_id: str, generation: int, rollover_id: str) -> Path:
    return runtime_dir(agent, lineage_id, generation, rollover_id) / "handoff.md"


def replacement_packet_paths(agent: str, lineage_id: str, generation: int, rollover_id: str) -> dict[str, str]:
    """Return the complete, immutable set of paths reserved by one rollover."""
    packet_dir = runtime_dir(agent, lineage_id, generation, rollover_id)
    return {
        "runtime_path": packet_dir.as_posix(),
        "bootstrap_prompt_path": (packet_dir / "bootstrap.md").as_posix(),
        "handoff_path": (packet_dir / "handoff.md").as_posix(),
        "identity_receipt_path": (packet_dir / "identity-receipt.json").as_posix(),
    }


def default_handoff_path(agent: str) -> Path:
    if agent == DEFAULT_AGENT:
        return ORCHESTRATOR_HANDOFF_PATH
    if agent == "codex":
        # Codex UI rollovers read the orchestrator compatibility pointer. There
        # is no separate Codex-specific durable handoff file in this repo.
        return Path("docs/session-state/current.orchestrator.md")
    return Path(f"docs/session-state/current.{agent}.md")


def router_agents(selected_agent: str) -> list[str]:
    agents = list(DEFAULT_ROUTER_AGENTS)
    if selected_agent not in agents:
        agents.append(selected_agent)
    return agents


def utc_now() -> datetime:
    return datetime.now(UTC).replace(microsecond=0)


def isoformat_z(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def parse_iso_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        text = str(value)
        text.encode("utf-8")
        if "\x00" in text:
            raise ValueError("timestamp contains NUL")
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    except (KeyError, OSError, TypeError, ValueError, ArithmeticError, RecursionError):
        return None


def rel(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def repo_local_path(repo_root: Path, value: Path) -> Path:
    """Resolve an operator-supplied path only when it remains inside this repository."""
    candidate = (repo_root / value).resolve()
    try:
        candidate.relative_to(repo_root.resolve())
    except ValueError as exc:
        raise ValueError(f"path must stay under the repository root: {value}") from exc
    return candidate


def resolve_state_path(
    *,
    repo_root: Path,
    state_root: Path,
    supplied_state_file: Path | None,
    default_path: Path | None,
) -> Path:
    """Resolve an explicit fixture path or a canonical default runtime path."""
    if supplied_state_file is not None:
        return repo_local_path(repo_root, supplied_state_file)
    if default_path is None:
        raise ValueError("--lineage-id is required when --state-file is not supplied")
    return repo_local_path(state_root, default_path)


def git_output(repo_root: Path, *args: str, timeout_s: int = 10) -> str:
    result = run_command(["git", *args], cwd=repo_root, timeout_s=timeout_s, env=git_environment())
    if result.returncode != 0:
        return ""
    return result.stdout


def http_get_json(base_url: str, path: str, timeout_s: float = 3.0) -> dict[str, Any]:
    url = base_url.rstrip("/") + path
    req = urllib.request.Request(url, headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as response:
            body = response.read().decode("utf-8", errors="replace")
    except (OSError, urllib.error.HTTPError, urllib.error.URLError) as exc:
        return {"_error": f"{type(exc).__name__}: {exc}"}
    try:
        data = json_depth.loads(body, max_depth=512)
    except json.JSONDecodeError as exc:
        return {"_error": f"JSONDecodeError: {exc}"}
    return data if isinstance(data, dict) else {"value": data}


def _bundle_member_path(value: str) -> str:
    if not isinstance(value, str) or not value or "\\" in value:
        raise ValueError("bundle member path is malformed")
    path = Path(value)
    if not path.parts or path.is_absolute() or ".." in path.parts or path.parts[0] == "manifest.json":
        raise ValueError("bundle member path is unsafe")
    return path.as_posix()


def _lane_handoff_candidates(repo_root: Path, stream_id: str) -> tuple[str, ...]:
    try:
        from lu_machinery.session_streams.inventory import epic_handoff_map

        return tuple(epic_handoff_map(repo_root).get(stream_id, ()))
    except (OSError, ValueError, ImportError):
        return ()


def gh_json(repo_root: Path, args: list[str], timeout_s: int = 15) -> Any:
    result = run_command(["gh", *args], cwd=repo_root, timeout_s=timeout_s)
    if result.returncode != 0:
        return {"_error": result.stderr or result.stdout or "gh command failed"}
    try:
        return json_depth.loads(result.stdout or "[]", max_depth=512)
    except json.JSONDecodeError as exc:
        return {"_error": f"JSONDecodeError: {exc}"}


# The boundaries bytes.splitlines() honours: CRLF, bare CR, bare LF. Inlined
# rather than imported from scripts.common.jsonl because this script runs by
# file path in bootstrapped trees that ship only its own dependencies (#9556).
_GIT_LOG_RECORD_BOUNDARY = re.compile(r"\r\n?|\n")


def parse_git_log(raw: str) -> list[dict[str, str]]:
    commits: list[dict[str, str]] = []
    # One ``%h%x09%s`` record per physical line; a subject may contain NEL/LS/PS.
    for line in _GIT_LOG_RECORD_BOUNDARY.split(raw):
        parts = line.split("\t", 1)
        if not parts or not parts[0]:
            continue
        commits.append(
            {
                "sha": parts[0],
                "subject": parts[1] if len(parts) > 1 else "",
            }
        )
    return commits


def parse_status(raw: str) -> list[dict[str, str]]:
    files: list[dict[str, str]] = []
    for line in raw.splitlines():
        if not line:
            continue
        if len(line) > 2 and line[2] == " ":
            status = line[:2].strip() or line[:2]
            path = line[3:]
        elif len(line) > 1 and line[1] == " ":
            # run_command strips the porcelain line's leading worktree-status
            # column when the index is clean (for example `` M file``).
            status = line[0]
            path = line[2:]
        else:
            status = line[:2].strip() or line[:2]
            path = line[3:] if len(line) > 3 else ""
        files.append(
            {
                "status": status,
                "path": path,
            }
        )
    return files


def parse_ahead_behind(raw: str, upstream: str) -> dict[str, Any] | None:
    if not raw:
        return None
    parts = raw.split()
    if len(parts) < 2:
        return {"upstream": upstream, "parse_error": f"unexpected rev-list output: {raw!r}"}
    try:
        behind = int(parts[0])
        ahead = int(parts[1])
    except ValueError:
        return {"upstream": upstream, "parse_error": f"non-integer rev-list output: {raw!r}"}
    return {"ahead": ahead, "behind": behind, "upstream": upstream}


def gather_git_state(repo_root: Path) -> dict[str, Any]:
    branch = git_output(repo_root, "branch", "--show-current") or "DETACHED"
    head = git_output(repo_root, "rev-parse", "--short=10", "HEAD")
    full_head = git_output(repo_root, "rev-parse", "HEAD")
    upstream = git_output(repo_root, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}")
    ahead_behind = None
    if upstream:
        counts = git_output(repo_root, "rev-list", "--left-right", "--count", f"{upstream}...HEAD")
        ahead_behind = parse_ahead_behind(counts, upstream)

    return {
        "repo_root": str(repo_root),
        "branch": branch,
        "head": head,
        "full_head": full_head,
        "ahead_behind": ahead_behind,
        "last_commits": parse_git_log(git_output(repo_root, "log", "-5", "--pretty=format:%h%x09%s")),
        "modified_files": parse_status(git_output(repo_root, "status", "--short")),
    }


def source_checkout_binding(git_state: Mapping[str, Any]) -> dict[str, Any]:
    """Bind a rollover to one clean source revision.

    ``git status --short`` includes tracked and untracked files but excludes
    ignored runtime state, which is exactly the continuity boundary required
    for local rollover packets.
    """
    full_head = git_state.get("full_head")
    modified_files = git_state.get("modified_files")
    if not isinstance(full_head, str) or not full_head.strip():
        raise ValueError("source checkout HEAD could not be determined")
    if not isinstance(modified_files, list):
        raise ValueError("source checkout status could not be determined")
    if modified_files:
        paths = ", ".join(
            str(item.get("path") or "unknown") if isinstance(item, dict) else "unknown" for item in modified_files[:5]
        )
        raise ValueError(f"source checkout must be clean before prepare; dirty paths: {paths}")
    return {"full_head": full_head, "clean": True}


def source_checkout_binding_error(replacement: Mapping[str, Any]) -> str | None:
    binding = replacement.get("source_checkout")
    if not isinstance(binding, dict):
        return "live rollover is missing its source checkout binding"
    if set(binding) not in ({"full_head", "clean"}, {"full_head", "clean", "head_advanced_to"}):
        return "live rollover source checkout binding is malformed"
    if binding.get("clean") is not True:
        return "live rollover source checkout binding is not clean"
    full_head = binding.get("full_head")
    if not isinstance(full_head, str) or not full_head.strip():
        return "live rollover source checkout HEAD is malformed"
    if "head_advanced_to" in binding:
        head_advanced = binding.get("head_advanced_to")
        if not isinstance(head_advanced, str) or not head_advanced.strip():
            return "live rollover source checkout HEAD is malformed"
    return None


def checkout_continuity_error(
    replacement: Mapping[str, Any],
    current_git_state: Mapping[str, Any],
    *,
    is_ancestor: Callable[[str, str], bool | None] | None = None,
) -> str | None:
    binding_error = source_checkout_binding_error(replacement)
    if binding_error:
        return binding_error

    current_head = current_git_state.get("full_head")
    if not isinstance(current_head, str) or not current_head.strip():
        return "invoking checkout HEAD could not be determined"

    modified_files = current_git_state.get("modified_files")
    if not isinstance(modified_files, list):
        return "invoking checkout status could not be determined"
    if modified_files:
        paths = ", ".join(
            str(item.get("path") or "unknown") if isinstance(item, dict) else "unknown" for item in modified_files[:5]
        )
        return f"invoking checkout must be clean; dirty paths: {paths}"

    expected_head = replacement["source_checkout"]["full_head"]
    if current_head == expected_head:
        return None

    if is_ancestor is None:
        return f"invoking checkout HEAD {current_head} does not match prepared HEAD {expected_head} (ancestry undeterminable)"

    expected_is_ancestor = is_ancestor(expected_head, current_head)
    if expected_is_ancestor is None:
        return f"invoking checkout HEAD {current_head} does not match prepared HEAD {expected_head} (ancestry undeterminable)"
    elif expected_is_ancestor is True:
        return None

    current_is_ancestor = is_ancestor(current_head, expected_head)
    if current_is_ancestor is True:
        return f"invoking checkout HEAD {current_head} is a rewind (strict ancestor of prepared HEAD {expected_head})"
    elif current_is_ancestor is False:
        return f"invoking checkout HEAD {current_head} has diverged from prepared HEAD {expected_head}"
    else:
        return f"invoking checkout HEAD {current_head} does not match prepared HEAD {expected_head} (ancestry undeterminable)"


def require_checkout_continuity(replacement: Mapping[str, Any], repo_root: Path) -> None:
    def is_ancestor(expected_head: str, current_head: str) -> bool | None:
        res = run_command(
            ["git", "merge-base", "--is-ancestor", expected_head, current_head],
            cwd=repo_root,
            env=git_environment(),
        )
        if res.returncode == 0:
            return True
        elif res.returncode == 1:
            return False
        else:
            return None

    current_git_state = gather_git_state(repo_root)
    error = checkout_continuity_error(replacement, current_git_state, is_ancestor=is_ancestor)
    if error:
        raise ValueError(f"checkout continuity failed: {error}")

    current_head = current_git_state.get("full_head")
    expected_head = replacement["source_checkout"]["full_head"]
    if current_head != expected_head and isinstance(replacement, dict):
        source_checkout = replacement.get("source_checkout")
        if isinstance(source_checkout, dict):
            source_checkout["head_advanced_to"] = current_head


def gather_monitor_state(base_url: str) -> dict[str, Any]:
    return {
        "base_url": base_url.rstrip("/"),
        "orient": http_get_json(base_url, "/api/orient?fresh=true"),
        "active_delegates": http_get_json(base_url, "/api/delegate/active"),
        "completed_delegates": http_get_json(base_url, "/api/delegate/tasks?status=done&limit=5"),
        "worktrees": http_get_json(base_url, "/api/worktrees"),
    }


def gather_github_state(repo_root: Path) -> dict[str, Any]:
    return {
        "open_prs": gh_json(
            repo_root,
            [
                "pr",
                "list",
                "--state",
                "open",
                "--json",
                "number,title,headRefName,mergeStateStatus,statusCheckRollup,url,updatedAt,isDraft,reviewDecision",
                "--limit",
                "20",
            ],
        ),
        "open_issues": gh_json(
            repo_root,
            [
                "issue",
                "list",
                "--state",
                "open",
                "--json",
                "number,title,url,updatedAt,labels",
                "--limit",
                "10",
            ],
        ),
    }


def gather_snapshot(repo_root: Path, base_url: str) -> dict[str, Any]:
    return {
        "generated_at": isoformat_z(utc_now()),
        "git": gather_git_state(repo_root),
        "monitor": gather_monitor_state(base_url),
        "github": gather_github_state(repo_root),
    }


def load_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"schema_version": SCHEMA_VERSION}
    try:
        data = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=512)
    except (OSError, json.JSONDecodeError) as exc:
        return {
            "schema_version": SCHEMA_VERSION,
            "state_error": f"unreadable state file: {path}: {type(exc).__name__}: {exc}",
        }
    if not isinstance(data, dict):
        return {"schema_version": SCHEMA_VERSION, "state_error": f"state file is not a JSON object: {path}"}
    schema_version = data.get("schema_version", 1)
    if schema_version not in {1, SCHEMA_VERSION}:
        return {
            "schema_version": SCHEMA_VERSION,
            "state_error": f"unsupported state schema version {schema_version!r}: {path}",
        }
    data["schema_version"] = schema_version
    return data


def state_error_payload(state: dict[str, Any], state_path: Path, repo_root: Path) -> dict[str, Any] | None:
    error = state.get("state_error")
    if not error:
        return None
    return {
        "error": str(error),
        "state_file": rel(state_path, repo_root),
        "hint": "Inspect the file, restore it, or rerun prepare with --force-reset-state to start a new lease.",
    }


def write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def _epoch_seconds(value: float) -> int:
    """Truncate to whole epoch seconds — the precision both start-time probes share.

    psutil.create_time() returns sub-second precision; the `ps -o lstart=` fallback only
    parses whole seconds. Comparing at whole-second resolution is exact for both instead of
    papering over the gap with an arbitrary tolerance window.
    """
    return int(value)


def _find_harness_ancestor(
    starting_pid: int,
    *,
    process_snapshot: Callable[[int], ProcessSnapshot | None] | None = None,
    max_hops: int = MAX_HARNESS_ANCESTOR_HOPS,
) -> ProcessSnapshot | None:
    """Walk the parent-pid chain (bounded) for the nearest known-harness ancestor.

    A hook subprocess's immediate parent is often a short-lived launcher
    subshell, never the durable session owner. Recording that transient pid
    as ``owner_pid`` would make a live session look dead the moment the
    subshell exits, and the lease would be stolen out from under it while it
    is still driving. Walking to the nearest recognizable harness process
    (``claude``, ``codex``, ...) finds the actual long-lived owner instead.

    ``process_snapshot`` resolves inside the body (not as a bound default) so
    tests can either inject a fake process table here or monkeypatch
    ``_default_process_snapshot`` and have callers like ``claim_thread_lease``
    (which never pass an override) pick it up too.
    """
    snapshot_fn = process_snapshot or _default_process_snapshot
    pid: int | None = starting_pid
    seen: set[int] = set()
    for _ in range(max_hops):
        if pid is None or pid <= 0 or pid in seen:
            return None
        seen.add(pid)
        snapshot = snapshot_fn(pid)
        if snapshot is None:
            return None
        if snapshot.candidate_basenames & KNOWN_HARNESS_EXECUTABLES:
            return snapshot
        pid = snapshot.ppid
    return None


def _derive_owner_liveness_fields(
    starting_pid: int,
    *,
    process_snapshot: Callable[[int], ProcessSnapshot | None] | None = None,
    machine_id: Callable[[], str | None] | None = None,
) -> dict[str, Any]:
    """Derive the v2 identity fields, or {} when liveness cannot be established.

    An empty result is a legitimate, expected outcome (no harness ancestor
    found, or no stable machine id available) — callers write a v2 lease
    without liveness fields, which is the documented uncheckable path.
    """
    machine_id_fn = machine_id or _default_machine_id
    try:
        ancestor = _find_harness_ancestor(starting_pid, process_snapshot=process_snapshot)
    except Exception:
        ancestor = None
    if ancestor is None or ancestor.started_at is None:
        return {}
    try:
        resolved_machine_id = machine_id_fn()
    except Exception:
        resolved_machine_id = None
    if not resolved_machine_id:
        return {}
    return {
        "owner_pid": ancestor.pid,
        "owner_pid_started_at": ancestor.started_at,
        "owner_machine_id": resolved_machine_id,
    }


def _lease_liveness_checkable(
    lease: Mapping[str, Any],
    *,
    machine_id: Callable[[], str | None] | None = None,
) -> bool:
    """A lease's liveness is checkable only with a complete, current-machine v2 identity."""
    if lease.get("schema_version") != THREAD_LEASE_SCHEMA_VERSION:
        return False
    pid = lease.get("owner_pid")
    started_at = lease.get("owner_pid_started_at")
    recorded_machine_id = lease.get("owner_machine_id")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return False
    if not isinstance(started_at, (int, float)) or isinstance(started_at, bool):
        return False
    if not isinstance(recorded_machine_id, str) or not recorded_machine_id.strip():
        return False
    machine_id_fn = machine_id or _default_machine_id
    try:
        current_machine_id = machine_id_fn()
    except Exception:
        return False
    return bool(current_machine_id) and recorded_machine_id == current_machine_id


def _evaluate_owner_liveness(
    lease: Mapping[str, Any],
    *,
    process_is_alive: Callable[[int], bool] | None = None,
    process_snapshot: Callable[[int], ProcessSnapshot | None] | None = None,
    machine_id: Callable[[], str | None] | None = None,
) -> tuple[str, str]:
    """Return (path, reason); path is one of "alive", "dead", "uncheckable".

    Never raises: a probe failure of any kind is an uncheckable verdict, not
    an exception that could block a SessionStart hook.
    """
    if not _lease_liveness_checkable(lease, machine_id=machine_id):
        return "uncheckable", "lease has no complete, current-machine liveness identity"
    pid = int(lease["owner_pid"])
    recorded_started_at = float(lease["owner_pid_started_at"])
    is_alive_fn = process_is_alive or _process_is_alive
    snapshot_fn = process_snapshot or _default_process_snapshot
    try:
        alive = is_alive_fn(pid)
    except Exception as exc:
        return "uncheckable", f"liveness probe raised: {type(exc).__name__}: {exc}"
    if not alive:
        return "dead", "owner process not found or is a zombie (ESRCH, or confirmed defunct)"
    try:
        snapshot = snapshot_fn(pid)
    except Exception as exc:
        return "uncheckable", f"start-time probe raised: {type(exc).__name__}: {exc}"
    if snapshot is None or snapshot.started_at is None:
        return "uncheckable", "owner process is alive but its start time could not be determined"
    if _epoch_seconds(snapshot.started_at) != _epoch_seconds(recorded_started_at):
        return "dead", "owner pid was reused by an unrelated process (start time mismatch)"
    return "alive", "owner process is alive and its start time matches"


def _read_lease_json(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    """Read a lease file without ever raising. Returns (payload, corrupt_error).

    ``(None, None)`` means no file exists. ``(None, "<error>")`` means the file
    exists but is unreadable or not a JSON object — unlike the old raising
    loader, this is recoverable: the caller heals by acquiring a fresh lease
    rather than wedging SessionStart shut with no release path.
    """
    if not path.exists():
        return None, None
    try:
        payload = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=512)
    except (OSError, json.JSONDecodeError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    if not isinstance(payload, dict):
        return None, "thread lease is not a JSON object"
    return payload, None


def _new_thread_lease_record(
    *,
    agent: str,
    generation: int,
    owner_thread_id: str,
    acquired_at: str,
    now: datetime,
    starting_pid: int,
    previous_owner_thread_id: str | None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "schema_version": THREAD_LEASE_SCHEMA_VERSION,
        "agent": agent,
        "state": "held",
        "generation": generation,
        "owner_thread_id": owner_thread_id,
        "acquired_at": acquired_at,
        "heartbeat_at": isoformat_z(now),
        **_derive_owner_liveness_fields(starting_pid),
    }
    if previous_owner_thread_id is not None:
        record["replaced_owner_thread_id"] = previous_owner_thread_id
    return record


def _fresh_acquire_result(
    lease_path: Path,
    *,
    agent: str,
    owner_thread_id: str,
    now: datetime,
    starting_pid: int,
    recovered_from_corrupt_lease: str | None = None,
) -> dict[str, Any]:
    """Write and report a brand-new generation-1 lease (no prior owner to reconcile)."""
    record = _new_thread_lease_record(
        agent=agent,
        generation=1,
        owner_thread_id=owner_thread_id,
        acquired_at=isoformat_z(now),
        now=now,
        starting_pid=starting_pid,
        previous_owner_thread_id=None,
    )
    write_json_atomic(lease_path, record)
    result = {
        "status": "acquired",
        "lease_path": lease_path,
        "owner_thread_id": owner_thread_id,
        "generation": 1,
        "heartbeat_at": record["heartbeat_at"],
        "replaced_owner_thread_id": None,
        "liveness_fields_recorded": "owner_pid" in record,
    }
    if recovered_from_corrupt_lease is not None:
        result["recovered_from_corrupt_lease"] = recovered_from_corrupt_lease
    return result


def _same_owner_refresh_result(
    lease_path: Path,
    existing_raw: Mapping[str, Any],
    *,
    agent: str,
    owner_thread_id: str,
    now: datetime,
    starting_pid: int,
) -> dict[str, Any]:
    """Rewrite the lease this exact owner already holds, re-deriving liveness identity.

    Rule E: this always re-derives the full v2 identity fields, so a legacy
    v1 lease refreshed by its own owner is upgraded to v2 rather than staying
    permanently stuck on the uncheckable fallback path.
    """
    raw_generation = existing_raw.get("generation")
    generation = raw_generation if isinstance(raw_generation, int) and raw_generation >= 1 else 1
    acquired_at = existing_raw.get("acquired_at")
    if not isinstance(acquired_at, str) or parse_iso_datetime(acquired_at) is None:
        acquired_at = isoformat_z(now)
    record = _new_thread_lease_record(
        agent=agent,
        generation=generation,
        owner_thread_id=owner_thread_id,
        acquired_at=acquired_at,
        now=now,
        starting_pid=starting_pid,
        previous_owner_thread_id=None,
    )
    write_json_atomic(lease_path, record)
    return {
        "status": "refreshed",
        "lease_path": lease_path,
        "owner_thread_id": owner_thread_id,
        "generation": generation,
        "heartbeat_at": record["heartbeat_at"],
        "liveness_fields_recorded": "owner_pid" in record,
    }


def _same_owner_identity_confirmed(
    existing_raw: Mapping[str, Any], starting_pid: int, *, require_proof: bool = False
) -> bool:
    """True only when a resumed thread id is provably driven by the SAME process as before.

    A same-owner refresh must never blindly preserve generation across a process change: a
    resumed thread id (e.g. `claude --resume`) can be driven by a brand-new harness process
    with a different pid, and if its lease kept the old generation, a delayed SessionEnd
    release from the dead predecessor process — which cached that same old generation from
    its own SessionStart — would still pass release_thread_lease's fencing and delete the
    *successor's* live lease. When the recorded identity is checkable but a fresh probe
    cannot confirm it still matches, this returns False so the caller reacquires with a new
    generation instead of assuming continuity across an unproven process boundary.

    ``require_proof`` controls what happens when the recorded lease has NO checkable identity
    at all (legacy v1, or a v2 lease that could never derive one) — there is nothing to
    contradict continuity with, but also nothing to prove it either:

    - Default (``False``), used by ``claim_thread_lease``'s explicit same-owner resume: this
      returns True **only for a legacy v1 lease**, so the v1->v2 upgrade-on-refresh behavior
      (rule E) still heals a legacy lease the first time its own owner resumes it.
    - ``True``, used by ``refresh_thread_lease_heartbeat``: this returns False. A heartbeat
      call is implicit and frequent, not an explicit resume — it must never assume unproven
      process continuity just to keep writing a lease it cannot actually verify it still owns.
      A no-op there is safe: nothing takes a lease over on heartbeat age anymore, so a stale
      heartbeat on an uncheckable lease costs nothing.

    A **v2** lease whose identity is merely unusable (incomplete liveness fields, or another
    machine's) is NOT eligible for that upgrade concession, even on the explicit-resume path.
    Its predecessor ran under this schema and therefore may already have exported this exact
    generation at its own SessionStart, so preserving the generation would let a delayed
    ``SessionEnd`` from that dead process pass ``release_thread_lease``'s fencing and delete
    the *successor's* live lease — the precise double-driving the generation fence exists to
    stop, leaking in exactly the case where the lease is least verifiable. Only v1 predates
    the generation export and so provably cannot hold a generation to release with.
    """
    if not _lease_liveness_checkable(existing_raw):
        if existing_raw.get("schema_version") != THREAD_LEASE_SCHEMA_VERSION:
            return not require_proof
        return False
    new_fields = _derive_owner_liveness_fields(starting_pid)
    if not new_fields:
        return False
    if new_fields["owner_pid"] != existing_raw.get("owner_pid"):
        return False
    return _epoch_seconds(new_fields["owner_pid_started_at"]) == _epoch_seconds(
        existing_raw.get("owner_pid_started_at")
    )


def _identity_changed_reacquire_result(
    lease_path: Path,
    existing_raw: Mapping[str, Any],
    *,
    agent: str,
    owner_thread_id: str,
    now: datetime,
    starting_pid: int,
) -> dict[str, Any]:
    """Reacquire with an incremented generation when the resuming process's identity changed.

    See `_same_owner_identity_confirmed`: this is what actually fences a delayed release from
    the dead predecessor process out — its cached generation no longer matches this lease.
    """
    raw_generation = existing_raw.get("generation")
    generation = raw_generation if isinstance(raw_generation, int) and raw_generation >= 1 else 1
    new_generation = generation + 1
    record = _new_thread_lease_record(
        agent=agent,
        generation=new_generation,
        owner_thread_id=owner_thread_id,
        acquired_at=isoformat_z(now),
        now=now,
        starting_pid=starting_pid,
        previous_owner_thread_id=owner_thread_id,
    )
    write_json_atomic(lease_path, record)
    return {
        "status": "acquired",
        "lease_path": lease_path,
        "owner_thread_id": owner_thread_id,
        "generation": new_generation,
        "heartbeat_at": record["heartbeat_at"],
        "replaced_owner_thread_id": owner_thread_id,
        "liveness_fields_recorded": "owner_pid" in record,
        "takeover_reason": "same thread id resumed under a different process identity (pid/start time changed)",
    }


IDLE_SUSPECTED_THRESHOLD_SECONDS = 45 * 60


def _humanize_duration(seconds: float) -> str:
    """Render a duration for a human operator reading a conflict/diagnosis payload."""
    total = max(0, int(seconds))
    if total < 60:
        return f"{total}s"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}m{secs:02d}s" if secs else f"{minutes}m"
    hours, mins = divmod(minutes, 60)
    if hours < 24:
        return f"{hours}h{mins:02d}m" if mins else f"{hours}h"
    days, hrs = divmod(hours, 24)
    return f"{days}d{hrs:02d}h" if hrs else f"{days}d"


def _cas_force_release_command(
    agent: str, *, owner_thread_id: str | None, generation: int | None, include_ack: bool = False
) -> str:
    """The exact CAS-scoped force-release command an operator should run.

    Never a bare ``--force``: it always pins the current owner/generation the
    caller observed, so a stale copy-pasted command refuses instead of
    silently deleting whatever lease happens to exist by the time it runs.
    """
    parts = [
        f".venv/bin/python -m {_PACKAGE}.thread_handoff release-thread-lease",
        f"--agent {shlex.quote(agent)}",
        "--force",
        f"--expect-owner-thread-id {shlex.quote(owner_thread_id or '')}",
        f"--expect-generation {generation if isinstance(generation, int) else 0}",
    ]
    if include_ack:
        parts.append("--acknowledge-live-owner")
    return " ".join(parts)


def _lease_conflict_diagnostics(
    *,
    agent: str,
    existing_raw: Mapping[str, Any],
    owner_thread_id: str | None,
    generation: int,
    heartbeat_at: datetime | None,
    now: datetime,
    liveness_path: str,
) -> dict[str, Any]:
    """Everything an operator needs to decide, without opening the lease file by hand."""
    owner_pid = existing_raw.get("owner_pid")
    owner_pid_started_at = existing_raw.get("owner_pid_started_at")
    owner_alive = True if liveness_path == "alive" else None
    heartbeat_age_seconds = (now - heartbeat_at).total_seconds() if heartbeat_at is not None else None
    return {
        "owner_pid": owner_pid if isinstance(owner_pid, int) else None,
        "owner_pid_started_at": (owner_pid_started_at if isinstance(owner_pid_started_at, (int, float)) else None),
        "owner_alive": owner_alive,
        "heartbeat_age_seconds": heartbeat_age_seconds,
        "heartbeat_age_humanized": (
            _humanize_duration(heartbeat_age_seconds) if heartbeat_age_seconds is not None else None
        ),
        "idle_suspected": bool(
            heartbeat_age_seconds is not None and heartbeat_age_seconds > IDLE_SUSPECTED_THRESHOLD_SECONDS
        ),
        "resolution": _cas_force_release_command(
            agent,
            owner_thread_id=owner_thread_id,
            generation=generation,
            include_ack=liveness_path == "alive",
        ),
    }


def _released_tombstone_record(
    existing_raw: Mapping[str, Any], *, released_by_thread_id: str, now: datetime, forced: bool = False
) -> dict[str, Any]:
    """A released lease is a tombstone, never a deleted file.

    Keeping the record (generation, prior owner/identity fields) lets a stale
    duplicate release call recognize "already released" and no-op, and lets
    the next claim continue the SAME monotonic generation counter instead of
    resetting to 1 — see ``claim_thread_lease``'s tombstone-reclaim branch.
    """
    record = dict(existing_raw)
    record["state"] = "released"
    record["released_at"] = isoformat_z(now)
    record["released_by_thread_id"] = released_by_thread_id
    if forced:
        record["released_forced"] = True
    return record


def claim_thread_lease(
    *,
    state_root: Path,
    agent: str,
    current_thread_id: str,
    now: datetime,
    starting_pid: int | None = None,
) -> dict[str, Any]:
    """Atomically claim or refresh a driver-session lease for ``agent``.

    Liveness is checked, not inferred from a clock: a different owner is a
    conflict while its process is confirmed alive, AND while its liveness
    cannot be checked at all (legacy v1 lease, cross-machine lease,
    unreadable process state). The clock never grants ownership to anyone —
    there is no emergency TTL that takes an uncheckable owner over on age.
    Silently stealing from a possibly-live owner would corrupt the very
    mutual exclusion this lease exists to provide; an uncheckable conflict
    instead surfaces the exact operator command (``release-thread-lease
    --force``) to unlock it. A confirmed-dead or pid-reused owner is
    reclaimed immediately regardless of clock age; an unreadable or
    malformed on-disk lease is treated as recoverable state, never as a
    reason to raise and block SessionStart.
    """
    owner_thread_id = current_thread_id.strip()
    if not owner_thread_id:
        raise ValueError("current thread id is required to claim a durable thread lease")

    resolved_starting_pid = starting_pid if starting_pid is not None else os.getpid()
    lease_path = repo_local_path(state_root, default_thread_lease_path(agent))
    lock_path = lease_path.with_suffix(lease_path.suffix + ".lock")

    with task_family_advisory_lock(lock_path):
        existing_raw, corrupt_error = _read_lease_json(lease_path)

        if corrupt_error is not None:
            return _fresh_acquire_result(
                lease_path,
                agent=agent,
                owner_thread_id=owner_thread_id,
                now=now,
                starting_pid=resolved_starting_pid,
                recovered_from_corrupt_lease=corrupt_error,
            )

        if existing_raw is None:
            return _fresh_acquire_result(
                lease_path,
                agent=agent,
                owner_thread_id=owner_thread_id,
                now=now,
                starting_pid=resolved_starting_pid,
            )

        if existing_raw.get("state") == "released":
            # A tombstone is held by nobody — reclaim unconditionally, but the
            # generation counter is monotonic and must never reset to 1 while
            # a tombstone exists (it is durable evidence of the last holder).
            raw_generation = existing_raw.get("generation")
            generation = raw_generation if isinstance(raw_generation, int) and raw_generation >= 1 else 0
            previous_owner = existing_raw.get("owner_thread_id")
            previous_owner = previous_owner if isinstance(previous_owner, str) and previous_owner.strip() else None
            new_generation = generation + 1
            record = _new_thread_lease_record(
                agent=agent,
                generation=new_generation,
                owner_thread_id=owner_thread_id,
                acquired_at=isoformat_z(now),
                now=now,
                starting_pid=resolved_starting_pid,
                previous_owner_thread_id=previous_owner,
            )
            write_json_atomic(lease_path, record)
            return {
                "status": "acquired",
                "lease_path": lease_path,
                "owner_thread_id": owner_thread_id,
                "generation": new_generation,
                "heartbeat_at": record["heartbeat_at"],
                "replaced_owner_thread_id": previous_owner,
                "liveness_fields_recorded": "owner_pid" in record,
                "takeover_reason": "lease was cooperatively released; claiming at the next monotonic generation",
            }

        held_by = existing_raw.get("owner_thread_id")
        held_by_valid = isinstance(held_by, str) and bool(held_by.strip())

        if held_by_valid and held_by == owner_thread_id:
            if _same_owner_identity_confirmed(existing_raw, resolved_starting_pid):
                return _same_owner_refresh_result(
                    lease_path,
                    existing_raw,
                    agent=agent,
                    owner_thread_id=owner_thread_id,
                    now=now,
                    starting_pid=resolved_starting_pid,
                )
            return _identity_changed_reacquire_result(
                lease_path,
                existing_raw,
                agent=agent,
                owner_thread_id=owner_thread_id,
                now=now,
                starting_pid=resolved_starting_pid,
            )

        raw_generation = existing_raw.get("generation")
        generation = raw_generation if isinstance(raw_generation, int) and raw_generation >= 1 else 0
        heartbeat_at = parse_iso_datetime(existing_raw.get("heartbeat_at"))
        previous_owner = held_by if held_by_valid else None
        liveness_path, liveness_reason = _evaluate_owner_liveness(existing_raw)

        if liveness_path == "alive":
            return {
                "status": "conflict",
                "lease_path": lease_path,
                "owner_thread_id": previous_owner,
                "generation": generation,
                "heartbeat_at": isoformat_z(heartbeat_at) if heartbeat_at else None,
                "liveness": "live_owner",
                "reason": liveness_reason,
                **_lease_conflict_diagnostics(
                    agent=agent,
                    existing_raw=existing_raw,
                    owner_thread_id=previous_owner,
                    generation=generation,
                    heartbeat_at=heartbeat_at,
                    now=now,
                    liveness_path=liveness_path,
                ),
            }

        if liveness_path == "uncheckable":
            # Never take over on clock age: an uncheckable owner might be alive.
            # heartbeat_at is diagnostic only here; it grants nobody ownership.
            return {
                "status": "conflict",
                "lease_path": lease_path,
                "owner_thread_id": previous_owner,
                "generation": generation,
                "heartbeat_at": isoformat_z(heartbeat_at) if heartbeat_at else None,
                "liveness": "liveness_unknown",
                "reason": liveness_reason,
                **_lease_conflict_diagnostics(
                    agent=agent,
                    existing_raw=existing_raw,
                    owner_thread_id=previous_owner,
                    generation=generation,
                    heartbeat_at=heartbeat_at,
                    now=now,
                    liveness_path=liveness_path,
                ),
            }

        # Only "dead" reaches here: a confirmed-dead or pid-reused owner is
        # reclaimed immediately, regardless of clock age.
        new_generation = generation + 1
        record = _new_thread_lease_record(
            agent=agent,
            generation=new_generation,
            owner_thread_id=owner_thread_id,
            acquired_at=isoformat_z(now),
            now=now,
            starting_pid=resolved_starting_pid,
            previous_owner_thread_id=previous_owner,
        )
        write_json_atomic(lease_path, record)
        return {
            "status": "acquired",
            "lease_path": lease_path,
            "owner_thread_id": owner_thread_id,
            "generation": new_generation,
            "heartbeat_at": record["heartbeat_at"],
            "replaced_owner_thread_id": previous_owner,
            "liveness_fields_recorded": "owner_pid" in record,
            "takeover_reason": liveness_reason,
        }


def release_thread_lease(
    *,
    state_root: Path,
    agent: str,
    current_thread_id: str,
    now: datetime,
    generation: int | None = None,
    starting_pid: int | None = None,
    force: bool = False,
    expect_owner_thread_id: str | None = None,
    expect_generation: int | None = None,
    acknowledge_live_owner: bool = False,
) -> dict[str, Any]:
    """Release a durable thread lease this exact owner (proven by identity or generation) holds.

    Best-effort by design: SessionEnd does not fire on SIGKILL, so the pid
    liveness check in ``claim_thread_lease`` remains the primary defense —
    this is only the fast, cooperative path. Never rewrites or upgrades a
    lease it does not own.

    A release never deletes the file — it rewrites it as a ``released``
    tombstone (see ``_released_tombstone_record``), preserving generation so
    the next claim continues the SAME monotonic counter rather than
    resetting to 1. A release against an already-released tombstone is
    always a no-op: there is nothing left to release.

    Identity is the primary fence, not generation: ``_same_owner_identity_confirmed``
    with ``require_proof=True`` re-derives the caller's harness-ancestor
    pid/start time rather than trusting a value it merely remembers, so it is
    strictly stronger than a caller-supplied generation. When the calling
    process's identity is confirmed, ``generation`` is OPTIONAL. When it is
    NOT confirmed (uncheckable lease, or a mismatched probe — e.g. a resumed
    thread id now driven by a different process, per
    ``_same_owner_identity_confirmed``'s docstring), the caller must supply
    the exact generation it holds, or this fails closed with a no-op —
    NEVER by reading the generation back off the lease file itself, which
    would make the check a tautology.

    ``force`` is the CAS-scoped operator escape hatch: it requires
    ``expect_owner_thread_id`` and ``expect_generation`` to match the current
    lease exactly (a bare ``--force`` with neither supplied is refused, never
    an unscoped delete), and additionally ``acknowledge_live_owner`` when the
    recorded owner process is verifiably alive.
    """
    owner_thread_id = current_thread_id.strip()
    if not force and not owner_thread_id:
        raise ValueError("current thread id is required to release a durable thread lease")

    resolved_starting_pid = starting_pid if starting_pid is not None else os.getpid()
    lease_path = repo_local_path(state_root, default_thread_lease_path(agent))
    lock_path = lease_path.with_suffix(lease_path.suffix + ".lock")

    with task_family_advisory_lock(lock_path):
        existing_raw, corrupt_error = _read_lease_json(lease_path)
        if existing_raw is None:
            return {
                "status": "noop",
                "lease_path": lease_path,
                "reason": "no lease file present" if corrupt_error is None else f"lease unreadable: {corrupt_error}",
            }

        held_by = existing_raw.get("owner_thread_id")
        held_generation = existing_raw.get("generation")

        if existing_raw.get("state") == "released":
            return {
                "status": "noop",
                "lease_path": lease_path,
                "reason": "lease is already released; nothing to release",
                "current_owner_thread_id": held_by,
                "current_generation": held_generation,
            }

        if force:
            if not expect_owner_thread_id or expect_generation is None:
                return {
                    "status": "refused",
                    "lease_path": lease_path,
                    "error_code": "THREAD_LEASE_FORCE_UNSCOPED",
                    "reason": (
                        "bare --force is refused; force release must be CAS-scoped to the exact "
                        "current owner and generation"
                    ),
                    "current_owner_thread_id": held_by,
                    "current_generation": held_generation,
                    "resolution": _cas_force_release_command(
                        agent,
                        owner_thread_id=held_by,
                        generation=held_generation,
                        include_ack=_evaluate_owner_liveness(existing_raw)[0] == "alive",
                    ),
                }
            if held_by != expect_owner_thread_id or held_generation != expect_generation:
                return {
                    "status": "refused",
                    "lease_path": lease_path,
                    "error_code": "THREAD_LEASE_FORCE_MISMATCH",
                    "reason": (
                        "force release refused: --expect-owner-thread-id/--expect-generation do not "
                        "match the current lease"
                    ),
                    "current_owner_thread_id": held_by,
                    "current_generation": held_generation,
                }
            liveness_path, _liveness_reason = _evaluate_owner_liveness(existing_raw)
            if liveness_path == "alive" and not acknowledge_live_owner:
                return {
                    "status": "refused",
                    "lease_path": lease_path,
                    "error_code": "THREAD_LEASE_FORCE_LIVE_OWNER",
                    "reason": (
                        "force release refused: the recorded owner process is verifiably alive; "
                        "pass --acknowledge-live-owner to override"
                    ),
                    "current_owner_thread_id": held_by,
                    "current_generation": held_generation,
                }
            record = _released_tombstone_record(
                existing_raw, released_by_thread_id=owner_thread_id or held_by or "", now=now, forced=True
            )
            write_json_atomic(lease_path, record)
            return {
                "status": "released",
                "lease_path": lease_path,
                "forced": True,
                "previous_owner_thread_id": held_by,
                "generation": held_generation,
            }

        if held_by != owner_thread_id:
            return {
                "status": "noop",
                "lease_path": lease_path,
                "reason": "lease is owned by a different thread id; not releasing",
                "current_owner_thread_id": held_by,
                "current_generation": held_generation,
            }

        identity_proven = _same_owner_identity_confirmed(existing_raw, resolved_starting_pid, require_proof=True)
        if not identity_proven:
            if generation is None:
                return {
                    "status": "noop",
                    "lease_path": lease_path,
                    "reason": (
                        "process identity could not be reconfirmed and no generation was supplied to "
                        "fence with; refusing to release"
                    ),
                    "current_owner_thread_id": held_by,
                    "current_generation": held_generation,
                }
            if held_generation != generation:
                return {
                    "status": "noop",
                    "lease_path": lease_path,
                    "reason": "lease generation does not match; a takeover superseded this owner",
                    "current_owner_thread_id": held_by,
                    "current_generation": held_generation,
                }

        record = _released_tombstone_record(existing_raw, released_by_thread_id=owner_thread_id, now=now)
        write_json_atomic(lease_path, record)
        return {
            "status": "released",
            "lease_path": lease_path,
            "forced": False,
            "owner_thread_id": owner_thread_id,
            "generation": held_generation,
        }


def refresh_thread_lease_heartbeat(
    *,
    state_root: Path,
    agent: str,
    current_thread_id: str,
    generation: int | None = None,
    now: datetime,
    starting_pid: int | None = None,
    min_refresh_interval: timedelta | None = None,
) -> dict[str, Any]:
    """Best-effort heartbeat refresh. A no-op unless we already own the lease.

    This never attempts a takeover — unlike ``claim_thread_lease``, a
    different owner, a stale generation, or an unconfirmed process identity
    is simply left alone. Fenced by ``owner_thread_id`` and, when supplied,
    ``generation``: thread id alone is not enough, because a takeover that
    resumes the SAME thread id under a NEW process (see
    ``_same_owner_identity_confirmed``) bumps generation but keeps the old
    thread id — a late heartbeat call still in flight from the dead
    predecessor process would otherwise pass a thread-id-only check and
    overwrite the successor's recorded process identity with its own stale
    one.

    ``generation`` is now OPTIONAL: the recorded process identity being
    reconfirmed against the calling process (``require_proof=True``) is
    strictly stronger — it re-derives the caller's harness-ancestor pid/start
    time rather than trusting a value the caller merely remembers, so it is
    the sole fence when no generation is supplied. An uncheckable identity is
    never assumed to be continuous here, unlike the explicit same-owner
    resume path in ``claim_thread_lease`` — any mismatch, or any identity
    that cannot be reconfirmed, is a no-op, never a rewrite. When a
    generation IS supplied, it is still enforced as an extra fence (belt and
    braces) on top of the identity check, never read back off the lease file
    itself as a substitute for one.

    This is diagnostic, not a safety mechanism: there is no emergency TTL
    left for a fresh heartbeat to protect against (see ``claim_thread_lease``
    — an uncheckable owner is never taken over on clock age at all now), so
    a no-op here just leaves ``heartbeat_at`` looking a little stale, which
    costs nothing.

    ``min_refresh_interval``, when given, throttles the write: the hot path
    (called from ``PostToolUse``, on every tool call) is a cheap read that
    no-ops — status ``"throttled"`` — unless the existing heartbeat is
    already older than the interval. The ``Stop`` hook fires far less often
    and omits this, refreshing unconditionally every call.
    """
    owner_thread_id = current_thread_id.strip()
    if not owner_thread_id:
        return {"status": "noop", "reason": "no current thread id supplied"}

    resolved_starting_pid = starting_pid if starting_pid is not None else os.getpid()
    lease_path = repo_local_path(state_root, default_thread_lease_path(agent))
    lock_path = lease_path.with_suffix(lease_path.suffix + ".lock")

    with task_family_advisory_lock(lock_path):
        existing_raw, corrupt_error = _read_lease_json(lease_path)
        if existing_raw is None:
            return {
                "status": "noop",
                "lease_path": lease_path,
                "reason": "no lease file present" if corrupt_error is None else f"lease unreadable: {corrupt_error}",
            }
        held_by = existing_raw.get("owner_thread_id")
        if held_by != owner_thread_id:
            return {
                "status": "noop",
                "lease_path": lease_path,
                "reason": "lease is owned by a different thread id; not refreshing",
            }
        held_generation = existing_raw.get("generation")
        if generation is not None and held_generation != generation:
            return {
                "status": "noop",
                "lease_path": lease_path,
                "reason": "lease generation does not match; a takeover superseded this owner",
                "current_generation": held_generation,
            }
        if min_refresh_interval is not None:
            heartbeat_at = parse_iso_datetime(existing_raw.get("heartbeat_at"))
            if heartbeat_at is not None and (now - heartbeat_at) < min_refresh_interval:
                return {
                    "status": "throttled",
                    "lease_path": lease_path,
                    "heartbeat_at": isoformat_z(heartbeat_at),
                }
        if not _same_owner_identity_confirmed(existing_raw, resolved_starting_pid, require_proof=True):
            return {
                "status": "noop",
                "lease_path": lease_path,
                "reason": "recorded process identity could not be reconfirmed; not refreshing",
            }
        return _same_owner_refresh_result(
            lease_path,
            existing_raw,
            agent=agent,
            owner_thread_id=owner_thread_id,
            now=now,
            starting_pid=resolved_starting_pid,
        )


def write_text_atomic(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _retire_unsatisfiable_native_plan(state: dict[str, Any], *, now: datetime) -> bool:
    """Retire a pristine legacy native plan that a non-native harness can never execute.

    Leases prepared before the identity envelope carried an unconditional
    ``native_lifecycle`` block. Deterministic legacy migration assigns the
    ``<harness>-legacy`` slug, which is never native-capable, so a pristine
    ``awaiting_native_create`` block is unsatisfiable: only ``register-created``
    can bind it, and that path requires a native adapter the transition denies.
    Converge the lease to the honest non-native fallback shape (what current
    ``prepare`` emits for such a harness) and keep the retired block as durable
    evidence. Touched plans (bound, failed, or supersession-pending) and
    native-capable transitions are never retired here.
    """
    replacement = state.get("replacement")
    if not isinstance(replacement, dict):
        return False
    native = replacement.get("native_lifecycle")
    if not isinstance(native, dict):
        return False
    transition = replacement.get("title_transition")
    if not isinstance(transition, dict) or transition.get("native_title_supported") is not False:
        return False
    if native.get("status") != "awaiting_native_create" or native.get("replacement_thread_id") is not None:
        return False
    updated_replacement = dict(replacement)
    updated_replacement.pop("native_lifecycle")
    updated_replacement["native_lifecycle_retired"] = {
        **native,
        "status": "retired_non_native_harness",
        "retired_at": isoformat_z(now),
        "reason": (
            "legacy native plan is unsatisfiable on a harness without a native adapter; "
            "converged to the recorded non-native fallback path"
        ),
    }
    state["replacement"] = updated_replacement
    return True


def normalize_identity_state(state: dict[str, Any], *, agent: str, now: datetime) -> tuple[dict[str, Any], bool]:
    """Return a validated identity-aware lease, deterministically backfilling legacy v2 packets."""
    normalized, migrated = task_identity.backfill_legacy_identity(
        state,
        agent=agent,
        repository=task_identity.DEFAULT_REPOSITORY,
        now=isoformat_z(now),
    )
    if migrated:
        replacement = dict(normalized.get("replacement") or {})
        try:
            paths = replacement_packet_paths(
                agent,
                str(replacement["lineage_id"]),
                int(replacement["generation"]),
                str(replacement["rollover_id"]),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"legacy rollover cannot reserve its identity receipt: {exc}") from exc
        replacement.setdefault("identity_receipt_path", paths["identity_receipt_path"])
        normalized["replacement"] = replacement
    retired = _retire_unsatisfiable_native_plan(normalized, now=now)
    return normalized, migrated or retired


def write_rollover_state(
    state_path: Path,
    state_root: Path,
    state: dict[str, Any],
    *,
    already_locked: bool = False,
) -> None:
    """Commit identity receipt and lease, then refresh the recoverable registry projection."""
    replacement = state.get("replacement") or {}
    receipt_value = replacement.get("identity_receipt_path")
    if not isinstance(receipt_value, str) or not receipt_value:
        raise ValueError("rollover identity receipt path is missing")
    receipt_path = repo_local_path(state_root, Path(receipt_value))
    receipt = task_identity.receipt_payload(state)
    write_json_atomic(receipt_path, receipt)
    write_json_atomic(state_path, state)
    task_family_rollover_registry.sync_from_lease(
        state_root,
        state_path,
        state,
        already_locked=already_locked,
    )


def active_thread_id_from_env() -> str | None:
    return (
        os.environ.get("LEARN_UKRAINIAN_SESSION_ID")
        or os.environ.get("CODEX_THREAD_ID")
        or os.environ.get("CODEX_SESSION_ID")
    )


# Run with ``python -I -c CLAUDEX_SUPERVISOR_BOOTSTRAP <package root> <args>``.
# -I keeps the caller's PYTHONPATH and cwd off the import path. An installed
# lu_machinery is used when present; otherwise only lu_machinery is loaded from
# the given root, which never goes on sys.path, so no other name can resolve
# there. The environment, PYTHONPATH included, is passed on unchanged.
CLAUDEX_SUPERVISOR_BOOTSTRAP = (
    "import importlib.util, runpy, sys\n"
    "pkg = sys.argv.pop(1) + '/lu_machinery'\n"
    "if importlib.util.find_spec('lu_machinery') is None:\n"
    "    spec = importlib.util.spec_from_file_location("
    "'lu_machinery', pkg + '/__init__.py', submodule_search_locations=[pkg])\n"
    "    sys.modules['lu_machinery'] = importlib.util.module_from_spec(spec)\n"
    "    spec.loader.exec_module(sys.modules['lu_machinery'])\n"
    "runpy.run_module('lu_machinery.orchestration.claudex_supervisor', "
    "run_name='__main__', alter_sys=True)\n"
)


def request_claudex_rollover(
    *,
    repo_root: Path,
    state_root: Path,
    lineage_id: str,
    replacement: Mapping[str, Any],
) -> dict[str, str] | None:
    """Ask the owning Claudex supervisor to restart after durable prepare.

    Native Claude and Codex sessions have no Claudex run id and therefore keep
    the existing handoff lifecycle. A supervised Claudex session must provide
    the exact launch generation and official SessionStart id; the supervisor
    revalidates all route, process, lease, and native-lifecycle bindings.
    """
    run_id = os.environ.get("LEARN_UKRAINIAN_CLAUDEX_RUN_ID")
    if not run_id:
        return None

    launch_generation_raw = os.environ.get("LEARN_UKRAINIAN_CLAUDEX_LAUNCH_GENERATION")
    session_id = os.environ.get("LEARN_UKRAINIAN_SESSION_ID")
    if not launch_generation_raw or not session_id:
        raise ValueError("supervised Claudex rollover requires launch generation and official session identity")
    try:
        launch_generation = int(launch_generation_raw)
    except ValueError as exc:
        raise ValueError("supervised Claudex launch generation must be an integer") from exc
    if launch_generation < 0:
        raise ValueError("supervised Claudex launch generation must be non-negative")

    rollover_generation = replacement.get("generation")
    rollover_id = replacement.get("rollover_id")
    if not isinstance(rollover_generation, int) or rollover_generation < 1:
        raise ValueError("prepared rollover generation is malformed")
    if not isinstance(rollover_id, str):
        raise ValueError("prepared rollover id is malformed")

    spec = importlib.util.find_spec("lu_machinery")
    origin = getattr(spec, "origin", None) if spec is not None else None
    loaded_root = ""
    if origin and origin != "namespace":
        loaded_root = os.fspath(Path(origin).resolve().parent.parent)
    result = run_command(
        [
            sys.executable,
            "-I",
            "-c",
            CLAUDEX_SUPERVISOR_BOOTSTRAP,
            loaded_root,
            "request-rollover",
            "--state-root",
            os.fspath(state_root),
            "--run-id",
            run_id,
            "--launch-generation",
            str(launch_generation),
            "--session-id",
            session_id,
            "--lineage-id",
            lineage_id,
            "--rollover-generation",
            str(rollover_generation),
            "--rollover-id",
            rollover_id,
        ],
        cwd=repo_root,
    )
    if result.returncode != 0:
        detail = result.stderr or result.stdout or "request command failed"
        raise ValueError(f"Claudex rollover request failed: {detail}")
    try:
        payload = json_depth.loads(result.stdout, max_depth=512)
    except json.JSONDecodeError as exc:
        raise ValueError("Claudex rollover request returned malformed JSON") from exc
    if (
        not isinstance(payload, dict)
        or set(payload) != {"request_id", "run_id", "rollover_id"}
        or payload.get("run_id") != run_id
        or payload.get("rollover_id") != rollover_id
        or not isinstance(payload.get("request_id"), str)
    ):
        raise ValueError("Claudex rollover request returned mismatched identity")
    return {key: str(value) for key, value in payload.items()}


def new_rollover_id() -> str:
    return f"rollover-{uuid.uuid4().hex}"


def migration_error(state: dict[str, Any], state_path: Path, repo_root: Path) -> dict[str, Any]:
    return {
        "error": "schema v1 state requires an explicit migration before it can be used",
        "state_file": rel(state_path, repo_root),
        "hint": "Rerun prepare with --migrate-v1. Legacy pending replacements are discarded and replaced by a fresh v2 rollover.",
    }


def migrate_v1_state(state: dict[str, Any], *, agent: str, lineage_id: str, now: datetime) -> dict[str, Any]:
    """Safely migrate durable active identity while discarding unverifiable v1 replacement state."""
    active_v1 = dict(state.get("active") or {})
    active_thread_id = str(active_v1.get("thread_id") or "").strip()
    if not active_thread_id:
        raise ValueError("schema v1 state has no active thread id; choose a new --lineage-id and prepare afresh")
    return {
        "schema_version": SCHEMA_VERSION,
        "agent": agent,
        "lineage_id": lineage_id,
        "active": {
            "thread_id": active_thread_id,
            "automation_id": active_v1.get("automation_id"),
            "generation": 0,
            "lineage_id": lineage_id,
            "started_at": active_v1.get("started_at") or isoformat_z(now),
            "last_seen_at": active_v1.get("last_seen_at") or isoformat_z(now),
        },
        "cleanup": {
            "old_automation_ready_to_delete": False,
            "reason": "v1 state migrated; every legacy replacement is unverified",
        },
        "migrated_from_v1_at": isoformat_z(now),
    }


def prepare_state(
    state: dict[str, Any],
    *,
    agent: str = DEFAULT_AGENT,
    now: datetime,
    active_thread_id: str | None,
    active_automation_id: str | None,
    context_percent: float | None,
    force_new_replacement: bool,
    epic_title: str | None = None,
    goal: str | None = None,
    phase: str | None = None,
    next_phase: str | None = None,
    repository: str = task_identity.DEFAULT_REPOSITORY,
    stream_epic: int | None = None,
    stream_epic_url: str | None = None,
    github_issue_number: int | None = None,
    github_issue_url: str | None = None,
    semantic_title: str | None = None,
    task_family: str = "thread-rollover",
    role: str | None = None,
    terminal_goal: str | None = None,
    harness: str | None = None,
) -> dict[str, Any]:
    if state.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("schema v2 state is required; migrate v1 explicitly before preparing")
    if not active_thread_id:
        raise ValueError(
            "--active-thread-id (or LEARN_UKRAINIAN_SESSION_ID/CODEX_THREAD_ID) is required for a v2 rollover"
        )

    prepared = dict(state)
    prepared["schema_version"] = SCHEMA_VERSION
    prepared["agent"] = agent

    active = dict(prepared.get("active") or {})
    requested_thread_id = active_thread_id.strip()
    lineage_id = str(prepared.get("lineage_id") or lineage_id_for(agent, requested_thread_id))
    if (
        active.get("thread_id")
        and active["thread_id"] != requested_thread_id
        and (prepared.get("replacement") or {}).get("status") != "started"
    ):
        raise ValueError("--active-thread-id does not match the active thread recorded for this lineage")
    if not active:
        active = {
            "thread_id": requested_thread_id,
            "generation": 0,
            "lineage_id": lineage_id,
            "started_at": isoformat_z(now),
        }
    active.setdefault("generation", 0)
    active["lineage_id"] = lineage_id
    if active_automation_id:
        active["automation_id"] = active_automation_id
    active["last_seen_at"] = isoformat_z(now)
    prepared["active"] = active
    prepared["lineage_id"] = lineage_id

    replacement = dict(prepared.get("replacement") or {})
    if replacement.get("status") in {"pending_start", "resumed"} and not force_new_replacement:
        raise ValueError(
            f"pending rollover {replacement.get('rollover_id', 'unknown')} already exists; "
            "use --force-new-replacement to supersede it explicitly"
        )
    if replacement.get("status") == "started":
        active = {
            "thread_id": replacement["thread_id"],
            "automation_id": replacement.get("automation_id"),
            "generation": replacement["generation"],
            "lineage_id": lineage_id,
            "started_at": replacement.get("confirmed_at", isoformat_z(now)),
            "last_seen_at": isoformat_z(now),
        }
        if requested_thread_id != active["thread_id"]:
            raise ValueError("--active-thread-id must be the last confirmed replacement thread")
        prepared["active"] = active

    generation = int((prepared["active"] or {}).get("generation", 0)) + 1
    rollover_id = new_rollover_id()
    packet_paths = replacement_packet_paths(agent, lineage_id, generation, rollover_id)
    if (epic_title is None) != (phase is None) or (next_phase is not None and (epic_title is None or phase is None)):
        raise ValueError("legacy epic-title, phase, and optional next-phase metadata must be supplied together")
    if semantic_title is not None:
        semantic = semantic_title
        identity_source = "explicit"
        legacy_fallback = False
    elif goal:
        semantic = goal
        identity_source = "legacy-prepare-goal"
        legacy_fallback = True
    elif epic_title and phase:
        semantic = f"{phase} {epic_title}"
        identity_source = "legacy-prepare-metadata"
        legacy_fallback = True
    else:
        semantic = "Recover predecessor task context"
        identity_source = "legacy-prepare-deterministic-fallback"
        legacy_fallback = True
    resolved_harness = harness or task_identity.default_harness(agent)
    identity = task_identity.build_identity(
        repository=repository,
        stream_epic=stream_epic,
        stream_epic_url=stream_epic_url,
        github_issue_number=github_issue_number,
        github_issue_url=github_issue_url,
        semantic_title=semantic,
        task_family=task_family,
        role=role or agent,
        predecessor_task_id=requested_thread_id,
        replacement_task_id=None,
        lineage_id=lineage_id,
        generation=generation,
        terminal_goal=terminal_goal or task_identity.LEGACY_TERMINAL_GOAL,
        migration_source=identity_source,
        legacy_fallback=legacy_fallback,
    )
    intended_title = identity["visible_title"]
    title_source = identity["migration"]["source"]
    title_transition = task_identity.new_title_transition(
        harness=resolved_harness,
        visible_title_value=intended_title,
        prepared_at=isoformat_z(now),
    )
    native_lifecycle: dict[str, Any] | None = None
    if title_transition["native_title_supported"]:
        family_id, operation_id = task_family_rollover.transition_identity(
            lineage_id=lineage_id,
            generation=generation,
            rollover_id=rollover_id,
        )
        native_lifecycle = {
            "family_id": family_id,
            "operation_id": operation_id,
            "source_thread_id": requested_thread_id,
            "replacement_thread_id": None,
            "status": "awaiting_native_create",
        }
    replacement = {
        "rollover_id": rollover_id,
        "lineage_id": lineage_id,
        "generation": generation,
        "status": "pending_start",
        "prepared_at": isoformat_z(now),
        "thread_id": None,
        "display": {
            "epic_title": epic_title,
            "goal": goal,
            "phase": phase,
            "next_phase": next_phase,
            "title": intended_title,
            "title_source": title_source,
        },
        "identity": identity,
        "title_transition": title_transition,
        **packet_paths,
    }
    if native_lifecycle is not None:
        replacement["native_lifecycle"] = native_lifecycle
    prepared["replacement"] = replacement
    prepared["rollover_id"] = rollover_id

    cleanup = dict(prepared.get("cleanup") or {})
    cleanup["old_automation_ready_to_delete"] = False
    cleanup["reason"] = "replacement thread has not been explicitly confirmed"
    prepared["cleanup"] = cleanup

    prepared["last_handoff"] = {
        "prepared_at": isoformat_z(now),
        "context_percent": context_percent,
    }
    return prepared


def validate_live_lease(
    state: dict[str, Any], *, agent: str, state_path: Path
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate a detectable v2 lease without accepting partial or relocated state."""
    if state.get("state_error"):
        return None, str(state["state_error"])
    if state.get("schema_version") != SCHEMA_VERSION:
        return None, f"schema_version must be {SCHEMA_VERSION}"
    if state.get("agent") != agent:
        return None, f"lease agent {state.get('agent')!r} does not match requested agent {agent!r}"
    lineage_id = state.get("lineage_id")
    if (
        not isinstance(lineage_id, str)
        or not lineage_id.startswith("lineage-")
        or not LINEAGE_ID_RE.fullmatch(lineage_id)
    ):
        return None, "lease lineage_id is malformed"
    if state_path.parent.name != lineage_id:
        return None, "lease lineage_id does not match its canonical directory"
    active = state.get("active")
    if (
        not isinstance(active, dict)
        or active.get("lineage_id") != lineage_id
        or not isinstance(active.get("thread_id"), str)
        or not active["thread_id"].strip()
    ):
        return None, "lease active identity is malformed or mismatched"
    try:
        normalized_state, _ = normalize_identity_state(state, agent=agent, now=utc_now())
    except ValueError as exc:
        return None, f"task identity migration failed: {exc}"
    replacement = normalized_state.get("replacement")
    if not isinstance(replacement, dict):
        return None, "lease replacement is missing or malformed"
    if replacement.get("lineage_id") != lineage_id:
        return None, "replacement lineage_id does not match lease lineage_id"
    rollover_id = replacement.get("rollover_id")
    if not isinstance(rollover_id, str):
        return None, "replacement rollover_id is missing"
    try:
        normalize_rollover_id(rollover_id)
    except ValueError as exc:
        return None, str(exc)
    generation = replacement.get("generation")
    if not isinstance(generation, int) or generation < 1:
        return None, "replacement generation is malformed"
    if state.get("rollover_id") != rollover_id:
        return None, "lease rollover_id does not match replacement rollover_id"
    if replacement.get("status") not in {"pending_start", "resumed", "started"}:
        return None, "replacement status is malformed"
    if replacement.get("status") == "resumed" and (
        not isinstance(replacement.get("resumed_thread_id"), str) or not replacement["resumed_thread_id"].strip()
    ):
        return None, "resumed replacement has no valid replacement thread identity"
    if replacement.get("status") in {"pending_start", "resumed"}:
        binding_error = source_checkout_binding_error(replacement)
        if binding_error:
            return None, binding_error
        try:
            identity = task_identity.validate_identity(replacement.get("identity") or {})
            title_transition = task_identity.validate_title_transition(
                replacement.get("title_transition") or {}, identity
            )
        except ValueError as exc:
            return None, f"replacement task identity is malformed: {exc}"
        display = replacement.get("display")
        if (
            not isinstance(display, dict)
            or display.get("title") != identity["visible_title"]
            or display.get("title_source") != identity["migration"]["source"]
            or identity["predecessor_task_id"] != active["thread_id"]
            or identity["lineage_id"] != lineage_id
            or identity["generation"] != generation
        ):
            return None, "replacement display or task identity does not match the exact lease"
        native = replacement.get("native_lifecycle")
        if title_transition["native_title_supported"]:
            expected_family_id, expected_operation_id = task_family_rollover.transition_identity(
                lineage_id=lineage_id,
                generation=generation,
                rollover_id=rollover_id,
            )
            if (
                not isinstance(native, dict)
                or native.get("family_id") != expected_family_id
                or native.get("operation_id") != expected_operation_id
                or native.get("source_thread_id") != active["thread_id"]
            ):
                return None, "replacement native lifecycle identity is missing, forged, or malformed"
        expected_paths = replacement_packet_paths(agent, lineage_id, generation, rollover_id)
        for key, expected in expected_paths.items():
            if replacement.get(key) != expected:
                return None, f"replacement {key} is missing, forged, or not the reserved packet path"
    return replacement, None


def confirm_started(
    state: dict[str, Any],
    *,
    new_thread_id: str,
    new_automation_id: str | None,
    confirmed_by: str,
    now: datetime,
) -> dict[str, Any]:
    if not new_thread_id.strip():
        raise ValueError("--new-thread-id is required")
    if state.get("schema_version") != SCHEMA_VERSION or not state.get("replacement"):
        raise ValueError("no pending replacement exists; run prepare first")

    confirmed = dict(state)
    replacement = dict(confirmed["replacement"])
    active = confirmed.get("active")
    if not isinstance(active, dict) or not isinstance(active.get("thread_id"), str) or not active["thread_id"].strip():
        raise ValueError("confirmed rollover has no exact predecessor thread identity")
    status = replacement.get("status")
    if status not in {"resumed", "started"}:
        raise ValueError("replacement must be resumed through the rollover packet before confirmation")
    if status == "started":
        if replacement.get("thread_id") != new_thread_id.strip():
            raise ValueError("--new-thread-id does not match the already confirmed replacement")
    else:
        if replacement.get("resumed_thread_id") != new_thread_id.strip():
            raise ValueError("--new-thread-id does not match the thread that resumed this rollover")
        native = replacement.get("native_lifecycle")
        if isinstance(native, dict) and native.get("replacement_thread_id") != new_thread_id.strip():
            raise ValueError("--new-thread-id does not match the exact native-created replacement")
    identity = task_identity.validate_identity(replacement.get("identity") or {})
    transition = task_identity.validate_title_transition(replacement.get("title_transition") or {}, identity)
    task_identity.assert_title_ready(
        identity,
        transition,
        replacement_task_id=new_thread_id.strip(),
    )
    if status == "started":
        cleanup = confirmed.get("cleanup") or {}
        if (
            identity["lifecycle_state"] != "confirmed"
            or cleanup.get("old_automation_ready_to_delete") is not True
        ):
            raise ValueError("existing confirmation is incomplete or inconsistent")
        return state
    native = replacement.get("native_lifecycle")
    replacement["status"] = "started"
    replacement["thread_id"] = new_thread_id.strip()
    replacement["confirmed_at"] = isoformat_z(now)
    if new_automation_id:
        replacement["automation_id"] = new_automation_id
    replacement["identity"] = task_identity.mark_confirmed(
        identity,
        transition,
        replacement_task_id=new_thread_id.strip(),
    )
    if isinstance(native, dict):
        native = dict(native)
        native["status"] = "confirmed_started"
        native["confirmed_at"] = isoformat_z(now)
        replacement["native_lifecycle"] = native
    confirmed["replacement"] = replacement

    cleanup = dict(confirmed.get("cleanup") or {})
    cleanup["old_automation_ready_to_delete"] = True
    cleanup["confirmed_by"] = confirmed_by
    cleanup["confirmed_at"] = isoformat_z(now)
    cleanup["reason"] = "replacement thread start confirmed by operator command"
    confirmed["cleanup"] = cleanup
    confirmed["updated_at"] = isoformat_z(now)
    return confirmed


def resume_state(
    state: dict[str, Any], *, rollover_id: str, replacement_thread_id: str, now: datetime
) -> dict[str, Any]:
    """Bind exactly one new thread to a prepared local packet, without provider history."""
    if state.get("schema_version") != SCHEMA_VERSION:
        raise ValueError("schema v2 state is required; run prepare with --migrate-v1 first")
    replacement = dict(state.get("replacement") or {})
    if replacement.get("status") not in {"pending_start", "resumed"}:
        raise ValueError("no pending rollover is available to resume")
    if replacement.get("rollover_id") != rollover_id:
        raise ValueError("--rollover-id does not match the pending rollover")
    thread_id = replacement_thread_id.strip()
    if not thread_id:
        raise ValueError("--replacement-thread-id is required")
    native = replacement.get("native_lifecycle")
    if isinstance(native, dict):
        bound_thread_id = native.get("replacement_thread_id")
        if not isinstance(bound_thread_id, str) or not bound_thread_id.strip():
            raise ValueError("native-created replacement must be registered before resume")
        if bound_thread_id != thread_id:
            raise ValueError("--replacement-thread-id does not match the exact native-created replacement")
    identity = task_identity.validate_identity(replacement.get("identity") or {})
    transition = task_identity.validate_title_transition(replacement.get("title_transition") or {}, identity)
    task_identity.assert_title_ready(identity, transition, replacement_task_id=thread_id)
    existing = replacement.get("resumed_thread_id")
    if existing and existing != thread_id:
        raise ValueError("pending rollover is already bound to a different replacement thread")
    if existing == thread_id and identity["lifecycle_state"] == "resumed":
        return state
    replacement["status"] = "resumed"
    replacement["resumed_thread_id"] = thread_id
    replacement.setdefault("resumed_at", isoformat_z(now))
    replacement["identity"] = task_identity.mark_resumed(
        identity,
        transition,
        replacement_task_id=thread_id,
    )
    if isinstance(native, dict):
        native = dict(native)
        native["status"] = "resumed"
        native["resumed_at"] = replacement["resumed_at"]
        replacement["native_lifecycle"] = native
    resumed = dict(state)
    resumed["replacement"] = replacement
    resumed["updated_at"] = isoformat_z(now)
    return resumed


def format_table(rows: list[list[str]], headers: list[str]) -> str:
    if not rows:
        return "_None._"
    widths = [len(header) for header in headers]
    for row in rows:
        for idx, value in enumerate(row):
            widths[idx] = max(widths[idx], len(value))
    header_line = "| " + " | ".join(header.ljust(widths[idx]) for idx, header in enumerate(headers)) + " |"
    sep_line = "| " + " | ".join("-" * widths[idx] for idx in range(len(headers))) + " |"
    row_lines = ["| " + " | ".join(value.ljust(widths[idx]) for idx, value in enumerate(row)) + " |" for row in rows]
    return "\n".join([header_line, sep_line, *row_lines])


def context_line(
    context_percent: float | None,
    threshold: float,
    window: int = 0,
    profile_id: str = "unknown",
    provenance: str = "default",
) -> str:
    if context_percent is None:
        return "Context percent was not supplied; use --context-percent from a statusline or manual estimate."
    state = "ROLL OVER NOW" if context_percent >= threshold else "below rollover threshold"
    if window > 0:
        abs_point = int(threshold * window / 100.0)
        abs_used = int(context_percent * window / 100.0)
        return (
            f"Context estimate: {context_percent:.1f}% ({state}; threshold {threshold:.1f}%). "
            f"Observed/estimated used: {abs_used}/{window} tokens (Warning at: {abs_point} tokens). "
            f"Policy profile: {profile_id} (Provenance: {provenance})."
        )
    else:
        return (
            f"Context estimate: {context_percent:.1f}% ({state}; threshold {threshold:.1f}%). "
            f"Policy profile: {profile_id} (No assumed denominator; Provenance: {provenance})."
        )


def first_turn_checklist_lines(
    *,
    repo_root: str,
    thread_handoff_text: str,
    role_handoff_text: str,
) -> list[str]:
    return [
        "First-turn checklist:",
        f"1. `cd {repo_root}`",
        "2. `git status --short --branch`",
        f"3. Read `{thread_handoff_text}` and `{role_handoff_text}`.",
        "4. Check `/api/orient?fresh=true` from the local monitor.",
        f"5. If `/api/orient` returns an `issues_error` or the GitHub issue subsection times out, run `.venv/bin/python -m {_PACKAGE}.issue_stream_audit --json`.",
        "6. `gh pr list --state open --json number,title,headRefName,mergeStateStatus,statusCheckRollup,url,updatedAt,isDraft,reviewDecision --limit 20`",
        "7. `git worktree list` and verify the active worktree is the one you intend to edit.",
    ]


def resolve_handoff_policy(context_threshold: float) -> tuple[float, int, str, str]:
    """Resolve the session record's actual capacity and rollover policy.

    Official statusline observations win over the declared launcher profile. A
    missing or untrusted route has no denominator; it must never inherit 1M.
    """
    from lu_machinery.lib.context_profiles import resolve_profile
    from lu_machinery.lib.session_record import read_record

    session_id = (
        os.environ.get("LEARN_UKRAINIAN_SESSION_ID")
        or os.environ.get("CODEX_SESSION_ID")
        or os.environ.get("CODEX_THREAD_ID")
    )
    record = read_record(session_id) if session_id else None

    if record is not None:
        window_raw = record.get("actual_context_window_tokens")
        window = window_raw if isinstance(window_raw, int) and window_raw > 0 else 0
        active_profile_id = str(record.get("effective_profile_id") or "fallback")
        percentages = record.get("rollover_warning_percentages")
        provenance = str(record.get("actual_context_window_provenance") or "unavailable")
    else:
        requested_profile_id = os.environ.get("LEARN_UKRAINIAN_REQUESTED_PROFILE_ID") or os.environ.get(
            "LEARN_UKRAINIAN_PROFILE_ID"
        )
        observed_model_id = os.environ.get("LEARN_UKRAINIAN_OBSERVED_MODEL_ID") or os.environ.get(
            "LEARN_UKRAINIAN_MAIN_MODEL_ID"
        )
        profile = resolve_profile(requested_profile_id, observed_model_id)
        trusted_window = profile.get("main_context_window_tokens")
        window = (
            trusted_window if profile.get("trusted") and isinstance(trusted_window, int) and trusted_window > 0 else 0
        )
        active_profile_id = str(profile.get("profile_id") or "fallback")
        percentages = profile.get("rollover_warning_percentages")
        provenance = "declared-profile" if window > 0 else "unavailable"

    valid_percentages = (
        percentages
        if isinstance(percentages, list)
        and len(percentages) == 3
        and all(isinstance(value, int | float) for value in percentages)
        else [75.0, 85.0, 90.0]
    )
    derived_threshold = float(valid_percentages[1])
    active_threshold = derived_threshold if context_threshold == DEFAULT_CONTEXT_THRESHOLD else context_threshold
    return active_threshold, window, active_profile_id, provenance


def render_bootstrap_prompt(
    snapshot: dict[str, Any],
    state: dict[str, Any],
    *,
    agent: str = DEFAULT_AGENT,
    router_path: Path = DEFAULT_ROUTER_PATH,
    handoff_path: Path | None = None,
    role_handoff_path: Path | None = None,
    state_root: Path | None = None,
    context_threshold: float,
) -> str:
    active_thresh, window, active_profile, provenance = resolve_handoff_policy(context_threshold)
    git = snapshot["git"]
    active = state.get("active") or {}
    replacement = state.get("replacement") or {}
    display = replacement.get("display") or {}
    identity = replacement.get("identity") or {}
    title_transition = replacement.get("title_transition") or {}
    prompt_path = replacement.get("bootstrap_prompt_path") or "unknown"
    handoff_path = handoff_path or Path(replacement.get("handoff_path") or "unknown")
    role_handoff_path = role_handoff_path or default_handoff_path(agent)
    handoff_text = role_handoff_path.as_posix()
    thread_handoff_text = handoff_path.as_posix()
    active_generation = active.get("generation") or "unknown"
    replacement_generation = replacement.get("generation") or "unknown"
    rollover_id = replacement.get("rollover_id") or "unknown"
    context_percent = (state.get("last_handoff") or {}).get("context_percent")
    agent_label = "Codex orchestrator" if agent == "orchestrator" else agent
    if title_transition.get("native_title_supported"):
        title_rules = [
            "- The predecessor app task must create and register this exact replacement, mutate its exact native title, record the acknowledgement, and reconcile an exact readback before resume.",
            "- A successful title acknowledgement without exact readback is not reconciled and must fail closed.",
        ]
    else:
        title_rules = [
            "- This harness has no native title mutation adapter. Bind the exact replacement with `bind-replacement` before resume.",
            "- Preserve the visible title in the dispatch record, brief, ledger, inbox, monitor API, and final receipt; never claim a native rename.",
        ]
    return (
        "\n".join(
            [
                f"Work locally in {git.get('repo_root')}.",
                "",
                f"You are the replacement {agent_label} thread.",
                f"Task title: {identity.get('visible_title', display.get('title', 'unknown'))}",
                f"Repository: {identity.get('repository', 'unknown')}",
                f"Stream epic: {identity.get('stream_epic_url') or identity.get('stream_epic') or 'not-recorded'}",
                f"GitHub issue: {identity.get('github_issue_url') or identity.get('github_issue_number') or 'not-applicable'}",
                f"Task family / role: {identity.get('task_family', 'unknown')} / {identity.get('role', 'unknown')}",
                f"Terminal goal: {identity.get('terminal_goal', 'unknown')}",
                f"Replacement generation: {replacement_generation}",
                f"Rollover id: {rollover_id}",
                f"Previous active generation: {active_generation}",
                f"Role handoff: {handoff_text}",
                f"Thread handoff: {thread_handoff_text}",
                "",
                "Read first:",
                f"- {thread_handoff_text}",
                f"- {handoff_text}",
                "- AGENTS.md",
                "- docs/best-practices/agent-cooperation.md",
                "- docs/best-practices/codex-thread-handoff.md",
                "",
                "Rules:",
                "- Continue from the durable packet exactly; do not fork, continue, or resume provider conversation history.",
                "- For a launcher-bound lane, handoff content is its DB note (`lu-driver-state render --lane <lane>`, then `lu-driver-state show <its ID>`), not the packet or role handoff files above.",
                f"- Keep the invoking checkout clean at prepared HEAD {replacement.get('source_checkout', {}).get('full_head', 'unknown')} through resume and confirmation (clean fast-forward advances are tolerated).",
                "- Keep the main checkout read-only; thread rollover state belongs in gitignored .agent/ files.",
                "- Use dispatch worktrees for implementation work: .worktrees/dispatch/<agent>/<task>/.",
                "- Do not edit generated status/audit/review artifacts, linter configs, or .python-version.",
                "- Do not write docs/session-state/current.md for thread rollover.",
                "- Do not delete or migrate the old heartbeat automation until the confirm-started command below has succeeded.",
                "- Do not archive the predecessor unless the exact post-confirmation native action is authorized with idle and unpinned app evidence.",
                *title_rules,
                "",
                *first_turn_checklist_lines(
                    repo_root=str(git.get("repo_root")),
                    thread_handoff_text=thread_handoff_text,
                    role_handoff_text=handoff_text,
                ),
                "",
                "Local monitor follow-up:",
                "```bash",
                "curl -sS http://127.0.0.1:8765/api/delegate/active",
                "curl -sS http://127.0.0.1:8765/api/worktrees",
                f".venv/bin/python -m {_MACHINERY}.fleet_comms deliveries receive --recipient <your-slot> --worker-id <your-slot>",
                "```",
                "",
                "Use the compact capsule command card emitted by `detect --format session-start` for this packet.",
                "Read the handoff, run `bootstrap-replacement` to bind and resume, then `confirm-replacement` to confirm the exact replacement.",
                "",
                "After confirmation, read the exact predecessor through the native app. Run `native-action --action archive` with its authoritative status and pin facts. If either fact is absent, use `unknown`; the durable receipt must block and preserve the predecessor. Only an actionable response authorizes `set_thread_archived` for the returned exact UUID, followed by `record-native-result` and `reconcile-native`.",
                "",
                "Only after that command reports old_automation_ready_to_delete=true may the old heartbeat automation be deleted or paused.",
                "",
                "Durable packet identity:",
                f"- Branch at preparation: {git.get('branch')} @ {git.get('head')}",
                f"- {context_line(float(context_percent) if context_percent is not None else None, active_thresh, window, active_profile, provenance)}",
                f"- Bootstrap prompt source: {prompt_path}",
            ]
        )
        + "\n"
    )


def render_current_markdown(
    snapshot: dict[str, Any],
    state: dict[str, Any],
    *,
    agent: str = DEFAULT_AGENT,
    role_handoff_path: Path | None = None,
    state_root: Path | None = None,
    context_threshold: float,
) -> str:
    git = snapshot["git"]
    active = state.get("active") or {}
    replacement = state.get("replacement") or {}
    identity = replacement.get("identity") or {}
    title_transition = replacement.get("title_transition") or {}
    cleanup = state.get("cleanup") or {}
    prompt_path = replacement.get("bootstrap_prompt_path") or "unknown"
    thread_handoff_text = replacement.get("handoff_path") or "unknown"
    role_handoff = (role_handoff_path or default_handoff_path(agent)).as_posix()
    title_agent = "Orchestrator" if agent == "orchestrator" else agent.title()

    lines = [
        f"# Current - {title_agent} thread handoff ({snapshot['generated_at']})",
        "",
        f"> Generated by `.venv/bin/python -m {_PACKAGE}.thread_handoff prepare`.",
        "> This is a rollover handoff, not proof that the replacement thread started.",
        f"> Agent: `{agent}`.",
        "",
        "## Thread Lease",
        "",
        f"- Active generation: `{active.get('generation', 'unknown')}`",
        f"- Active thread id: `{active.get('thread_id', 'unknown')}`",
        f"- Active automation id: `{active.get('automation_id', 'unknown')}`",
        f"- Replacement generation: `{replacement.get('generation', 'unknown')}`",
        f"- Rollover id: `{replacement.get('rollover_id', 'unknown')}`",
        f"- Lineage id: `{replacement.get('lineage_id', state.get('lineage_id', 'unknown'))}`",
        f"- Replacement runtime path: `{replacement.get('runtime_path', 'unknown')}`",
        f"- Replacement status: `{replacement.get('status', 'unknown')}`",
        f"- Replacement thread id: `{replacement.get('thread_id') or 'not-confirmed'}`",
        f"- Source checkout HEAD: `{replacement.get('source_checkout', {}).get('full_head', 'unknown')}`",
        f"- Old automation ready to delete: `{cleanup.get('old_automation_ready_to_delete', False)}`",
        f"- Bootstrap prompt: `{prompt_path}`",
        f"- Durable role handoff: `{role_handoff}`",
        "",
        "## Task Identity",
        "",
        f"- Visible title: `{identity.get('visible_title', 'unknown')}`",
        f"- Semantic title: `{identity.get('semantic_title', 'unknown')}`",
        f"- Repository: `{identity.get('repository', 'unknown')}`",
        f"- Stream epic: `{identity.get('stream_epic_url') or identity.get('stream_epic') or 'not-recorded'}`",
        f"- GitHub issue: `{identity.get('github_issue_url') or identity.get('github_issue_number') or 'not-applicable'}`",
        f"- Task family / role: `{identity.get('task_family', 'unknown')}` / `{identity.get('role', 'unknown')}`",
        f"- Predecessor / replacement: `{identity.get('predecessor_task_id', 'unknown')}` / `{identity.get('replacement_task_id') or 'not-bound'}`",
        f"- Terminal goal: `{identity.get('terminal_goal', 'unknown')}`",
        f"- Identity lifecycle: `{identity.get('lifecycle_state', 'unknown')}`",
        f"- Title adapter: `{title_transition.get('harness', 'unknown')}` (`{title_transition.get('state', 'unknown')}`)",
        f"- Native title mutation supported: `{title_transition.get('native_title_supported', False)}`",
        "",
        "## First-Turn Checklist",
        "",
        *first_turn_checklist_lines(
            repo_root=str(git.get("repo_root")),
            thread_handoff_text=thread_handoff_text,
            role_handoff_text=role_handoff,
        ),
        "",
        "## Rollover Command Capsule",
        "",
        "Use `detect --format session-start` for the sole compact execution card. It contains `bootstrap-replacement` and `confirm-replacement`; do not reconstruct the individual proof commands.",
        "",
        "Do not delete the old heartbeat automation before this confirmation.",
        "",
    ]
    return "\n".join(lines)


def render_router_markdown(
    *,
    generated_at: str,
    default_agent: str,
    agents: list[str],
) -> str:
    default_handoff = default_handoff_path(default_agent).as_posix()
    lines = [
        "# Current Session Router",
        "",
        f"Latest-Brief: {default_handoff}",
        "",
        "Agent-Handoff:",
    ]
    for agent in agents:
        lines.append(f"- {agent}: {default_handoff_path(agent).as_posix()}")
    lines.extend(
        [
            "",
            f"Default-Agent: {default_agent}",
            f"Generated-At: {generated_at}",
            "",
            "This file is a small compatibility router. Durable role state lives in",
            "the mapped Agent-Handoff files. Thread rollover packets live under",
            "`.agent/<agent>-thread-handoff.md` unless explicitly overridden.",
            "",
        ]
    )
    return "\n".join(lines)


def inspect_codex_home(codex_home: Path) -> dict[str, Any]:
    result: dict[str, Any] = {
        "codex_home": str(codex_home),
        "exists": codex_home.exists(),
        "session_index": str(codex_home / "session_index.jsonl"),
        "automations_dir": str(codex_home / "automations"),
    }
    automations_dir = codex_home / "automations"
    if automations_dir.exists():
        result["automation_toml_files"] = [str(path) for path in sorted(automations_dir.glob("**/automation.toml"))]
    else:
        result["automation_toml_files"] = []

    state_dbs = sorted(codex_home.glob("state_*.sqlite"), key=lambda p: p.stat().st_mtime, reverse=True)
    result["state_databases"] = [str(path) for path in state_dbs[:3]]
    if state_dbs:
        db_path = state_dbs[0]
        try:
            with closing(sqlite3.connect(db_path)) as conn:
                tables = [
                    row[0] for row in conn.execute("select name from sqlite_master where type='table' order by name")
                ]
                result["latest_state_db"] = str(db_path)
                result["tables"] = tables
                if "threads" in tables:
                    result["thread_count"] = conn.execute("select count(*) from threads").fetchone()[0]
                    result["recent_threads"] = [
                        {"id": row[0], "title": row[1], "cwd": row[2], "archived": bool(row[3])}
                        for row in conn.execute(
                            "select id, title, cwd, archived from threads order by updated_at desc limit 5"
                        )
                    ]
        except sqlite3.Error as exc:
            result["sqlite_error"] = f"{type(exc).__name__}: {exc}"

    result["history_resume_used"] = False
    return result


def check_state(
    state: dict[str, Any],
    *,
    now: datetime,
    stale_after: timedelta,
    context_percent: float | None,
    context_threshold: float,
) -> tuple[list[str], list[str]]:
    warnings: list[str] = []
    facts: list[str] = []
    active = state.get("active") or {}
    replacement = state.get("replacement") or {}
    cleanup = state.get("cleanup") or {}

    if state.get("state_error"):
        warnings.append(str(state["state_error"]))

    facts.append(f"active_generation={active.get('generation', 'unknown')}")
    facts.append(f"lineage_id={state.get('lineage_id', 'unknown')}")
    facts.append(f"rollover_id={replacement.get('rollover_id', 'none')}")
    facts.append(f"replacement_status={replacement.get('status', 'none')}")
    identity = replacement.get("identity") or {}
    title_transition = replacement.get("title_transition") or {}
    facts.append(f"visible_title={identity.get('visible_title', 'legacy-unmigrated')}")
    facts.append(f"github_issue_number={identity.get('github_issue_number', 'none')}")
    facts.append(f"identity_lifecycle={identity.get('lifecycle_state', 'legacy-unmigrated')}")
    facts.append(f"title_confirmation_state={title_transition.get('state', 'legacy-unmigrated')}")
    facts.append(f"old_automation_ready_to_delete={cleanup.get('old_automation_ready_to_delete', False)}")

    active_seen = parse_iso_datetime(active.get("last_seen_at") or active.get("started_at"))
    if active_seen and now - active_seen > stale_after:
        warnings.append(f"active generation last seen {now - active_seen} ago")

    prepared_at = parse_iso_datetime(replacement.get("prepared_at"))
    if replacement.get("status") == "pending_start":
        warnings.append("replacement thread is pending_start; old automation must stay active")
        if prepared_at and now - prepared_at > stale_after:
            warnings.append(f"replacement has been pending for {now - prepared_at}")

    if cleanup.get("old_automation_ready_to_delete") and not replacement.get("thread_id"):
        warnings.append("cleanup says ready, but replacement thread_id is missing")

    active_thresh, _, _, _ = resolve_handoff_policy(context_threshold)
    if context_percent is not None and context_percent >= active_thresh:
        warnings.append(f"context estimate {context_percent:.1f}% is at/above threshold {active_thresh:.1f}%")

    return facts, warnings


def _rollover_mutation_lock_path(args: argparse.Namespace) -> Path | None:
    """Resolve one lineage lock without replacing command-specific errors."""
    try:
        roots = _resolve_cto_roots if getattr(args, "cto_target", None) else resolve_roots
        _, state_root = roots(args.repo_root)
        agent = normalize_agent_name(args.agent)
        if getattr(args, "lineage_id", None):
            return state_root / default_state_path(agent, args.lineage_id).parent / ".native-intent.lock"
        if getattr(args, "state_file", None):
            state_path = resolve_state_path(
                repo_root=state_root,
                state_root=state_root,
                supplied_state_file=args.state_file,
                default_path=None,
            )
            return state_path.parent / ".native-intent.lock"
        active_thread_id = getattr(args, "active_thread_id", None) or active_thread_id_from_env()
        if active_thread_id:
            lineage_id = lineage_id_for(agent, active_thread_id)
            return state_root / default_state_path(agent, lineage_id).parent / ".native-intent.lock"
    except ValueError:
        return None
    return None


def cmd_prepare(args: argparse.Namespace) -> int:
    lock_path = _rollover_mutation_lock_path(args)
    if lock_path is None:
        return _cmd_prepare_locked(args)
    is_cto = bool(
        getattr(args, "cto_target", None)
        or getattr(args, "cto_note", None)
        or os.environ.get("SESSION_SEAT") == "cto"
    )
    if is_cto:
        try:
            _, state_root = _resolve_cto_roots(args.repo_root)
        except ValueError as exc:
            return _cto_refusal(exc)
        with (
            task_family_advisory_lock(state_root / ".agent" / "thread-rollovers" / ".cto-rollover.lock"),
            task_family_advisory_lock(lock_path),
        ):
            return _cmd_prepare_locked(args)
    with task_family_advisory_lock(lock_path):
        return _cmd_prepare_locked(args)


def _cmd_prepare_locked(args: argparse.Namespace) -> int:
    try:
        roots = _resolve_cto_roots if getattr(args, "cto_target", None) else resolve_roots
        repo_root, state_root = roots(args.repo_root)
    except ValueError as exc:
        if getattr(args, "cto_target", None):
            return _cto_refusal(exc)
        print(json.dumps({"error": str(exc)}, indent=2))
        return 2
    now = utc_now()
    agent = normalize_agent_name(args.agent)
    active_thread_id = args.active_thread_id or active_thread_id_from_env()
    if not active_thread_id:
        print(
            json.dumps(
                {
                    "error": "--active-thread-id (or LEARN_UKRAINIAN_SESSION_ID/CODEX_THREAD_ID) is required for a v2 rollover",
                    "agent": agent,
                },
                indent=2,
            )
        )
        return 2
    lineage_id = args.lineage_id or lineage_id_for(agent, active_thread_id)
    role_handoff_file = default_handoff_path(agent)
    router_file = args.current_file or DEFAULT_ROUTER_PATH
    try:
        state_path = resolve_state_path(
            repo_root=repo_root,
            state_root=state_root,
            supplied_state_file=args.state_file,
            default_path=default_state_path(agent, lineage_id) if lineage_id else None,
        )
        router_path = repo_local_path(repo_root, router_file)
    except ValueError as exc:
        print(json.dumps({"error": str(exc), "agent": agent}, indent=2))
        return 2
    role_handoff_path = repo_root / role_handoff_file

    if args.write_current and not args.allow_git_router:
        print(
            json.dumps(
                {
                    "error": "--write-current is disabled by default because docs/session-state/current.md is git-tracked. "
                    "Use the default .agent/ handoff files for thread rollover, or pass --allow-git-router only for an explicitly approved compatibility-router update.",
                    "agent": agent,
                    "state_file": rel(state_path, state_root),
                },
                indent=2,
            )
        )
        return 2

    state = load_state(state_path)
    state_error = state_error_payload(state, state_path, state_root)
    if state_error and not args.force_reset_state:
        print(json.dumps(state_error, indent=2))
        return 2
    if state_error and args.force_reset_state:
        state = {
            "schema_version": SCHEMA_VERSION,
            "reset_from_error": state_error["error"],
        }
    if state.get("schema_version") == 1:
        if not args.migrate_v1:
            print(json.dumps(migration_error(state, state_path, repo_root), indent=2))
            return 2
        try:
            state = migrate_v1_state(state, agent=agent, lineage_id=lineage_id, now=now)
        except ValueError as exc:
            print(json.dumps({"error": str(exc), "state_file": rel(state_path, state_root)}, indent=2))
            return 2
    if state.get("agent") and state["agent"] != agent:
        print(
            json.dumps(
                {
                    "error": "state agent does not match --agent",
                    "state_file": rel(state_path, state_root),
                },
                indent=2,
            )
        )
        return 2
    if state.get("lineage_id") and state["lineage_id"] != lineage_id:
        print(
            json.dumps(
                {
                    "error": "state lineage does not match --lineage-id/active thread identity",
                    "state_file": rel(state_path, state_root),
                },
                indent=2,
            )
        )
        return 2
    previous_replacement = dict(state.get("replacement") or {})
    cto_target = getattr(args, "cto_target", None)
    cto_note = getattr(args, "cto_note", None)
    directed: dict[str, Any] | None = None
    if os.environ.get("SESSION_SEAT") == "cto" and agent == "codex-epics" and not cto_target:
        return _cto_refusal(ValueError("CTO_ROLLOVER_TARGET_REQUIRED"))
    if cto_target or cto_note or "cto_transfer" in previous_replacement:
        try:
            if not cto_target or not cto_note or any((
                args.force_new_replacement, args.force_reset_state, args.state_file, args.active_automation_id,
                args.write_current, args.harness, os.environ.get("LEARN_UKRAINIAN_CLAUDEX_RUN_ID"),
            )):
                raise ValueError("CTO_ROLLOVER_PREPARE_ARGUMENTS")
            source_harness = next((h for slot, h in CTO_ROLLOVER_SLOTS.values() if slot == agent), None)
            if source_harness is None:
                raise ValueError("CTO_ROLLOVER_SOURCE_INVALID")
            if _pending_cto_rollovers(state_root):
                raise ValueError("CTO_ROLLOVER_ALREADY_PENDING")
            lease = _current_cto_stream_lease(source_harness)
            if args.stream not in (None, lease.stream_id) or args.stream_epic not in (None, int(lease.stream_id.split(":")[1])):
                raise ValueError("CTO_ROLLOVER_STREAM_MISMATCH")
            designation = _require_cto_designation(provider=cto_target)
            source_provider = "codex" if source_harness == "codex-cli" else "claude"
            if designation["state"] == "pending_transfer":
                expected_source = designation["source"]
                if (
                    source_provider != expected_source["provider"]
                    or lease.generation != expected_source["stream_generation"]
                    or lease_digest(lease) != expected_source["stream_lease_digest"]
                ):
                    raise ValueError("CTO_ROLLOVER_DESIGNATION_MISMATCH")
                source_account = expected_source["account"]
                source_tuple_digest = expected_source["tuple_digest"]
            else:
                if source_provider != designation["provider"] or lease.generation < designation["confirmed_generation"]:
                    raise ValueError("CTO_ROLLOVER_DESIGNATION_MISMATCH")
                source_account = designation["account"]
                source_tuple_digest = designation["tuple_digest"]
            if source_provider == "claude" and os.environ.get("CLAUDE_CONFIG_DIR"):
                expected_dir = designation["policy"]["ACCOUNT_" + source_account.upper()]
                if Path(os.environ["CLAUDE_CONFIG_DIR"]).resolve() != Path(expected_dir).resolve():
                    raise ValueError("CTO_ROLLOVER_DESIGNATION_MISMATCH")
            elif source_provider == "codex" and os.environ.get("CODEX_HOME"):
                from lu_machinery.agent_runtime.codex_accounts import codex_account_home

                if Path(os.environ["CODEX_HOME"]).resolve() != codex_account_home(source_account).resolve():
                    raise ValueError("CTO_ROLLOVER_DESIGNATION_MISMATCH")
            _require_cto_native_identity(source_harness, active_thread_id)
            _require_cto_thread_lease(state_root, agent, active_thread_id)
            note = _require_cto_note(
                cto_note,
                active_thread_id,
                lease.generation,
                cto_target,
                designation["revision"],
                designation["tuple_digest"],
            )
            target_slot, target_harness = CTO_ROLLOVER_SLOTS[cto_target]
            directed = {
                "source_slot": agent, "source_harness": source_harness,
                "target_slot": target_slot, "target_harness": target_harness,
                "stream": lease.stream_id, "source_generation": lease.generation,
                "source_lease_digest": lease_digest(lease),
                "predecessor_thread_id": active_thread_id, "note_id": cto_note,
                "note_sha256": _cto_note_sha(note),
                "designation_revision": designation["revision"],
                "designation_digest": designation["designation_digest"],
                "target_tuple_digest": designation["tuple_digest"],
                "source_tuple_digest": source_tuple_digest,
            }
        except (OSError, RuntimeError, ValueError) as exc:
            return _cto_refusal(exc)
    try:
        prepared_state = prepare_state(
            state,
            agent=agent,
            now=now,
            active_thread_id=active_thread_id,
            active_automation_id=args.active_automation_id,
            context_percent=args.context_percent,
            force_new_replacement=args.force_new_replacement,
            epic_title=args.epic_title,
            goal=args.goal,
            phase=args.phase,
            next_phase=args.next_phase,
            repository=args.repository,
            stream_epic=int(directed["stream"].split(":")[1]) if directed else args.stream_epic,
            stream_epic_url=args.stream_epic_url,
            github_issue_number=args.issue_number,
            github_issue_url=args.issue_url,
            semantic_title=args.semantic_title,
            task_family=args.task_family,
            role=args.role,
            terminal_goal=args.terminal_goal,
            harness=directed["source_harness"] if directed else (
                args.harness or ("codex-app" if os.environ.get("LEARN_UKRAINIAN_CLAUDEX_RUN_ID") else None)
            ),
        )
    except ValueError as exc:
        print(json.dumps({"error": str(exc), "state_file": rel(state_path, state_root)}, indent=2))
        return 2
    replacement = prepared_state["replacement"]
    if directed is not None:
        replacement["cto_transfer"] = directed
    bootstrap_path = repo_local_path(state_root, Path(replacement["bootstrap_prompt_path"]))
    handoff_path = repo_local_path(state_root, Path(replacement["handoff_path"]))
    snapshot = gather_snapshot(repo_root, args.monitor_base_url)
    # Recompute after the slower Monitor/GitHub reads so the lease binds the
    # checkout as close as possible to the atomic packet write below.
    snapshot["git"] = gather_git_state(repo_root)
    try:
        replacement["source_checkout"] = source_checkout_binding(snapshot["git"])
    except ValueError as exc:
        print(
            json.dumps(
                {
                    "error": f"checkout continuity failed: {exc}",
                    "state_file": rel(state_path, state_root),
                    "old_automation_ready_to_delete": False,
                },
                indent=2,
            )
        )
        return 2
    prompt = render_bootstrap_prompt(
        snapshot,
        prepared_state,
        agent=agent,
        router_path=Path(router_file),
        handoff_path=Path(replacement["handoff_path"]),
        role_handoff_path=Path(role_handoff_file),
        state_root=state_root,
        context_threshold=args.context_threshold,
    )
    handoff_md = render_current_markdown(
        snapshot,
        prepared_state,
        agent=agent,
        role_handoff_path=Path(role_handoff_file),
        state_root=state_root,
        context_threshold=args.context_threshold,
    )
    router_md = render_router_markdown(
        generated_at=snapshot["generated_at"],
        default_agent=DEFAULT_AGENT,
        agents=router_agents(agent),
    )

    if args.dry_run:
        prompt_bytes = prompt.encode("utf-8")
        output = {
            "dry_run": True,
            "agent": agent,
            "lineage_id": lineage_id,
            "rollover_id": replacement["rollover_id"],
            "state_file": rel(state_path, state_root),
            "bootstrap_file": rel(bootstrap_path, state_root),
            "handoff_file": rel(handoff_path, state_root),
            "thread_handoff_file": rel(handoff_path, state_root),
            "role_handoff_file": role_handoff_path.as_posix(),
            "router_file": router_path.as_posix(),
            "current_file": router_path.as_posix(),
            "would_write_router": bool(args.write_current),
            "old_automation_ready_to_delete": False,
            "intended_title": replacement["display"]["title"],
            "title_source": replacement["display"]["title_source"],
            "identity": replacement["identity"],
            "title_transition": replacement["title_transition"],
            "identity_receipt_file": replacement["identity_receipt_path"],
            "native_lifecycle": replacement.get("native_lifecycle"),
            "bootstrap_prompt_sha256": hashlib.sha256(prompt_bytes).hexdigest(),
            "bootstrap_prompt_bytes": len(prompt_bytes),
        }
        print(json.dumps(output, indent=2))
        return 0

    native_plan = replacement.get("native_lifecycle")
    supersedes: dict[str, str] | None = None
    if args.force_new_replacement and previous_replacement.get("status") in {"pending_start", "resumed"}:
        previous_native = previous_replacement.get("native_lifecycle")
        if isinstance(previous_native, dict) != isinstance(native_plan, dict):
            print(
                json.dumps(
                    {
                        "error": "force-new-replacement cannot change native title-adapter capability",
                        "state_file": rel(state_path, state_root),
                        "old_automation_ready_to_delete": False,
                    },
                    indent=2,
                )
            )
            return 2
        if isinstance(previous_native, dict) and isinstance(native_plan, dict):
            supersedes = {
                "family_id": str(previous_native.get("family_id") or ""),
                "operation_id": str(previous_native.get("operation_id") or ""),
                "rollover_id": str(previous_replacement.get("rollover_id") or ""),
            }
            try:
                task_family_rollover.assert_transition_supersedable(
                    repo_root=state_root,
                    family_id=supersedes["family_id"],
                    operation_id=supersedes["operation_id"],
                    lineage_id=lineage_id,
                    generation=int(previous_replacement["generation"]),
                    source_thread_id=prepared_state["active"]["thread_id"],
                    successor_rollover_id=replacement["rollover_id"],
                    successor_operation_id=native_plan["operation_id"],
                    expected_rollover_id=supersedes["rollover_id"],
                )
            except (KeyError, OSError, TypeError, ValueError) as exc:
                print(
                    json.dumps(
                        {
                            "error": f"existing native rollover intent cannot be safely superseded: {exc}",
                            "recovery": "If the immutable plan belongs to an older packet, run repair-native-intent for the current exact lease.",
                            "state_file": rel(state_path, state_root),
                            "old_automation_ready_to_delete": False,
                        },
                        indent=2,
                    )
                )
                return 2
        else:
            replacement["supersedes"] = {
                "rollover_id": previous_replacement.get("rollover_id"),
                "resolution": "explicit force-new-replacement on a non-native title adapter",
            }

    if directed is not None:
        try:
            lease = _current_cto_stream_lease(directed["source_harness"])
            if lease_digest(lease) != directed["source_lease_digest"]:
                raise ValueError("CTO_ROLLOVER_SOURCE_LEASE_CHANGED")
        except ValueError as exc:
            return _cto_refusal(exc)
    write_text_atomic(bootstrap_path, prompt)
    write_text_atomic(handoff_path, handoff_md)
    try:
        native_transition = None
        if isinstance(native_plan, dict):
            native_transition = task_family_rollover.prepare_transition(
                repo_root=state_root,
                agent=agent,
                lineage_id=lineage_id,
                rollover_id=replacement["rollover_id"],
                generation=replacement["generation"],
                source_thread_id=prepared_state["active"]["thread_id"],
                intended_title=replacement["display"]["title"],
                title_source=replacement["display"]["title_source"],
                bootstrap_prompt_path=replacement["bootstrap_prompt_path"],
                supersedes=supersedes,
                task_identity_envelope=replacement["identity"],
            )
        if supersedes is not None:
            pending_state = dict(prepared_state)
            pending_replacement = dict(replacement)
            pending_native = dict(pending_replacement["native_lifecycle"])
            pending_native["status"] = "supersession_pending"
            pending_native["supersedes"] = dict(supersedes)
            pending_replacement["native_lifecycle"] = pending_native
            pending_state["replacement"] = pending_replacement
            write_rollover_state(state_path, state_root, pending_state, already_locked=True)
            task_family_rollover.supersede_unexecuted_transition(
                repo_root=state_root,
                family_id=supersedes["family_id"],
                operation_id=supersedes["operation_id"],
                lineage_id=lineage_id,
                generation=int(previous_replacement["generation"]),
                source_thread_id=prepared_state["active"]["thread_id"],
                successor_rollover_id=replacement["rollover_id"],
                successor_operation_id=replacement["native_lifecycle"]["operation_id"],
                evidence="Forced prepare superseded an untouched exact native intent after durable preflight.",
                expected_rollover_id=supersedes["rollover_id"],
            )
            task_family_rollover.activate_superseding_transition(
                repo_root=state_root,
                family_id=replacement["native_lifecycle"]["family_id"],
                operation_id=replacement["native_lifecycle"]["operation_id"],
            )
            native_plan["supersedes"] = dict(supersedes)
            native_transition["status"] = "awaiting_native_create"
            native_transition["superseded"] = dict(supersedes)
        write_rollover_state(state_path, state_root, prepared_state, already_locked=True)
    except (OSError, ValueError) as exc:
        print(
            json.dumps(
                {
                    "error": f"native rollover intent persistence failed: {exc}",
                    "state_file": rel(state_path, state_root),
                    "old_automation_ready_to_delete": False,
                    "recovery": "Retry the exact repair or prepare command; never invoke native create while supersession is pending.",
                },
                indent=2,
            )
        )
        return 2

    wrote_router = False
    if args.write_current:
        write_text_atomic(router_path, router_md)
        wrote_router = True

    try:
        claudex_request = None if directed else request_claudex_rollover(
            repo_root=repo_root,
            state_root=state_root,
            lineage_id=lineage_id,
            replacement=replacement,
        )
    except ValueError as exc:
        print(
            json.dumps(
                {
                    "error": str(exc),
                    "state_file": rel(state_path, state_root),
                    "rollover_id": replacement["rollover_id"],
                    "old_automation_ready_to_delete": False,
                    "recovery": "The prepared handoff remains intact. Repair the supervisor identity or start the replacement manually; do not delete the lease.",
                },
                indent=2,
            )
        )
        return 2

    if agent == "claude" or agent.startswith("claude-"):
        # The packet is sealed and every fallible prepare step (including the
        # Claudex rollover request above) has already succeeded: only now is
        # it safe for this predecessor's terminal mutating action to
        # cooperatively release its thread-lease slot through the same
        # identity-gated path a SessionEnd hook would use, so the replacement
        # thread's future claim never has to wait out a stale lease. This
        # MUST stay the last fallible-free step in prepare — releasing any
        # earlier would drop mutual exclusion while a later step could still
        # fail and leave the predecessor running with no lease held. Release
        # itself is best-effort and never fatal to prepare: a session whose
        # process identity cannot be reconfirmed here simply leaves the lease
        # for claim_thread_lease's pid-liveness check to reclaim later.
        try:
            seal_release_result = release_thread_lease(
                state_root=state_root, agent=agent, current_thread_id=active_thread_id, now=now
            )
            if seal_release_result.get("status") not in {"released", "noop"}:
                print(
                    f"WARNING: unexpected thread-lease release status at prepare seal for "
                    f"agent {agent!r}: {seal_release_result}",
                    file=sys.stderr,
                )
        except (OSError, ValueError) as exc:
            print(
                f"WARNING: thread-lease release at prepare seal failed for agent {agent!r}: {exc}",
                file=sys.stderr,
            )

    output = {
        "agent": agent,
        "lineage_id": lineage_id,
        "rollover_id": replacement["rollover_id"],
        "runtime_path": replacement["runtime_path"],
        "state_file": rel(state_path, state_root),
        "bootstrap_file": rel(bootstrap_path, state_root),
        "handoff_file": rel(handoff_path, state_root),
        "thread_handoff_file": rel(handoff_path, state_root),
        "role_handoff_file": rel(role_handoff_path, repo_root),
        "router_file": rel(router_path, repo_root) if wrote_router else None,
        "current_file": rel(router_path, repo_root) if wrote_router else None,
        "replacement_status": prepared_state["replacement"]["status"],
        "old_automation_ready_to_delete": prepared_state["cleanup"]["old_automation_ready_to_delete"],
        "intended_title": replacement["display"]["title"],
        "title_source": replacement["display"]["title_source"],
        "identity": replacement["identity"],
        "title_transition": replacement["title_transition"],
        "identity_receipt_file": replacement["identity_receipt_path"],
        "native_lifecycle": native_transition,
        "next_native_action": (
            {
                "tool": "create_thread",
                "title_after_create": replacement["display"]["title"],
                "source_thread_id": prepared_state["active"]["thread_id"],
                "native_title_confirmation_required": True,
            }
            if isinstance(native_plan, dict)
            else {
                "tool": "bind-replacement",
                "native_title_mutation_supported": False,
                "visible_title_carriers": list(task_identity.FALLBACK_CARRIERS),
            }
        ),
    }
    if claudex_request is not None:
        output["claudex_rollover_request"] = claudex_request
    print(json.dumps(output, indent=2))
    return 0


def _native_command_context(
    args: argparse.Namespace,
) -> tuple[Path, Path, str, Path, dict[str, Any], dict[str, Any]]:
    repo_root, state_root = resolve_roots(args.repo_root)
    agent = normalize_agent_name(args.agent)
    if not args.lineage_id and not args.state_file:
        raise ValueError("--lineage-id or --state-file is required to locate an isolated rollover")
    state_path = resolve_state_path(
        repo_root=repo_root,
        state_root=state_root,
        supplied_state_file=args.state_file,
        default_path=default_state_path(agent, args.lineage_id) if args.lineage_id else None,
    )
    state = load_state(state_path)
    state_error = state_error_payload(state, state_path, state_root)
    if state_error:
        raise ValueError(state_error["error"])
    state, migrated = normalize_identity_state(state, agent=agent, now=utc_now())
    if migrated:
        write_rollover_state(state_path, state_root, state, already_locked=True)
    replacement = state.get("replacement") or {}
    if replacement.get("rollover_id") != args.rollover_id:
        raise ValueError("--rollover-id does not match the isolated rollover")
    if "cto_transfer" in replacement:
        raise ValueError("CTO_ROLLOVER_REQUIRES_DIRECTED_ADVANCE")
    native = replacement.get("native_lifecycle")
    if not isinstance(native, dict) or not native.get("family_id") or not native.get("operation_id"):
        raise ValueError("rollover has no durable native lifecycle plan")
    generation = replacement.get("generation")
    lineage_id = replacement.get("lineage_id")
    if not isinstance(generation, int) or generation < 1 or not isinstance(lineage_id, str):
        raise ValueError("rollover native lifecycle identity is malformed")
    expected_family_id, expected_operation_id = task_family_rollover.transition_identity(
        lineage_id=lineage_id,
        generation=generation,
        rollover_id=replacement["rollover_id"],
    )
    if native.get("family_id") != expected_family_id or native.get("operation_id") != expected_operation_id:
        raise ValueError("rollover native lifecycle identity does not match its durable lineage")
    if native.get("status") == "supersession_pending":
        raise ValueError("rollover native intent supersession is pending; repair it before any native action")
    if native.get("source_thread_id") != (state.get("active") or {}).get("thread_id"):
        raise ValueError("rollover native predecessor does not match the active lease identity")
    task_family_rollover.assert_transition_context(
        repo_root=state_root,
        family_id=native["family_id"],
        operation_id=native["operation_id"],
        lineage_id=lineage_id,
        rollover_id=replacement["rollover_id"],
        generation=generation,
        source_thread_id=native["source_thread_id"],
    )
    bound_replacement_id = native.get("replacement_thread_id")
    resumed_replacement_id = replacement.get("resumed_thread_id") or replacement.get("thread_id")
    if bound_replacement_id and resumed_replacement_id and bound_replacement_id != resumed_replacement_id:
        raise ValueError("rollover native replacement does not match the resumed lease identity")
    return repo_root, state_root, agent, state_path, state, native


def _identity_command_context(
    args: argparse.Namespace,
) -> tuple[Path, Path, str, Path, dict[str, Any], dict[str, Any]]:
    repo_root, state_root = resolve_roots(args.repo_root)
    agent = normalize_agent_name(args.agent)
    if not args.lineage_id and not args.state_file:
        raise ValueError("--lineage-id or --state-file is required to locate an isolated rollover")
    state_path = resolve_state_path(
        repo_root=repo_root,
        state_root=state_root,
        supplied_state_file=args.state_file,
        default_path=default_state_path(agent, args.lineage_id) if args.lineage_id else None,
    )
    state = load_state(state_path)
    state_error = state_error_payload(state, state_path, state_root)
    if state_error:
        raise ValueError(state_error["error"])
    state, migrated = normalize_identity_state(state, agent=agent, now=utc_now())
    replacement = state.get("replacement") or {}
    if replacement.get("rollover_id") != args.rollover_id:
        raise ValueError("--rollover-id does not match the isolated rollover")
    if "cto_transfer" in replacement:
        raise ValueError("CTO_ROLLOVER_REQUIRES_DIRECTED_ADVANCE")
    if migrated:
        write_rollover_state(state_path, state_root, state, already_locked=True)
    return repo_root, state_root, agent, state_path, state, replacement


def cmd_repair_native_intent(args: argparse.Namespace) -> int:
    lock_path = _rollover_mutation_lock_path(args)
    if lock_path is None:
        return _cmd_repair_native_intent_locked(args)
    with task_family_advisory_lock(lock_path):
        return _cmd_repair_native_intent_locked(args)


def _cmd_repair_native_intent_locked(args: argparse.Namespace) -> int:
    """Reconcile one legacy same-generation receipt collision without native mutation."""
    try:
        repo_root, state_root = resolve_roots(args.repo_root)
        agent = normalize_agent_name(args.agent)
        if not args.lineage_id and not args.state_file:
            raise ValueError("--lineage-id or --state-file is required to locate an isolated rollover")
        state_path = resolve_state_path(
            repo_root=repo_root,
            state_root=state_root,
            supplied_state_file=args.state_file,
            default_path=default_state_path(agent, args.lineage_id) if args.lineage_id else None,
        )
        state = load_state(state_path)
        state_error = state_error_payload(state, state_path, state_root)
        if state_error:
            raise ValueError(state_error["error"])
        state, changed = normalize_identity_state(state, agent=agent, now=utc_now())
        if changed:
            write_rollover_state(state_path, state_root, state, already_locked=True)
        replacement = dict(state.get("replacement") or {})
        if replacement.get("rollover_id") != args.rollover_id:
            raise ValueError("--rollover-id does not match the isolated rollover")
        if replacement.get("status") != "pending_start":
            raise ValueError("native-intent repair is limited to an unconfirmed pending_start replacement")
        lineage_id = replacement.get("lineage_id")
        generation = replacement.get("generation")
        active = state.get("active") or {}
        source_thread_id = active.get("thread_id")
        display = replacement.get("display")
        native = replacement.get("native_lifecycle")
        if not isinstance(native, dict) and isinstance(replacement.get("native_lifecycle_retired"), dict):
            raise ValueError(
                "native plan was retired as unsatisfiable for a non-native harness; "
                "no native-intent repair applies — bind the replacement and resume instead"
            )
        if (
            not isinstance(lineage_id, str)
            or not isinstance(generation, int)
            or generation < 1
            or not isinstance(source_thread_id, str)
            or not source_thread_id.strip()
            or not isinstance(display, dict)
            or not isinstance(native, dict)
        ):
            raise ValueError("rollover lease lacks exact identity or display metadata required for repair")
        if native.get("source_thread_id") != source_thread_id or native.get("replacement_thread_id") is not None:
            raise ValueError("native-intent repair refuses a bound or mismatched replacement")

        successor_family_id, successor_operation_id = task_family_rollover.transition_identity(
            lineage_id=lineage_id,
            generation=generation,
            rollover_id=replacement["rollover_id"],
        )
        legacy_family_id, legacy_operation_id = task_family_rollover.legacy_transition_identity(
            lineage_id=lineage_id,
            generation=generation,
        )
        native_supersedes = native.get("supersedes")
        if native.get("family_id") == successor_family_id and native.get("operation_id") == successor_operation_id:
            if not isinstance(native_supersedes, dict):
                raise ValueError("packet-specific transition lacks its exact superseded receipt reference")
            supersedes = {
                "family_id": str(native_supersedes.get("family_id") or ""),
                "operation_id": str(native_supersedes.get("operation_id") or ""),
                "rollover_id": str(native_supersedes.get("rollover_id") or ""),
            }
        elif native.get("family_id") == legacy_family_id and native.get("operation_id") == legacy_operation_id:
            proof = task_family_rollover.assert_transition_supersedable(
                repo_root=state_root,
                family_id=legacy_family_id,
                operation_id=legacy_operation_id,
                lineage_id=lineage_id,
                generation=generation,
                source_thread_id=source_thread_id,
                successor_rollover_id=replacement["rollover_id"],
                successor_operation_id=successor_operation_id,
            )
            supersedes = {
                "family_id": legacy_family_id,
                "operation_id": legacy_operation_id,
                "rollover_id": str(proof["plan"]["rollover_id"]),
            }
        else:
            raise ValueError("lease does not reference the exact legacy or packet-specific native intent")

        if supersedes["rollover_id"] == replacement["rollover_id"]:
            raise ValueError("legacy receipt already belongs to the current packet; no supersession repair is valid")
        candidate_native = {
            "family_id": successor_family_id,
            "operation_id": successor_operation_id,
            "source_thread_id": source_thread_id,
            "replacement_thread_id": None,
            "status": "supersession_pending",
            "supersedes": dict(supersedes),
        }
        candidate_replacement = dict(replacement)
        candidate_replacement["native_lifecycle"] = candidate_native
        candidate_state = dict(state)
        candidate_state["replacement"] = candidate_replacement
        validated, validation_error = validate_live_lease(candidate_state, agent=agent, state_path=state_path)
        if validation_error or validated is None:
            raise ValueError(f"repaired lease validation failed: {validation_error or 'unknown error'}")

        transition = task_family_rollover.prepare_transition(
            repo_root=state_root,
            agent=agent,
            lineage_id=lineage_id,
            rollover_id=replacement["rollover_id"],
            generation=generation,
            source_thread_id=source_thread_id,
            intended_title=display["title"],
            title_source=display["title_source"],
            bootstrap_prompt_path=replacement["bootstrap_prompt_path"],
            supersedes=supersedes,
            task_identity_envelope=replacement["identity"],
        )
        write_rollover_state(state_path, state_root, candidate_state, already_locked=True)
        superseded = task_family_rollover.supersede_unexecuted_transition(
            repo_root=state_root,
            family_id=supersedes["family_id"],
            operation_id=supersedes["operation_id"],
            lineage_id=lineage_id,
            generation=generation,
            source_thread_id=source_thread_id,
            successor_rollover_id=replacement["rollover_id"],
            successor_operation_id=successor_operation_id,
            evidence=args.evidence,
            expected_rollover_id=supersedes["rollover_id"],
        )
        activated = task_family_rollover.activate_superseding_transition(
            repo_root=state_root,
            family_id=successor_family_id,
            operation_id=successor_operation_id,
        )
        candidate_native["status"] = "awaiting_native_create"
        candidate_replacement["native_lifecycle"] = candidate_native
        candidate_state["replacement"] = candidate_replacement
        candidate_state["updated_at"] = isoformat_z(utc_now())
        write_rollover_state(state_path, state_root, candidate_state, already_locked=True)
        _, final_error = validate_live_lease(candidate_state, agent=agent, state_path=state_path)
        if final_error:
            raise ValueError(f"persisted repaired lease failed validation: {final_error}")
    except (KeyError, OSError, TypeError, ValueError) as exc:
        print(
            json.dumps(
                {
                    "error": str(exc),
                    "action": "repair-native-intent",
                    "old_automation_ready_to_delete": False,
                },
                indent=2,
            )
        )
        return 2
    print(
        json.dumps(
            {
                "status": "native_intent_repaired",
                "lineage_id": lineage_id,
                "rollover_id": replacement["rollover_id"],
                "source_thread_id": source_thread_id,
                "superseded": superseded,
                "native_lifecycle": {
                    **transition,
                    "status": activated["status"],
                    "supersedes": supersedes,
                },
                "old_automation_ready_to_delete": False,
            },
            indent=2,
        )
    )
    return 0


def _write_native_status(
    state_path: Path,
    state_root: Path,
    state: dict[str, Any],
    *,
    status: str,
    replacement_thread_id: str | None = None,
) -> None:
    replacement = dict(state["replacement"])
    native = dict(replacement["native_lifecycle"])
    native["status"] = status
    if replacement_thread_id is not None:
        native["replacement_thread_id"] = replacement_thread_id
    replacement["native_lifecycle"] = native
    state["replacement"] = replacement
    state["updated_at"] = isoformat_z(utc_now())
    write_rollover_state(state_path, state_root, state, already_locked=True)


def _record_identity_title_ack(
    state: dict[str, Any], *, replacement_task_id: str, succeeded: bool, evidence: str, error: str
) -> None:
    replacement = dict(state["replacement"])
    identity, transition = task_identity.record_title_acknowledgement(
        replacement["identity"],
        replacement["title_transition"],
        replacement_task_id=replacement_task_id,
        succeeded=succeeded,
        evidence=evidence,
        error=error or "Native title adapter reported failure.",
        now=isoformat_z(utc_now()),
    )
    replacement["identity"] = identity
    replacement["title_transition"] = transition
    state["replacement"] = replacement


def _record_identity_title_readback(state: dict[str, Any], *, succeeded: bool, evidence: str, error: str) -> None:
    replacement = dict(state["replacement"])
    identity = task_identity.validate_identity(replacement["identity"])
    replacement_task_id = identity.get("replacement_task_id")
    if not isinstance(replacement_task_id, str):
        raise ValueError("native title readback has no exact replacement binding")
    identity, transition = task_identity.record_title_readback(
        identity,
        replacement["title_transition"],
        replacement_task_id=replacement_task_id,
        observed_title=identity["visible_title"] if succeeded else None,
        succeeded=succeeded,
        evidence=evidence,
        error=error or "Native title readback did not confirm the exact visible title.",
        now=isoformat_z(utc_now()),
    )
    replacement["identity"] = identity
    replacement["title_transition"] = transition
    state["replacement"] = replacement


def cmd_bind_replacement(args: argparse.Namespace) -> int:
    lock_path = _rollover_mutation_lock_path(args)
    if lock_path is None:
        return _cmd_bind_replacement_locked(args)
    with task_family_advisory_lock(lock_path):
        return _cmd_bind_replacement_locked(args)


def _cmd_bind_replacement_locked(args: argparse.Namespace) -> int:
    """Bind an exact replacement and persist an honest non-native title fallback."""
    try:
        _, state_root, _, state_path, state, replacement = _identity_command_context(args)
        identity = task_identity.validate_identity(replacement.get("identity") or {})
        transition = task_identity.validate_title_transition(replacement.get("title_transition") or {}, identity)
        if transition["native_title_supported"]:
            raise ValueError("native title adapter requires register-created and exact title readback")
        bound_identity, bound_transition = task_identity.bind_replacement(
            identity,
            transition,
            replacement_task_id=args.replacement_task_id,
            evidence=args.evidence,
            now=isoformat_z(utc_now()),
        )
        updated_replacement = dict(replacement)
        updated_replacement["identity"] = bound_identity
        updated_replacement["title_transition"] = bound_transition
        state["replacement"] = updated_replacement
        state["updated_at"] = isoformat_z(utc_now())
        write_rollover_state(state_path, state_root, state, already_locked=True)
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc), "action": "bind-replacement"}, indent=2))
        return 2
    print(
        json.dumps(
            {
                "status": "fallback_recorded",
                "replacement_task_id": bound_identity["replacement_task_id"],
                "visible_title": bound_identity["visible_title"],
                "native_title_mutation_supported": False,
                "fallback_receipt": bound_transition["fallback_receipt"],
                "identity_receipt_file": updated_replacement["identity_receipt_path"],
            },
            indent=2,
        )
    )
    return 0


def cmd_register_created(args: argparse.Namespace) -> int:
    lock_path = _rollover_mutation_lock_path(args)
    if lock_path is None:
        return _cmd_register_created_locked(args)
    with task_family_advisory_lock(lock_path):
        return _cmd_register_created_locked(args)


def _cmd_register_created_locked(args: argparse.Namespace) -> int:
    state_root: Path | None = None
    native: dict[str, Any] | None = None
    try:
        _, state_root, _, state_path, state, native = _native_command_context(args)
        db_path = task_family_rollover.resolve_db(args.db)
        source_id = native["source_thread_id"]
        replacement_id = args.replacement_thread_id.strip()
        source = task_family_codex_state.read_thread_record(db_path, task_id=source_id)
        replacement = task_family_codex_state.read_thread_record(db_path, task_id=replacement_id)
        binding = task_family_rollover.bind_replacement(
            repo_root=state_root,
            family_id=native["family_id"],
            operation_id=native["operation_id"],
            source=source,
            replacement=replacement,
            db_path=db_path,
            evidence=args.evidence,
        )
        lease_replacement = dict(state["replacement"])
        bound_identity, bound_transition = task_identity.bind_replacement(
            lease_replacement["identity"],
            lease_replacement["title_transition"],
            replacement_task_id=replacement_id,
            evidence=args.evidence,
            now=isoformat_z(utc_now()),
        )
        if binding["intended_title"] != bound_identity["visible_title"]:
            raise ValueError("native rollover plan title does not match the canonical task identity")
        lease_replacement["identity"] = bound_identity
        lease_replacement["title_transition"] = bound_transition
        state["replacement"] = lease_replacement
        _write_native_status(
            state_path,
            state_root,
            state,
            status="replacement_created_bound",
            replacement_thread_id=replacement_id,
        )
    except (OSError, ValueError, task_family_codex_state.CodexStateError) as exc:
        blocker_error: str | None = None
        if state_root is not None and native is not None:
            try:
                task_family_rollover.record_blocker(
                    repo_root=state_root,
                    family_id=native["family_id"],
                    operation_id=native["operation_id"],
                    action="create",
                    error=str(exc),
                    evidence=getattr(args, "evidence", "native create binding") or "native create binding",
                )
            except (OSError, ValueError) as blocker_exc:
                blocker_error = str(blocker_exc)
        payload = {"error": str(exc), "action": "register-created"}
        if blocker_error is not None:
            payload["receipt_error"] = blocker_error
        print(json.dumps(payload, indent=2))
        return 2
    print(
        json.dumps(
            {
                "status": "replacement_created_bound",
                "source_thread_id": binding["source_thread_id"],
                "replacement_thread_id": binding["replacement_thread_id"],
                "intended_title": binding["intended_title"],
                "identity": bound_identity,
                "title_transition": bound_transition,
                "relations": binding["relations"],
            },
            indent=2,
        )
    )
    return 0


def cmd_native_action(args: argparse.Namespace) -> int:
    lock_path = _rollover_mutation_lock_path(args)
    if lock_path is None:
        return _cmd_native_action_locked(args)
    with task_family_advisory_lock(lock_path):
        return _cmd_native_action_locked(args)


def _cmd_native_action_locked(args: argparse.Namespace) -> int:
    try:
        _, state_root, _, state_path, state, native = _native_command_context(args)
        if args.action == "create":
            result = task_family_rollover.request_create_action(
                repo_root=state_root,
                family_id=native["family_id"],
                operation_id=native["operation_id"],
            )
        else:
            try:
                db_path = task_family_rollover.resolve_db(args.db)
            except (OSError, ValueError, task_family_codex_state.CodexStateError) as exc:
                result = task_family_rollover.record_blocker(
                    repo_root=state_root,
                    family_id=native["family_id"],
                    operation_id=native["operation_id"],
                    action=args.action,
                    error=str(exc),
                    evidence="Codex DB discovery preflight",
                )
            else:
                result = task_family_rollover.request_action(
                    repo_root=state_root,
                    family_id=native["family_id"],
                    operation_id=native["operation_id"],
                    action=args.action,
                    db_path=db_path,
                    state=state if args.action == "archive" else None,
                    source_status=args.source_status,
                    pin_state=args.pin_state,
                    evidence=args.evidence,
                )
        if args.action == "title":
            identity = task_identity.validate_identity(state["replacement"]["identity"])
            if result.get("needs_native_action"):
                expected_arguments = {
                    "threadId": identity["replacement_task_id"],
                    "title": identity["visible_title"],
                }
                if result.get("tool") != "set_thread_title" or result.get("arguments") != expected_arguments:
                    raise ValueError("native title action does not target the exact task identity envelope")
            elif result.get("ok"):
                _record_identity_title_readback(
                    state,
                    succeeded=True,
                    evidence="Native title preflight/readback reconciled the exact replacement.",
                    error="",
                )
            else:
                _record_identity_title_readback(
                    state,
                    succeeded=False,
                    evidence="Native title preflight/readback failed for the exact replacement.",
                    error=str(result.get("error") or "Native title reconciliation failed."),
                )
        _write_native_status(state_path, state_root, state, status=str(result["status"]))
    except (OSError, ValueError, task_family_codex_state.CodexStateError) as exc:
        print(json.dumps({"error": str(exc), "action": args.action}, indent=2))
        return 2
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 2


def cmd_record_native_result(args: argparse.Namespace) -> int:
    lock_path = _rollover_mutation_lock_path(args)
    if lock_path is None:
        return _cmd_record_native_result_locked(args)
    with task_family_advisory_lock(lock_path):
        return _cmd_record_native_result_locked(args)


def _cmd_record_native_result_locked(args: argparse.Namespace) -> int:
    try:
        _, state_root, _, state_path, state, native = _native_command_context(args)
        result = task_family_rollover.record_native_result(
            repo_root=state_root,
            family_id=native["family_id"],
            operation_id=native["operation_id"],
            action=args.action,
            succeeded=args.succeeded,
            evidence=args.evidence,
            error=args.error,
        )
        if args.action == "title":
            _record_identity_title_ack(
                state,
                replacement_task_id=str(result["resource_id"]),
                succeeded=args.succeeded,
                evidence=args.evidence,
                error=args.error,
            )
        _write_native_status(state_path, state_root, state, status=str(result["status"]))
    except (OSError, ValueError, task_family_codex_state.CodexStateError) as exc:
        print(json.dumps({"error": str(exc), "action": args.action}, indent=2))
        return 2
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 2


def cmd_reconcile_native(args: argparse.Namespace) -> int:
    lock_path = _rollover_mutation_lock_path(args)
    if lock_path is None:
        return _cmd_reconcile_native_locked(args)
    with task_family_advisory_lock(lock_path):
        return _cmd_reconcile_native_locked(args)


def _cmd_reconcile_native_locked(args: argparse.Namespace) -> int:
    try:
        _, state_root, _, state_path, state, native = _native_command_context(args)
        db_path = task_family_rollover.resolve_db(args.db)
        result = task_family_rollover.reconcile_action(
            repo_root=state_root,
            family_id=native["family_id"],
            operation_id=native["operation_id"],
            action=args.action,
            db_path=db_path,
        )
        if args.action == "title":
            _record_identity_title_readback(
                state,
                succeeded=bool(result.get("ok")),
                evidence="Native DB readback for the exact replacement title.",
                error=str(result.get("error") or ""),
            )
        _write_native_status(state_path, state_root, state, status=str(result["status"]))
    except (OSError, ValueError, task_family_codex_state.CodexStateError) as exc:
        print(json.dumps({"error": str(exc), "action": args.action}, indent=2))
        return 2
    print(json.dumps(result, indent=2))
    return 0 if result["ok"] else 2


def cmd_confirm_started(args: argparse.Namespace) -> int:
    lock_path = _rollover_mutation_lock_path(args)
    if lock_path is None:
        return _cmd_confirm_started_locked(args)
    with task_family_advisory_lock(lock_path):
        return _cmd_confirm_started_locked(args)


def _cmd_confirm_started_locked(args: argparse.Namespace) -> int:
    try:
        repo_root, state_root = resolve_roots(args.repo_root)
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, indent=2))
        return 2
    agent = normalize_agent_name(args.agent)
    if not args.lineage_id and not args.state_file:
        print(
            json.dumps({"error": "--lineage-id or --state-file is required to locate an isolated rollover"}, indent=2)
        )
        return 2
    lineage_id = args.lineage_id
    try:
        state_path = resolve_state_path(
            repo_root=repo_root,
            state_root=state_root,
            supplied_state_file=args.state_file,
            default_path=default_state_path(agent, lineage_id) if lineage_id else None,
        )
    except ValueError as exc:
        print(json.dumps({"error": str(exc), "agent": agent}, indent=2))
        return 2
    state = load_state(state_path)
    state_error = state_error_payload(state, state_path, state_root)
    if state_error:
        print(json.dumps(state_error, indent=2))
        return 2
    try:
        state, migrated = normalize_identity_state(state, agent=agent, now=utc_now())
        if migrated:
            write_rollover_state(state_path, state_root, state, already_locked=True)
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": f"task identity migration failed: {exc}"}, indent=2))
        return 2
    replacement = state.get("replacement") or {}
    if not replacement:
        print(json.dumps({"error": "run prepare first"}, indent=2))
        return 2
    if "cto_transfer" in replacement:
        return _cto_refusal(ValueError("CTO_ROLLOVER_REQUIRES_DIRECTED_ADVANCE"))
    if args.rollover_id != replacement.get("rollover_id"):
        print(json.dumps({"error": "--rollover-id does not match the isolated pending rollover"}, indent=2))
        return 2
    try:
        require_checkout_continuity(replacement, repo_root)
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, indent=2))
        return 2
    try:
        confirmed = confirm_started(
            state,
            new_thread_id=args.new_thread_id,
            new_automation_id=args.new_automation_id,
            confirmed_by=args.confirmed_by,
            now=utc_now(),
        )
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, indent=2))
        return 2
    write_rollover_state(state_path, state_root, confirmed, already_locked=True)
    print(
        json.dumps(
            {
                "agent": agent,
                "lineage_id": confirmed.get("lineage_id"),
                "rollover_id": confirmed["replacement"]["rollover_id"],
                "state_file": rel(state_path, state_root),
                "replacement_status": confirmed["replacement"]["status"],
                "replacement_thread_id": confirmed["replacement"]["thread_id"],
                "predecessor_thread_id": confirmed["active"]["thread_id"],
                "native_lifecycle": confirmed["replacement"].get("native_lifecycle"),
                "identity": confirmed["replacement"]["identity"],
                "title_transition": confirmed["replacement"]["title_transition"],
                "identity_receipt_file": confirmed["replacement"]["identity_receipt_path"],
                "old_automation_ready_to_delete": confirmed["cleanup"]["old_automation_ready_to_delete"],
                "next_native_action": "Run native-action --action archive with authoritative idle and unpinned app evidence; unknown state preserves the predecessor.",
            },
            indent=2,
        )
    )
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    lock_path = _rollover_mutation_lock_path(args)
    if lock_path is None:
        return _cmd_resume_locked(args)
    with task_family_advisory_lock(lock_path):
        return _cmd_resume_locked(args)


def require_durable_handoff(replacement: Mapping[str, Any], state_root: Path) -> None:
    """Refuse successor startup when the prepared continuity artifact is absent."""
    value = replacement.get("handoff_path")
    if not isinstance(value, str) or not value.strip():
        raise ValueError("durable handoff path is missing; restore the exact prepared packet")
    try:
        path = repo_local_path(state_root, Path(value))
        if not path.read_text(encoding="utf-8").strip():
            raise ValueError("durable handoff is empty; restore the exact prepared packet")
    except (OSError, UnicodeError) as exc:
        raise ValueError("durable handoff is unavailable; restore the exact prepared packet") from exc


def _cmd_resume_locked(args: argparse.Namespace) -> int:
    try:
        repo_root, state_root = resolve_roots(args.repo_root)
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, indent=2))
        return 2
    agent = normalize_agent_name(args.agent)
    if not args.lineage_id and not args.state_file:
        print(
            json.dumps({"error": "--lineage-id or --state-file is required to locate an isolated rollover"}, indent=2)
        )
        return 2
    try:
        state_path = resolve_state_path(
            repo_root=repo_root,
            state_root=state_root,
            supplied_state_file=args.state_file,
            default_path=default_state_path(agent, args.lineage_id) if args.lineage_id else None,
        )
    except ValueError as exc:
        print(json.dumps({"error": str(exc), "agent": agent}, indent=2))
        return 2
    state = load_state(state_path)
    state_error = state_error_payload(state, state_path, state_root)
    if state_error:
        print(json.dumps(state_error, indent=2))
        return 2
    if "cto_transfer" in (state.get("replacement") or {}):
        return _cto_refusal(ValueError("CTO_ROLLOVER_REQUIRES_DIRECTED_ADVANCE"))
    try:
        require_durable_handoff(state.get("replacement") or {}, state_root)
    except ValueError as exc:
        print(json.dumps({"error": str(exc), "state_file": rel(state_path, state_root)}, indent=2))
        return 2
    try:
        state, migrated = normalize_identity_state(state, agent=agent, now=utc_now())
        if migrated:
            write_rollover_state(state_path, state_root, state, already_locked=True)
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": f"task identity migration failed: {exc}"}, indent=2))
        return 2
    try:
        require_checkout_continuity(state.get("replacement") or {}, repo_root)
    except ValueError as exc:
        print(json.dumps({"error": str(exc), "state_file": rel(state_path, state_root)}, indent=2))
        return 2
    try:
        resumed = resume_state(
            state,
            rollover_id=args.rollover_id,
            replacement_thread_id=args.replacement_thread_id,
            now=utc_now(),
        )
    except ValueError as exc:
        print(json.dumps({"error": str(exc), "state_file": rel(state_path, state_root)}, indent=2))
        return 2
    write_rollover_state(state_path, state_root, resumed, already_locked=True)
    replacement = resumed["replacement"]
    print(
        json.dumps(
            {
                "agent": agent,
                "lineage_id": resumed.get("lineage_id"),
                "rollover_id": replacement["rollover_id"],
                "replacement_thread_id": replacement["resumed_thread_id"],
                "status": replacement["status"],
                "identity": replacement["identity"],
                "title_transition": replacement["title_transition"],
                "identity_receipt_file": replacement["identity_receipt_path"],
            },
            indent=2,
        )
    )
    return 0


def _wrapper_packet_context(
    args: argparse.Namespace,
) -> tuple[Path, str, Path, dict[str, Any], dict[str, Any]] | None:
    """Load one exact rollover packet for the compact replacement wrappers."""
    try:
        # A canonical packet lives in shared state. Its resume path owns the checkout check.
        repo_root, state_root = (resolve_roots(args.repo_root) if args.repo_root or args.state_file
                                 else (None, shared_state_root()))
        agent = normalize_agent_name(args.agent)
        if not args.lineage_id and not args.state_file:
            raise ValueError("--lineage-id or --state-file is required to locate an isolated rollover")
        state_path = resolve_state_path(
            repo_root=repo_root if repo_root is not None else state_root,
            state_root=state_root,
            supplied_state_file=args.state_file,
            default_path=default_state_path(agent, args.lineage_id) if args.lineage_id else None,
        )
        state = load_state(state_path)
        state_error = state_error_payload(state, state_path, state_root)
        if state_error:
            raise ValueError(str(state_error["error"]))
        replacement = state.get("replacement")
        if not isinstance(replacement, dict):
            raise ValueError("run prepare first")
        if args.rollover_id != replacement.get("rollover_id"):
            raise ValueError("--rollover-id does not match the isolated pending rollover")
        require_durable_handoff(replacement, state_root)
    except (OSError, ValueError) as exc:
        print(json.dumps({"error": str(exc)}, indent=2))
        return None
    return state_root, agent, state_path, state, replacement


def _derived_namespace(args: argparse.Namespace, **overrides: Any) -> argparse.Namespace:
    """Carry caller options into a sub-step, with explicit overrides taking precedence."""
    values = dict(vars(args))
    values.update(overrides)
    return argparse.Namespace(**values)


def cmd_bootstrap_replacement(args: argparse.Namespace) -> int:
    """Bind and resume the exact replacement after its handoff is available."""
    packet = _wrapper_packet_context(args)
    if packet is None:
        return 2
    _state_root, _agent, _state_path, state, replacement = packet
    if "cto_cancellation" in replacement:
        return cmd_advance_cto(_derived_namespace(
            args, lineage_id=state["lineage_id"], thread_id=args.replacement_thread_id, confirm=False,
        ))
    if "cto_transfer" in replacement:
        return _cto_refusal(ValueError("CTO_ROLLOVER_REQUIRES_DIRECTED_ADVANCE"))
    identity = replacement.get("identity") or {}
    already_resumed = (
        replacement.get("status") in {"resumed", "started"}
        and identity.get("replacement_task_id") == args.replacement_thread_id
        and replacement.get("resumed_thread_id") == args.replacement_thread_id
    )
    if not already_resumed:
        title_transition = replacement.get("title_transition") or {}
        if not title_transition.get("native_title_supported"):
            bind_args = _derived_namespace(
                args,
                repo_root=args.repo_root,
                agent=args.agent,
                lineage_id=args.lineage_id,
                state_file=args.state_file,
                rollover_id=args.rollover_id,
                replacement_task_id=args.replacement_thread_id,
                evidence=args.evidence,
            )
            if cmd_bind_replacement(bind_args) != 0:
                return 2
        resume_args = _derived_namespace(
            args,
            repo_root=args.repo_root,
            agent=args.agent,
            lineage_id=args.lineage_id,
            state_file=args.state_file,
            rollover_id=args.rollover_id,
            replacement_thread_id=args.replacement_thread_id,
        )
        if cmd_resume(resume_args) != 0:
            return 2
    packet = _wrapper_packet_context(args)
    if packet is None:
        return 2
    state_root, agent, state_path, state, replacement = packet
    print(
        json.dumps(
            {
                "status": "bootstrap_ready",
                "agent": agent,
                "lineage_id": state["lineage_id"],
                "rollover_id": replacement["rollover_id"],
                "state_file": rel(state_path, state_root),
                "handoff_path": replacement["handoff_path"],
                "bootstrap_prompt_path": replacement["bootstrap_prompt_path"],
            },
            indent=2,
        )
    )
    return 0


def cmd_confirm_replacement(args: argparse.Namespace) -> int:
    """Confirm the exact resumed replacement without a self-answered quiz."""
    packet = _wrapper_packet_context(args)
    if packet is None:
        return 2
    _state_root, agent, _state_path, state, replacement = packet
    if replacement.get("status") not in {"resumed", "started"}:
        print(json.dumps({"error": "bootstrap-replacement must resume this packet before confirmation"}, indent=2))
        return 2
    replacement_thread_id = (
        args.replacement_thread_id or replacement.get("resumed_thread_id") or replacement.get("thread_id")
    )
    if not isinstance(replacement_thread_id, str) or not replacement_thread_id.strip():
        print(json.dumps({"error": "bootstrap-replacement must resume this packet before confirmation"}, indent=2))
        return 2
    replacement_thread_id = replacement_thread_id.strip()
    resumed_thread_id = replacement.get("resumed_thread_id")
    if isinstance(resumed_thread_id, str) and resumed_thread_id != replacement_thread_id:
        print(
            json.dumps(
                {"error": "--replacement-thread-id does not match the thread that resumed this rollover"}, indent=2
            )
        )
        return 2
    if "cto_cancellation" in replacement:
        return cmd_advance_cto(_derived_namespace(
            args, lineage_id=state["lineage_id"], thread_id=replacement_thread_id, confirm=True,
        ))
    if "cto_transfer" in replacement:
        return _cto_refusal(ValueError("CTO_ROLLOVER_REQUIRES_DIRECTED_ADVANCE"))
    confirm_args = _derived_namespace(
        args,
        repo_root=args.repo_root,
        agent=agent,
        lineage_id=args.lineage_id,
        state_file=args.state_file,
        rollover_id=args.rollover_id,
        new_thread_id=replacement_thread_id,
        new_automation_id=args.new_automation_id,
        confirmed_by=args.confirmed_by,
        stream=getattr(args, "stream", None),
    )
    return cmd_confirm_started(confirm_args)


def cmd_check(args: argparse.Namespace) -> int:
    try:
        repo_root, state_root = resolve_roots(args.repo_root)
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, indent=2))
        return 2
    agent = normalize_agent_name(args.agent)
    if not args.lineage_id and not args.state_file:
        print(
            json.dumps({"error": "--lineage-id or --state-file is required to locate an isolated rollover"}, indent=2)
        )
        return 2
    try:
        state_path = resolve_state_path(
            repo_root=repo_root,
            state_root=state_root,
            supplied_state_file=args.state_file,
            default_path=default_state_path(agent, args.lineage_id) if args.lineage_id else None,
        )
    except ValueError as exc:
        print(json.dumps({"error": str(exc), "agent": agent}, indent=2))
        return 2
    state = load_state(state_path)
    facts, warnings = check_state(
        state,
        now=utc_now(),
        stale_after=timedelta(hours=args.stale_hours),
        context_percent=args.context_percent,
        context_threshold=args.context_threshold,
    )
    payload = {"agent": agent, "facts": facts, "warnings": warnings, "state_file": rel(state_path, state_root)}
    print(json.dumps(payload, indent=2))
    return 2 if warnings else 0


def cmd_audit(args: argparse.Namespace) -> int:
    audit = _begin_codex_audit(args)
    # Account homes come from the loader unless --codex-home names one.
    audit["monitor"] = gather_monitor_state(args.monitor_base_url) if args.include_monitor else "skipped"
    try:
        _, state_root = resolve_roots(args.repo_root)
        audit["task_identity"] = rollover_identity_snapshot(state_root)
    except ValueError as exc:
        audit["task_identity"] = {"error": str(exc)}
    print(json.dumps(audit, indent=2))
    return 0


class BundleReconcileRefused(ValueError):
    """A typed refusal at a reconciliation filesystem boundary."""

    def __init__(self, code: str, detail: str | None = None) -> None:
        self.code = code
        super().__init__(detail or code)


class _BundleReconcileTree:
    """Read-only rollover files pinned to no-follow directory descriptors.

    The legacy class name remains for the PreCompact reader. No archive
    production, transport or filesystem mutation is supported.
    """

    def __init__(
        self,
        state_root: Path,
        agent: str,
        lineage_id: str,
    ) -> None:
        self.state_root = state_root
        self.parts = (".agent", "thread-rollovers", agent, lineage_id)
        self.fds: list[int] = []
        self.fd_paths: dict[int, str] = {}
        self.root_fd: int | None = None
        self.lineage_fd: int | None = None

    def __enter__(self) -> _BundleReconcileTree:
        try:
            root = os.open(self.state_root, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY)
            self.fds.append(root)
            self.fd_paths[root] = ""
            self.root_fd = root
            for component in self.parts:
                try:
                    root = self.directory(root, component, "lineage_ancestor")
                except FileNotFoundError:
                    return self
            self.lineage_fd = root
            return self
        except BaseException as exc:
            try:
                self.__exit__(None, None, None)
            except BaseException as cleanup_exc:
                text = f"{type(cleanup_exc).__name__}: {cleanup_exc}"[:300]
                logging.getLogger(__name__).warning("bundle reconcile fd cleanup failed: %s", text)
                try:
                    exc.add_note(f"bundle reconcile fd cleanup failed: {text}")
                except BaseException as again:
                    logging.getLogger(__name__).warning(
                        "bundle reconcile fd cleanup failed: %s",
                        f"{type(again).__name__}: {again}"[:300],
                    )
            raise

    def __exit__(self, exc_type, exc, tb) -> None:
        # A failed body already has the error the caller needs. A close error
        # is logged and attached; it must not replace that error. A successful
        # body still raises the close error.
        cleanup_error: BaseException | None = None
        for fd in reversed(self.fds):
            self.fd_paths.pop(fd, None)
            try:
                os.close(fd)
            except BaseException as cleanup_exc:
                if cleanup_error is None:
                    cleanup_error = cleanup_exc
        self.fds.clear()
        if cleanup_error is None:
            return
        if exc is None:
            raise cleanup_error
        text = f"{type(cleanup_error).__name__}: {cleanup_error}"[:300]
        logging.getLogger(__name__).warning("bundle reconcile fd cleanup failed: %s", text)
        try:
            exc.add_note(f"bundle reconcile fd cleanup failed: {text}")
        except BaseException as again:
            logging.getLogger(__name__).warning(
                "bundle reconcile fd cleanup failed: %s",
                f"{type(again).__name__}: {again}"[:300],
            )

    def _child_relative(self, parent: int, name: str) -> str:
        parent_rel = self.fd_paths[parent]
        if parent_rel:
            return f"{parent_rel}/{name}"
        return name

    def directory(self, parent: int, name: str, kind: str) -> int:
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if stat.S_ISLNK(info.st_mode):
            raise BundleReconcileRefused(f"{kind}_symlink")
        if stat.S_ISFIFO(info.st_mode):
            raise BundleReconcileRefused("reconcile_fifo")
        if not stat.S_ISDIR(info.st_mode):
            raise BundleReconcileRefused(f"{kind}_not_directory")
        try:
            fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=parent)
        except OSError as exc:
            raise BundleReconcileRefused(f"{kind}_changed") from exc
        self.fds.append(fd)
        self.fd_paths[fd] = self._child_relative(parent, name)
        held = os.fstat(fd)
        if (held.st_dev, held.st_ino) != (info.st_dev, info.st_ino):
            raise BundleReconcileRefused(f"{kind}_changed")
        return fd

    @staticmethod
    def existing(parent: int, name: str) -> bytes | None:
        """Read a no-follow, single-link regular file in full."""
        try:
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return None
        if stat.S_ISFIFO(info.st_mode):
            raise BundleReconcileRefused("reconcile_fifo")
        if stat.S_ISLNK(info.st_mode):
            raise BundleReconcileRefused("reconcile_member_symlink")
        if info.st_nlink != 1:
            raise BundleReconcileRefused("reconcile_member_hardlink")
        if not stat.S_ISREG(info.st_mode):
            raise BundleReconcileRefused("reconcile_member_not_regular")
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
        with os.fdopen(fd, "rb") as handle:
            held = os.fstat(handle.fileno())
            if (held.st_dev, held.st_ino, held.st_nlink) != (info.st_dev, info.st_ino, 1):
                raise BundleReconcileRefused("reconcile_member_changed")
            return handle.read()


    def release(self, count: int) -> None:
        for fd in reversed(self.fds[count:]):
            self.fd_paths.pop(fd, None)
            os.close(fd)
        del self.fds[count:]


    @contextmanager
    def parent(self, path: str) -> Iterator[tuple[int, str]]:
        parts = _bundle_member_path(path).split("/")
        count = len(self.fds)
        root_fd = self.root_fd
        if root_fd is None:
            raise BundleReconcileRefused("reconcile_tree_unopened")
        parent = root_fd
        try:
            for component in parts[:-1]:
                parent = self.directory(parent, component, "install_dir")
            yield parent, parts[-1]
        finally:
            self.release(count)


    def read_path(self, path: str) -> bytes | None:
        try:
            with self.parent(path) as (parent, name):
                return self.existing(parent, name)
        except FileNotFoundError:
            return None


def rollover_identity_snapshot(state_root: Path, agent: str | None = None) -> dict[str, Any]:
    """Project identity from live leases without selecting, mutating, or maintaining a registry."""
    root = state_root / ".agent" / "thread-rollovers"
    candidates: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []
    excluded_terminal: list[dict[str, str]] = []
    paths = root.glob(f"{agent}/*/lease.json") if agent else root.glob("*/*/lease.json")
    for path in sorted(paths):
        lease_agent = path.parent.parent.name
        state = load_state(path)
        replacement, error = validate_live_lease(state, agent=lease_agent, state_path=path)
        if error:
            errors.append({"state_file": rel(path, state_root), "error": error})
            continue
        if replacement is not None and replacement.get("status") in {"pending_start", "resumed"}:
            lineage_id = state.get("lineage_id")
            rollover_id = replacement.get("rollover_id")
            candidate_agent = str(state.get("agent") or lease_agent)
            if lineage_id and rollover_id:
                try:
                    reg_path = task_family_rollover_registry.record_path(
                        state_root, agent=candidate_agent, lineage_id=lineage_id, rollover_id=rollover_id
                    )
                    if reg_path.is_file():
                        rec = task_family_rollover_registry.load_record(
                            state_root, agent=candidate_agent, lineage_id=lineage_id, rollover_id=rollover_id
                        )
                        rec_state = rec.get("state")
                        if task_family_rollover_registry.is_terminal_state(rec_state):
                            excluded_terminal.append(
                                {
                                    "agent": candidate_agent,
                                    "lineage_id": str(lineage_id),
                                    "rollover_id": str(rollover_id),
                                    "state": str(rec_state),
                                }
                            )
                            continue
                except Exception as exc:
                    errors.append({"state_file": rel(path, state_root), "error": f"registry load error: {exc}"})
            diagnostic = task_identity.candidate_diagnostic(
                state,
                replacement,
                state_file=rel(path, state_root),
            )
            diagnostic["agent"] = lease_agent
            candidates.append(diagnostic)
    out: dict[str, Any] = {
        "schema_version": "rollover-identity-snapshot.v1",
        "generated_at": isoformat_z(utc_now()),
        "candidate_count": len(candidates),
        "candidates": candidates,
        "errors": errors,
    }
    if excluded_terminal:
        out["excluded_terminal"] = excluded_terminal
    return out


def _skipped_foreign_lines(candidates: list[dict[str, Any]]) -> list[str]:
    """Render foreign packet diagnostics without executable adoption commands."""
    return [
        f"Skipped foreign candidate: owner={item['agent']} lineage_id={item['lineage_id']} "
        f"rollover_id={item['rollover_id']} stream={item['stream'] or 'unknown'} "
        f"task_family={item['task_family'] or 'unknown'} ({', '.join(item['mismatches'])})"
        for item in candidates
    ]


def render_session_start_context(
    candidate: dict[str, Any] | None,
    *,
    agent: str,
    current_thread_id: str,
    stream_id: str | None = None,
) -> str:
    """Render the only SessionStart handoff text; shell hooks never parse leases."""
    if candidate is None or candidate.get("status") == "none":
        # Cold-start canary minting retired (operator 2026-08-31): a no-packet
        # cold start orients from durable state; probes exist only for rollovers.
        lines = [
            "COLD START: NO LIVE THREAD ROLLOVER",
            "No eligible pending or resumed packet exists for this agent.",
            "Orient from durable project state with tool-backed reads before ordinary work.",
            "Do not invent a lineage_id or rollover_id; prepare creates both only when this thread later rolls over.",
            "Keep the primary checkout read-only and use a dispatch worktree for implementation.",
        ]
        if isinstance(candidate, dict):
            lines.extend(_skipped_foreign_lines(candidate.get("skipped_foreign", [])))
            for item in candidate.get("skipped_stale", []):
                lines.append(f"Pending packet predates lane handoff {item['newer_handoff']}; left unchanged.")
            superseded = candidate.get("skipped_superseded", [])
            if superseded:
                lines.append(
                    f"{len(superseded)} older packet(s) superseded by a later confirmed rollover; left unchanged."
                )
            if candidate.get("excluded_terminal"):
                lines.append(
                    "Excluded terminal rollover: "
                    + ", ".join(
                        f"{item['agent']}/{item['lineage_id']}/{item['rollover_id']} ({item['state']})"
                        for item in candidate["excluded_terminal"]
                    )
                )
            if candidate.get("registry_errors"):
                for err in candidate["registry_errors"]:
                    lines.append(f"Registry error: {err}")
        return "\n".join(lines)
    thread_id = current_thread_id or "<current-codex-thread-id>"
    # Commands locate the lease under the namespace that owns it. A provider
    # fallback packet (seat codex-atlas, packet under codex) is not under the
    # seat's own directory.
    agent = str(candidate.get("packet_agent") or agent)
    lineage_id = candidate["lineage_id"]
    rollover_id = candidate["rollover_id"]
    stream_arg = f" --stream {stream_id}" if stream_id else ""
    if candidate["status"] == "resumed":
        title = "RESUMED THREAD ROLLOVER DETECTED"
    else:
        title = "PENDING THREAD ROLLOVER DETECTED"
    lines = [title, f"Replacement generation: {candidate.get('generation', 'unknown')}", "```bash"]
    if candidate["status"] == "pending_start":
        lines.append(
            f".venv/bin/python -m {_PACKAGE}.thread_handoff bootstrap-replacement -a {agent} -l {lineage_id} -r {rollover_id} -t {thread_id} -e <binding>"
        )
    lines.extend(
        [
            f".venv/bin/python -m {_PACKAGE}.thread_handoff confirm-replacement -a {agent} -l {lineage_id} -r {rollover_id}{stream_arg}",
            "```",
            "Read the handoff before confirming; a lane reads its DB note (lane banner), never this packet. A different replacement ID fails closed.",
        ]
    )
    if candidate.get("excluded_terminal"):
        lines.append(
            "Excluded terminal rollover: "
            + ", ".join(
                f"{item['agent']}/{item['lineage_id']}/{item['rollover_id']} ({item['state']})"
                for item in candidate["excluded_terminal"]
            )
        )
    if candidate.get("registry_errors"):
        for err in candidate["registry_errors"]:
            lines.append(f"Registry error: {err}")
    lines.extend(_skipped_foreign_lines(candidate.get("skipped_foreign", [])))
    fallback = candidate.get("skipped_fallback", [])
    if fallback:
        lines.append(
            f"{len(fallback)} older packet(s) under the bare provider namespace left unchanged; "
            "the lane's own packet wins."
        )
    return "\n".join(lines)


def _candidate_task_family(state: dict[str, Any], replacement: dict[str, Any]) -> str:
    """Extract task_family from lease state / replacement identity blobs."""
    for blob in (replacement, state):
        if not isinstance(blob, dict):
            continue
        identity = blob.get("identity") or blob.get("task_identity") or {}
        if isinstance(identity, dict):
            family = str(identity.get("task_family") or "").strip().lower()
            if family:
                return family
        family = str(blob.get("task_family") or "").strip().lower()
        if family:
            return family
    return ""


MULTIPLE_PENDING_SESSION_START_HEADER = "MULTIPLE LIVE PENDING ROLLOVERS"


def _render_multiple_pending_session_start(
    *,
    agent: str,
    candidates: list[dict[str, Any]],
    task_family_filter: str,
    excluded_terminal: list[dict[str, str]] | None = None,
    registry_errors: list[str] | None = None,
    skipped_foreign: list[dict[str, Any]] | None = None,
) -> str:
    lines = [
        f"{MULTIPLE_PENDING_SESSION_START_HEADER} for agent `{agent}` (#5398 class).",
        "Do NOT cold-start. Do NOT pick by title or filesystem order.",
        f"Candidate count: {len(candidates)}.",
    ]
    if task_family_filter:
        lines.append(f"Task-family filter applied: `{task_family_filter}` (still ambiguous).")
    lines.append("")
    for i, cand in enumerate(candidates, start=1):
        lines.append(
            f"{i}. lineage_id={cand.get('lineage_id')} rollover_id={cand.get('rollover_id')} "
            f"family={cand.get('task_family')} title={cand.get('visible_title')!r}"
        )
        issue = cand.get("issue") or {}
        if isinstance(issue, dict) and issue.get("number"):
            lines.append(f"   issue=#{issue.get('number')} {issue.get('url') or ''}".rstrip())
        lines.append(
            f"   bind: .venv/bin/python -m {_PACKAGE}.thread_handoff bind-replacement "
            f"--agent {cand.get('packet_agent') or agent} --lineage-id {cand.get('lineage_id')} "
            f"--rollover-id {cand.get('rollover_id')} "
            f"--replacement-task-id <this-thread-id> --evidence <harness-binding>"
        )
        lines.append("")
    if excluded_terminal:
        lines.append(
            "Excluded terminal rollover: "
            + ", ".join(
                f"{item['agent']}/{item['lineage_id']}/{item['rollover_id']} ({item['state']})"
                for item in excluded_terminal
            )
        )
    if registry_errors:
        for err in registry_errors:
            lines.append(f"Registry error: {err}")
    lines.extend(_skipped_foreign_lines(skipped_foreign or []))
    lines.append(
        "Resolution: bind the exact candidate for THIS lane (or re-run detect with "
        "`--task-family <family>` / launch with `--epic <name>`)."
    )
    return "\n".join(lines)


def newer_lane_handoff(
    state_root: Path, *, agent: str, stream: str, prepared_at: str | None,
    packet_agent: str | None = None, lineage_id: str | None = None, rollover_id: str | None = None,
) -> str | None:
    """Find a newer durable lane handoff without disposing of the packet."""
    prepared = parse_iso_datetime(prepared_at)
    if prepared is None:
        raise ValueError("pending rollover requires a valid prepared_at for handoff comparison")
    candidates = set(_lane_handoff_candidates(state_root, stream)) if stream else set()
    candidates.add(default_handoff_path(agent).as_posix())
    imported_handoffs: dict[str, Any] = {}
    if packet_agent and lineage_id and rollover_id:
        receipt_path = f".agent/thread-rollovers/{packet_agent}/_bundle-receipts/{lineage_id}.json"
        try:
            with _BundleReconcileTree(state_root, packet_agent, lineage_id) as tree:
                payload = tree.read_path(receipt_path)
            receipt = json_depth.loads(payload, max_depth=512) if payload is not None else None
            if (
                isinstance(receipt, dict)
                and receipt.get("schema") == "rollover-bundle-receipt.v1"
                and receipt.get("agent") == packet_agent
                and receipt.get("lineage_id") == lineage_id
                and receipt.get("rollover_id") == rollover_id
                and receipt.get("stream_id") == stream
                and receipt.get("prepared_at") == prepared_at
                and isinstance(receipt.get("installed_handoffs"), dict)
            ):
                imported_handoffs = receipt["installed_handoffs"]
        except (OSError, ValueError):
            pass  # Unproven imports retain the ordinary stale-handoff check.
    newest: tuple[int, str] | None = None
    for relative in sorted(candidates):
        path = repo_local_path(state_root, Path(relative))
        if not path.is_file():
            continue
        info = path.stat()
        # Only this packet's unchanged imported inode is exempt. A later edit,
        # touch, replacement, or a different candidate still supersedes it.
        if not (state_root / relative).is_symlink() and imported_handoffs.get(relative) == {
            "device": info.st_dev, "inode": info.st_ino, "size": info.st_size,
            "mtime_ns": info.st_mtime_ns, "ctime_ns": info.st_ctime_ns,
        }:
            continue
        modified = int(info.st_mtime)
        # Tracked role routers are installed with a new checkout mtime. Use
        # their committed timestamp unless they have local edits.
        tracked = run_command(
            ["git", "ls-files", "--error-unmatch", "--", relative],
            cwd=state_root, timeout_s=10, env=git_environment(),
        )
        if tracked.returncode not in {0, 1, 128}:
            raise ValueError("cannot determine whether the lane handoff is tracked")
        if tracked.returncode == 0:
            dirty = run_command(
                ["git", "status", "--porcelain", "--", relative],
                cwd=state_root, timeout_s=10, env=git_environment(),
            )
            if dirty.returncode != 0:
                raise ValueError("cannot read lane handoff Git status")
            if not dirty.stdout:
                committed = run_command(
                    ["git", "log", "-1", "--format=%ct", "--", relative],
                    cwd=state_root, timeout_s=10, env=git_environment(),
                )
                if committed.returncode != 0 or not committed.stdout.strip().isdigit():
                    raise ValueError("cannot read lane handoff commit timestamp")
                modified = int(committed.stdout.strip())
        if modified > prepared.timestamp() and (newest is None or modified > newest[0]):
            newest = (modified, relative)
    return newest[1] if newest else None


def _packet_stream(state: dict[str, Any], replacement: dict[str, Any]) -> str:
    """Return the packet's ``epic:<n>`` stream, or "" when it names none."""
    identity = replacement.get("identity") or state.get("identity") or {}
    stream_epic = identity.get("stream_epic")
    return f"epic:{stream_epic}".lower() if stream_epic is not None else ""


def _record_confirmed_rollover(
    newest: dict[tuple[str, str], tuple[datetime, str, str]],
    state: dict[str, Any],
    replacement: dict[str, Any],
    scan_agent: str,
) -> None:
    """Keep the latest-prepared confirmed rollover per packet agent and stream."""
    stream = _packet_stream(state, replacement)
    prepared = parse_iso_datetime(replacement.get("prepared_at"))
    if not stream or prepared is None:
        return
    key = (str(state.get("agent") or scan_agent), stream)
    if key not in newest or prepared > newest[key][0]:
        newest[key] = (prepared, str(state.get("lineage_id")), str(replacement.get("rollover_id")))


def _split_superseded_candidates(
    live_leases: list[tuple[Path, dict[str, Any], dict[str, Any], str]],
    newest_confirmed: dict[tuple[str, str], tuple[datetime, str, str]],
    *,
    current_thread_id: str | None,
) -> tuple[list[tuple[Path, dict[str, Any], dict[str, Any], str]], list[dict[str, Any]]]:
    """Separate packets that a later confirmed rollover already replaced.

    A pending or resumed packet whose agent and stream have a confirmed rollover
    prepared after it is history, not a live candidate: the lineage moved on
    without confirming it (#12496). Its files stay unchanged; the thread-rollover
    archive path is the only way to retire them. A packet this thread resumed
    is always kept, so the exact binding still resolves.
    """
    kept: list[tuple[Path, dict[str, Any], dict[str, Any], str]] = []
    superseded: list[dict[str, Any]] = []
    for lease in live_leases:
        _, state, replacement, scan_agent = lease
        packet_agent = str(state.get("agent") or scan_agent)
        newer = newest_confirmed.get((packet_agent, _packet_stream(state, replacement)))
        prepared = parse_iso_datetime(replacement.get("prepared_at"))
        bound_here = bool(current_thread_id) and replacement.get("resumed_thread_id") == current_thread_id
        if newer is None or prepared is None or bound_here or prepared >= newer[0]:
            kept.append(lease)
            continue
        superseded.append(
            {
                "agent": packet_agent,
                "lineage_id": state.get("lineage_id"),
                "rollover_id": replacement.get("rollover_id"),
                "status": replacement.get("status"),
                "superseded_by": {"lineage_id": newer[1], "rollover_id": newer[2]},
            }
        )
    return kept, superseded


def cto_rollover_stream() -> str:
    from lu_machinery.orchestration.issue_stream_audit import load_registry

    return f"epic:{load_registry()['epics'][0]}"


def _cto_refusal(exc: BaseException) -> int:
    from lu_machinery.session_supervisor import CtoDesignationRefused

    reason = exc.code if isinstance(exc, CtoDesignationRefused) else str(exc)
    if not re.fullmatch(r"CTO_(?:ROLLOVER|DESIGNATION|CODEX)_[A-Z_]+", reason):
        reason = "CTO_ROLLOVER_STATE_UNVERIFIED"
    print(json.dumps({"status": "blocked", "error_code": reason}))
    return 2


def _require_cto_designation(
    *,
    provider: str | None = None,
    expected_revision: int | None = None,
    expected_digest: str | None = None,
    require_confirmed: bool = False,
    check_enabled: bool = True,
) -> dict[str, Any]:
    from lu_machinery.session_supervisor import resolve_cto_designation

    return resolve_cto_designation(
        provider=provider,
        expected_revision=expected_revision,
        expected_digest=expected_digest,
        require_confirmed=require_confirmed,
        check_enabled=check_enabled,
    )


def _cto_cfg_dir_from_host() -> Path | None:
    from lu_machinery.session_supervisor import (
        _validated_policy_paths,
        cto_start_policy,
        default_cto_start_wrapper,
    )

    try:
        policy = cto_start_policy(default_cto_start_wrapper())
        _repo, cfg = _validated_policy_paths(policy)
        return cfg
    except (OSError, RuntimeError, ValueError):
        return None


@contextmanager
def _try_cto_start_lock(cfg: Path, refusal_code: str) -> Iterator[None]:
    """Acquire ``CFG/start.lock`` non-blocking before ``.cto-rollover.lock`` when the seat is absent."""
    from lu_machinery.common.safe_open import UnsafeEntryError, safe_open_below
    from lu_machinery.common.safe_unit_install import InstallError, open_unit_dir

    try:
        dir_fd = open_unit_dir(cfg)
    except InstallError as exc:
        raise ValueError(refusal_code) from exc
    if dir_fd is None:
        raise ValueError(refusal_code)
    fd: int | None = None
    try:
        try:
            fd = safe_open_below(dir_fd, "start.lock", os.O_RDWR | os.O_CREAT, 0o600, blocking=False)
        except (OSError, UnsafeEntryError) as exc:
            raise ValueError(refusal_code) from exc
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError(refusal_code) from exc
        yield
    finally:
        if fd is not None:
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
        os.close(dir_fd)


def _check_legacy_claude_account(cfg: Path, expected_account: str) -> None:
    """Block bootstrap if legacy ``claude-account`` is a symlink, corrupt or disagrees."""
    from lu_machinery.common.safe_open import UnsafeEntryError, safe_open_below
    from lu_machinery.common.safe_unit_install import InstallError, open_unit_dir

    try:
        dir_fd = open_unit_dir(cfg)
    except InstallError as exc:
        raise ValueError("CTO_DESIGNATION_LEGACY_ACCOUNT_INVALID") from exc
    if dir_fd is None:
        return
    try:
        try:
            fd = safe_open_below(dir_fd, "claude-account", os.O_RDONLY, blocking=False)
        except FileNotFoundError:
            return
        except (OSError, UnsafeEntryError) as exc:
            raise ValueError("CTO_DESIGNATION_LEGACY_ACCOUNT_INVALID") from exc
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read(64)
    finally:
        os.close(dir_fd)
    try:
        value = raw.decode("ascii").strip()
    except UnicodeDecodeError as exc:
        raise ValueError("CTO_DESIGNATION_LEGACY_ACCOUNT_INVALID") from exc
    if value not in {"a", "b"} or value != expected_account:
        raise ValueError("CTO_DESIGNATION_LEGACY_ACCOUNT_INVALID")


def _assert_active_cto_source_lease_in_authority(
    connection: sqlite3.Connection,
    *,
    stream: str,
    source_generation: int,
    source_lease_digest: str,
    expected_provider: str,
) -> None:
    """Verify the exact active CTO source lease inside Monitor's SQLite BEGIN IMMEDIATE fence."""
    from lu_machinery.session_streams.model import parse_timestamp
    from lu_machinery.session_streams.store import SessionStreamStore
    from lu_machinery.session_supervisor.remote import lease_digest

    row = connection.execute(
        "SELECT lease.*, session.state AS session_state FROM stream_leases AS lease "
        "JOIN sessions AS session ON session.stream_id = lease.stream_id AND session.session_id = lease.session_id "
        "WHERE lease.stream_id = ?",
        (stream,),
    ).fetchone()
    if row is None or row["state"] != "active" or row["session_state"] not in {"open", "rolling"}:
        raise ValueError("CTO_DESIGNATION_SOURCE_LEASE_UNVERIFIED")
    lease = SessionStreamStore._lease_from_row(row)
    if parse_timestamp(lease.expires_at) <= utc_now():
        raise ValueError("CTO_DESIGNATION_SOURCE_LEASE_UNVERIFIED")
    if lease.generation != source_generation or lease_digest(lease) != source_lease_digest:
        raise ValueError("CTO_DESIGNATION_STALE_GENERATION")
    _assert_monitor_holder_matches_provider(
        {
            "holder": {
                "agent": lease.holder.agent,
                "harness": lease.holder.harness,
                "task_id": lease.holder.task_id,
            }
        },
        expected_provider,
    )


def _write_cto_designation_atomic(
    cfg: Path,
    record: Mapping[str, Any],
    *,
    create_only: bool = False,
    source_fence: tuple[Path, str, int, str, str] | None = None,
) -> None:
    """Atomically write ``cto-designation.v1.json`` with mode 0600 inside symlink-free ``cfg``.

    When ``source_fence`` is supplied (``state_root, stream, source_generation,
    source_lease_digest, expected_provider``), the payload is staged and fsynced first,
    then the final lease check and atomic ``os.replace`` execute inside Monitor's SQLite
    ``BEGIN IMMEDIATE`` transaction so no exact-envelope Monitor release (current or
    prior release) can commit between them.
    """
    from lu_machinery.common.safe_unit_install import InstallError, open_unit_dir
    from lu_machinery.session_streams.db import (
        DEFAULT_RELATIVE_DATABASE,
        SessionStreamDatabase,
        SessionStreamDatabaseError,
    )
    from lu_machinery.session_supervisor import CTO_DESIGNATION_FILENAME

    try:
        dir_fd = open_unit_dir(cfg)
    except InstallError as exc:
        raise ValueError("CTO_DESIGNATION_UNSAFE_FILE") from exc
    if dir_fd is None:
        raise ValueError("CTO_DESIGNATION_POLICY_UNVERIFIED")
    temporary = f".{CTO_DESIGNATION_FILENAME}.{uuid.uuid4().hex[:16]}.tmp"
    staged = False
    try:
        if create_only:
            try:
                info = os.stat(CTO_DESIGNATION_FILENAME, dir_fd=dir_fd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                if not stat.S_ISREG(info.st_mode):
                    raise ValueError("CTO_DESIGNATION_UNSAFE_FILE")
                raise ValueError("CTO_DESIGNATION_ALREADY_EXISTS")
        payload = json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8") + b"\n"
        try:
            fd = os.open(
                temporary,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
                0o600,
                dir_fd=dir_fd,
            )
            staged = True
            with os.fdopen(fd, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fchmod(handle.fileno(), 0o600)
                os.fsync(handle.fileno())
        except OSError as exc:
            raise ValueError("CTO_DESIGNATION_WRITE_FAILED") from exc

        if source_fence is None:
            try:
                os.replace(temporary, CTO_DESIGNATION_FILENAME, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                staged = False
            except OSError as exc:
                raise ValueError("CTO_DESIGNATION_WRITE_FAILED") from exc
        else:
            fence_state_root, stream, source_generation, source_lease_digest, expected_provider = source_fence
            db_path = fence_state_root / DEFAULT_RELATIVE_DATABASE
            db_parents = (
                fence_state_root / ".agent",
                fence_state_root / ".agent" / "session-streams",
                fence_state_root / ".agent" / "session-streams" / "v1",
                db_path,
            )
            if any(part.is_symlink() for part in db_parents) or not db_path.is_file():
                raise ValueError("CTO_DESIGNATION_SOURCE_LEASE_UNVERIFIED")
            try:
                conn = SessionStreamDatabase(db_path).connect(now=utc_now())
            except (SessionStreamDatabaseError, sqlite3.Error, OSError) as exc:
                raise ValueError("CTO_DESIGNATION_SOURCE_LEASE_UNVERIFIED") from exc
            try:
                try:
                    conn.execute("BEGIN IMMEDIATE")
                except sqlite3.Error as exc:
                    raise ValueError("CTO_DESIGNATION_SOURCE_LEASE_UNVERIFIED") from exc
                _assert_active_cto_source_lease_in_authority(
                    conn,
                    stream=stream,
                    source_generation=source_generation,
                    source_lease_digest=source_lease_digest,
                    expected_provider=expected_provider,
                )
                try:
                    os.replace(temporary, CTO_DESIGNATION_FILENAME, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
                    staged = False
                except OSError as exc:
                    raise ValueError("CTO_DESIGNATION_WRITE_FAILED") from exc
            finally:
                with suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                conn.close()
        with suppress(OSError):
            os.fsync(dir_fd)
    finally:
        if staged:
            with suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=dir_fd)
        os.close(dir_fd)


def _assert_monitor_holder_matches_provider(lease: Mapping[str, Any], provider: str) -> None:
    holder = lease.get("holder")
    if not isinstance(holder, dict):
        raise ValueError("CTO_DESIGNATION_SOURCE_LEASE_UNVERIFIED")
    expected_harness = "codex-cli" if provider == "codex" else "claude-code"
    if holder.get("agent") != provider or holder.get("harness") != expected_harness:
        raise ValueError("CTO_DESIGNATION_SOURCE_LEASE_UNVERIFIED")
    if provider == "codex" and holder.get("task_id") != "launcher-codex-cto":
        raise ValueError("CTO_DESIGNATION_SOURCE_LEASE_UNVERIFIED")


_CLAUDE_BOOTSTRAP_OVERRIDE_VARS = frozenset({
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_DEFAULT_FABLE_MODEL",
    "CLAUDE_CODE_SUBAGENT_MODEL",
    "CLAUDE_CODE_EFFORT_LEVEL",
    "CLAUDE_CODE_USE_BEDROCK",
    "CLAUDE_CODE_USE_VERTEX",
    "CLAUDE_CODE_USE_FOUNDRY",
    "CLAUDE_CODE_USE_MANTLE",
    "CLAUDE_CODE_USE_ANTHROPIC_AWS",
})
_CODEX_BOOTSTRAP_OVERRIDE_VARS = frozenset({
    "OPENAI_API_KEY",
    "CODEX_API_KEY",
    "CODEX_ACCESS_TOKEN",
    "OPENAI_BASE_URL",
})


def _canonical_real_dir(raw: Any) -> Path | None:
    if not isinstance(raw, str) or not raw.startswith("/"):
        return None
    try:
        resolved = Path(raw).resolve(strict=True)
    except OSError:
        return None
    return resolved if resolved.is_dir() else None


def _expected_incumbent_account_dir(policy: Mapping[str, str], provider: str, account: str) -> Path:
    from lu_machinery.agent_runtime.codex_accounts import CodexAccountRefused, codex_account_home

    try:
        if provider == "claude":
            key = f"ACCOUNT_{account.upper()}"
            resolved = Path(policy[key]).resolve(strict=True)
        else:
            resolved = codex_account_home(account).resolve(strict=True)
    except (KeyError, OSError, ValueError, CodexAccountRefused) as exc:
        raise ValueError("CTO_DESIGNATION_INCUMBENT_UNVERIFIED") from exc
    if not resolved.is_dir():
        raise ValueError("CTO_DESIGNATION_INCUMBENT_UNVERIFIED")
    return resolved


def _capsule_matches_live_lease(capsule: Mapping[str, Any], current_lease: Mapping[str, Any]) -> bool:
    from lu_machinery.session_supervisor.remote import envelope_digest

    if (
        capsule.get("stream_id") != current_lease.get("stream_id")
        or not isinstance(capsule.get("session_id"), str)
        or not isinstance(capsule.get("lease_id"), str)
        or not isinstance(capsule.get("agent"), str)
        or not isinstance(capsule.get("harness"), str)
        or not isinstance(capsule.get("instance_id"), str)
        or type(capsule.get("process_id")) is not int
    ):
        return False
    generation = capsule.get("generation")
    fencing_token = capsule.get("fencing_token")
    if generation is None:
        generation = current_lease.get("generation")
    elif generation != current_lease.get("generation"):
        return False
    if fencing_token is None:
        fencing_token = current_lease.get("fencing_token")
    elif current_lease.get("fencing_token") is not None and fencing_token != current_lease.get("fencing_token"):
        return False
    if type(generation) is not int or type(fencing_token) is not int:
        return False
    raw_holder = current_lease.get("holder")
    current_holder: Mapping[str, Any] = raw_holder if isinstance(raw_holder, Mapping) else {}
    holder_kind = capsule.get("holder_kind") or current_holder.get("holder_kind") or "process"
    host_id = capsule.get("host_id") if "host_id" in capsule else current_holder.get("host_id")
    envelope = {
        "stream_id": capsule["stream_id"],
        "session_id": capsule["session_id"],
        "lease_id": capsule["lease_id"],
        "generation": generation,
        "fencing_token": fencing_token,
        "holder": {
            "agent": capsule["agent"],
            "harness": capsule["harness"],
            "instance_id": capsule["instance_id"],
            "task_id": capsule.get("task_id"),
            "process_id": capsule["process_id"],
            "holder_kind": holder_kind,
            "host_id": host_id,
        },
    }
    try:
        return bool(envelope_digest(envelope) == current_lease["lease_digest"])
    except (KeyError, TypeError, ValueError):
        return False


def _is_provider_argv(argv: Sequence[str], provider: str) -> bool:
    if not argv:
        return False
    base0 = Path(argv[0]).name.lower()
    if base0 == provider:
        return True
    if len(argv) >= 2 and base0.startswith(("node", "python")):
        return provider in Path(argv[1]).name.lower()
    return False


def _parse_session_lease_env_file(path: Path, *, my_uid: int) -> dict[str, str] | None:
    try:
        if any(parent.is_symlink() for parent in (path.parent, path.parent.parent)):
            return None
        info = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_uid != my_uid or (info.st_mode & 0o022) != 0:
        return None
    try:
        raw = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    parsed: dict[str, str] = {}
    for line in raw.splitlines():
        text = line.strip()
        if not text or text.startswith("#"):
            continue
        try:
            tokens = shlex.split(text)
        except ValueError:
            continue
        if len(tokens) == 2 and tokens[0] == "export" and "=" in tokens[1]:
            key, val = tokens[1].split("=", 1)
            parsed[key] = val
    return parsed or None


def _child_pids_for(parent_pid: int, *, my_uid: int) -> list[int]:
    children: list[int] = []
    proc_root = Path("/proc")
    try:
        entries = list(proc_root.iterdir())
    except OSError:
        return children
    ppid_prefix = f"PPid:\t{parent_pid}"
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == parent_pid:
            continue
        try:
            if os.stat(entry).st_uid != my_uid:
                continue
            status_text = (entry / "status").read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if any(line.strip() == ppid_prefix for line in status_text.splitlines()):
            children.append(pid)
    return children


def _single_cli_option(argv: Sequence[str], flags: tuple[str, ...]) -> str | None:
    values: list[str] = []
    idx = 1
    while idx < len(argv):
        arg = argv[idx]
        if arg == "--":
            break
        matched = False
        for flag in flags:
            if arg == flag and idx + 1 < len(argv):
                values.append(argv[idx + 1])
                idx += 2
                matched = True
                break
            prefix = f"{flag}="
            if arg.startswith(prefix):
                values.append(arg[len(prefix):])
                idx += 1
                matched = True
                break
        if not matched:
            idx += 1
    return values[0] if len(values) == 1 else None


def _codex_cli_reasoning_effort(argv: Sequence[str]) -> str | None:
    values: list[str] = []
    idx = 1
    while idx < len(argv):
        arg = argv[idx]
        if arg == "--":
            break
        raw_opt: str | None = None
        if arg in {"-c", "--config"} and idx + 1 < len(argv):
            raw_opt = argv[idx + 1]
            idx += 2
        elif arg.startswith("--config="):
            raw_opt = arg[len("--config="):]
            idx += 1
        else:
            idx += 1
            continue
        if raw_opt and raw_opt.startswith("model_reasoning_effort="):
            val = raw_opt[len("model_reasoning_effort="):].strip()
            if len(val) >= 2 and val[0] == val[-1] and val[0] in {'"', "'"}:
                val = val[1:-1]
            values.append(val)
    return values[0] if len(values) == 1 else None


def _verify_bootstrap_incumbent_tuple(
    *,
    state_root: Path,
    policy: Mapping[str, str],
    current_lease: Mapping[str, Any],
    provider: str,
    account: str,
    model: str,
    effort: str,
) -> None:
    """Verify live incumbent (provider, account, model, effort) bound to lease generation and digest."""
    from lu_machinery.session_streams.hooks import lease_from_environment
    from lu_machinery.session_supervisor.remote import lease_digest

    expected_dir = _expected_incumbent_account_dir(policy, provider, account)
    expected_harness = "codex-cli" if provider == "codex" else "claude-code"
    my_uid = os.geteuid()
    proven_launcher_pids: list[int] = []

    # Source A: sealed 0600 session capsule bound to the exact lease_digest (Card A launchers),
    # and prior-release capsules (owner-writable-only) to recover the proven launcher PID on upgrade.
    stream_safe = str(current_lease["stream_id"]).replace(":", "-").replace(" ", "-")
    agent_dir = state_root / ".agent"
    capsules_root = agent_dir / "session-capsules"
    capsule_dir = capsules_root / stream_safe
    if (
        capsule_dir.is_dir()
        and not agent_dir.is_symlink()
        and not capsules_root.is_symlink()
        and not capsule_dir.is_symlink()
    ):
        for entry in sorted(capsule_dir.glob("*.json"), reverse=True):
            try:
                info = os.lstat(entry)
            except OSError:
                continue
            if not stat.S_ISREG(info.st_mode) or info.st_uid != my_uid or (info.st_mode & 0o022) != 0:
                continue
            try:
                capsule = json_depth.loads(entry.read_bytes(), max_depth=64)
            except (OSError, ValueError, RecursionError):
                continue
            if not isinstance(capsule, dict) or not _capsule_matches_live_lease(capsule, current_lease):
                continue
            has_tuple = any(
                capsule.get(field) is not None
                for field in ("model", "effort", "account", "claude_config_dir", "codex_home")
            )
            if has_tuple and (info.st_mode & 0o077) == 0:
                if (
                    capsule.get("agent") != provider
                    or capsule.get("harness") != expected_harness
                    or capsule.get("model") != model
                    or capsule.get("effort") != effort
                ):
                    raise ValueError("CTO_DESIGNATION_INCUMBENT_MISMATCH")
                if provider == "claude":
                    if (
                        _canonical_real_dir(capsule.get("claude_config_dir")) != expected_dir
                        or (capsule.get("account") is not None and capsule.get("account") != account)
                    ):
                        raise ValueError("CTO_DESIGNATION_INCUMBENT_MISMATCH")
                else:
                    if (
                        capsule.get("account") != account
                        or _canonical_real_dir(capsule.get("codex_home")) != expected_dir
                    ):
                        raise ValueError("CTO_DESIGNATION_INCUMBENT_MISMATCH")
                return
            if not has_tuple:
                cap_pid = capsule.get("process_id")
                if type(cap_pid) is int and cap_pid > 1 and cap_pid not in proven_launcher_pids:
                    proven_launcher_pids.append(cap_pid)

    # Also check workspace session-lease.env written by prior launchers (verified against lease_digest).
    repo_raw = policy.get("REPO")
    if isinstance(repo_raw, str) and repo_raw.startswith("/"):
        receipt_env = _parse_session_lease_env_file(
            Path(repo_raw) / ".claude" / "epics-epic" / "session-lease.env", my_uid=my_uid,
        )
        if receipt_env is not None:
            raw_holder = current_lease.get("holder")
            current_holder: Mapping[str, Any] = raw_holder if isinstance(raw_holder, Mapping) else {}
            if "LU_MONITOR_HOST_ID" not in receipt_env and isinstance(current_holder.get("host_id"), str):
                receipt_env = {**receipt_env, "LU_MONITOR_HOST_ID": current_holder["host_id"]}
            try:
                rec_lease = lease_from_environment(receipt_env)
            except (KeyError, TypeError, ValueError):
                rec_lease = None
            if (
                rec_lease is not None
                and rec_lease.stream_id == current_lease["stream_id"]
                and rec_lease.generation == current_lease["generation"]
                and lease_digest(rec_lease) == current_lease["lease_digest"]
                and type(rec_lease.holder.process_id) is int
                and rec_lease.holder.process_id > 1
                and rec_lease.holder.process_id not in proven_launcher_pids
            ):
                proven_launcher_pids.append(rec_lease.holder.process_id)

    holder = current_lease.get("holder")
    holder_pid = holder.get("process_id") if isinstance(holder, dict) else None
    if type(holder_pid) is int and holder_pid > 1 and holder_pid not in proven_launcher_pids:
        proven_launcher_pids.append(holder_pid)

    # Source B: inspect live same-UID provider process (direct child of the proven launcher PID,
    # or the launcher PID itself) whose own /proc/<pid>/environ proves current_lease["lease_digest"].
    for launcher_pid in proven_launcher_pids:
        candidate_pids = [*_child_pids_for(launcher_pid, my_uid=my_uid), launcher_pid]
        for cand_pid in candidate_pids:
            proc_dir = Path("/proc") / str(cand_pid)
            try:
                if os.stat(proc_dir).st_uid != my_uid:
                    continue
                raw_env = (proc_dir / "environ").read_bytes()
                raw_cmd = (proc_dir / "cmdline").read_bytes()
            except OSError:
                continue
            proc_env: dict[str, str] = {}
            for chunk in raw_env.split(b"\x00"):
                if b"=" in chunk:
                    k_bytes, v_bytes = chunk.split(b"=", 1)
                    proc_env[k_bytes.decode("utf-8", errors="surrogateescape")] = v_bytes.decode(
                        "utf-8", errors="surrogateescape"
                    )
            argv = [
                part.decode("utf-8", errors="surrogateescape")
                for part in raw_cmd.split(b"\x00")
                if part
            ]
            if not _is_provider_argv(argv, provider):
                continue
            try:
                env_lease = lease_from_environment(proc_env)
            except (KeyError, TypeError, ValueError):
                continue
            if (
                env_lease.stream_id != current_lease["stream_id"]
                or env_lease.generation != current_lease["generation"]
                or lease_digest(env_lease) != current_lease["lease_digest"]
            ):
                continue
            if provider == "claude":
                if (
                    any(proc_env.get(var) for var in _CLAUDE_BOOTSTRAP_OVERRIDE_VARS)
                    or _canonical_real_dir(proc_env.get("CLAUDE_CONFIG_DIR")) != expected_dir
                    or _single_cli_option(argv, ("--model", "-m")) != model
                    or _single_cli_option(argv, ("--effort",)) != effort
                ):
                    raise ValueError("CTO_DESIGNATION_INCUMBENT_MISMATCH")
            else:
                if (
                    any(proc_env.get(var) for var in _CODEX_BOOTSTRAP_OVERRIDE_VARS)
                    or _canonical_real_dir(proc_env.get("CODEX_HOME")) != expected_dir
                    or _single_cli_option(argv, ("--model", "-m")) != model
                    or _codex_cli_reasoning_effort(argv) != effort
                ):
                    raise ValueError("CTO_DESIGNATION_INCUMBENT_MISMATCH")
            return

    raise ValueError("CTO_DESIGNATION_INCUMBENT_UNVERIFIED")


def set_cto_designation(
    *,
    state_root: Path,
    provider: str,
    account: str,
    model: str,
    effort: str,
    approval_ref: str,
    source_generation: int,
    source_lease_digest: str,
    expected_revision: int | None = None,
    bootstrap: bool = False,
    rollback: bool = False,
    source_provider: str | None = None,
    source_account: str | None = None,
    source_model: str | None = None,
    source_effort: str | None = None,
    source_tuple_digest: str | None = None,
    wrapper: Path | None = None,
) -> dict[str, Any]:
    """Authorized single compare-and-swap writer for private ``cto-designation.v1.json``."""
    from lu_machinery.session_streams.model import parse_timestamp
    from lu_machinery.session_supervisor import (
        _CTO_HEX64_RE,
        CTO_APPROVAL_REF_RE,
        CTO_DESIGNATION_SCHEMA_VERSION,
        _validated_policy_paths,
        cto_designation_digest,
        cto_start_policy,
        cto_tuple_digest,
        default_cto_start_wrapper,
        read_cto_designation_file,
        validate_cto_designation_record,
        validate_cto_tuple,
    )
    from lu_machinery.session_supervisor.remote import RemoteEpicClient

    if bootstrap and rollback:
        raise ValueError("CTO_DESIGNATION_ARGUMENTS_INVALID")
    if bootstrap and expected_revision not in (None, 0):
        raise ValueError("CTO_DESIGNATION_ARGUMENTS_INVALID")
    if not bootstrap and (type(expected_revision) is not int or expected_revision < 1):
        raise ValueError("CTO_DESIGNATION_ARGUMENTS_INVALID")
    if not isinstance(approval_ref, str) or not CTO_APPROVAL_REF_RE.fullmatch(approval_ref):
        raise ValueError("CTO_DESIGNATION_APPROVAL_INVALID")
    if type(source_generation) is not int or source_generation < 1:
        raise ValueError("CTO_DESIGNATION_STALE_GENERATION")
    if not isinstance(source_lease_digest, str) or not _CTO_HEX64_RE.fullmatch(source_lease_digest):
        raise ValueError("CTO_DESIGNATION_SOURCE_LEASE_UNVERIFIED")
    canonical_state = shared_state_root().resolve()
    if state_root.resolve() != canonical_state:
        raise ValueError("CTO_DESIGNATION_STATE_ROOT_MISMATCH")
    state_root = canonical_state

    wrapper_path = default_cto_start_wrapper() if wrapper is None else wrapper
    try:
        policy = cto_start_policy(wrapper_path)
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError("CTO_DESIGNATION_POLICY_UNVERIFIED") from exc
    _repo, cfg = _validated_policy_paths(policy)
    stream = cto_rollover_stream()

    target_provider, target_account, target_model, target_effort = validate_cto_tuple(
        provider, account, model, effort, policy=policy, check_enabled=True,
    )
    target_digest = cto_tuple_digest(target_provider, target_account, target_model, target_effort)

    take_start_lock = False
    if rollback:
        try:
            peek_lease = RemoteEpicClient().stream(stream, digest_limit=0).get("lease")
        except (OSError, RuntimeError, ValueError) as exc:
            raise ValueError("CTO_DESIGNATION_SOURCE_LEASE_UNVERIFIED") from exc
        if not isinstance(peek_lease, dict):
            raise ValueError("CTO_DESIGNATION_SOURCE_LEASE_UNVERIFIED")
        take_start_lock = peek_lease.get("state") != "active"

    lock_path = state_root / ".agent" / "thread-rollovers" / ".cto-rollover.lock"
    with ExitStack() as stack:
        if take_start_lock:
            stack.enter_context(_try_cto_start_lock(cfg, "CTO_DESIGNATION_START_IN_PROGRESS"))
        stack.enter_context(task_family_advisory_lock(lock_path))

        try:
            current_lease = RemoteEpicClient().stream(stream, digest_limit=0).get("lease")
        except (OSError, RuntimeError, ValueError) as exc:
            raise ValueError("CTO_DESIGNATION_SOURCE_LEASE_UNVERIFIED") from exc
        if not isinstance(current_lease, dict) or current_lease.get("stream_id") != stream:
            raise ValueError("CTO_DESIGNATION_SOURCE_LEASE_UNVERIFIED")
        live_gen = current_lease.get("generation")
        live_digest = current_lease.get("lease_digest")
        live_state = current_lease.get("state")
        if type(live_gen) is not int or live_gen < 1 or not isinstance(live_digest, str):
            raise ValueError("CTO_DESIGNATION_SOURCE_LEASE_UNVERIFIED")

        now_iso = isoformat_z(utc_now())

        if bootstrap:
            if _pending_cto_rollovers(state_root):
                raise ValueError("CTO_DESIGNATION_PACKET_PENDING")
            if live_state != "active" or parse_timestamp(current_lease["expires_at"]) <= utc_now():
                raise ValueError("CTO_DESIGNATION_SOURCE_LEASE_UNVERIFIED")
            if live_gen != source_generation or live_digest != source_lease_digest:
                raise ValueError("CTO_DESIGNATION_STALE_GENERATION")
            _assert_monitor_holder_matches_provider(current_lease, target_provider)
            if target_provider == "claude":
                _check_legacy_claude_account(cfg, target_account)
            _verify_bootstrap_incumbent_tuple(
                state_root=state_root,
                policy=policy,
                current_lease=current_lease,
                provider=target_provider,
                account=target_account,
                model=target_model,
                effort=target_effort,
            )
            source_obj = {
                "provider": target_provider,
                "account": target_account,
                "model": target_model,
                "effort": target_effort,
                "tuple_digest": target_digest,
                "stream_generation": source_generation,
                "stream_lease_digest": source_lease_digest,
            }
            record: dict[str, Any] = {
                "schema_version": CTO_DESIGNATION_SCHEMA_VERSION,
                "revision": 1,
                "stream_id": stream,
                "provider": target_provider,
                "account": target_account,
                "model": target_model,
                "effort": target_effort,
                "approval_ref": approval_ref,
                "state": "confirmed",
                "updated_at": now_iso,
                "confirmed_generation": source_generation,
                "rollback_of_revision": None,
                "source": source_obj,
                "tuple_digest": target_digest,
            }
            record["designation_digest"] = cto_designation_digest(record)
            validate_cto_designation_record(record, policy=policy, expected_stream=stream, check_enabled=True)
            _write_cto_designation_atomic(
                cfg,
                record,
                create_only=True,
                source_fence=(state_root, stream, source_generation, source_lease_digest, target_provider),
            )
            return record

        existing = read_cto_designation_file(cfg, policy=None, expected_stream=stream, check_enabled=False)
        if existing["revision"] != expected_revision:
            raise ValueError("CTO_DESIGNATION_STALE_REVISION")

        if rollback:
            if existing["state"] != "pending_transfer":
                raise ValueError("CTO_DESIGNATION_ROLLBACK_NOT_PENDING")
            orig_source = existing["source"]
            if target_digest != orig_source["tuple_digest"]:
                raise ValueError("CTO_DESIGNATION_SOURCE_MISMATCH")
            if source_tuple_digest is not None and source_tuple_digest != orig_source["tuple_digest"]:
                raise ValueError("CTO_DESIGNATION_SOURCE_MISMATCH")
            if (
                source_generation != orig_source["stream_generation"]
                or source_lease_digest != orig_source["stream_lease_digest"]
            ):
                raise ValueError("CTO_DESIGNATION_STALE_GENERATION")
            if live_gen > source_generation:
                raise ValueError("CTO_ROLLOVER_STREAM_ADVANCED")
            if live_gen != source_generation or live_digest != source_lease_digest:
                raise ValueError("CTO_DESIGNATION_SOURCE_LEASE_UNVERIFIED")
            if not take_start_lock and live_state != "active":
                raise ValueError("CTO_DESIGNATION_STATE_CHANGED")
            pending = _pending_cto_rollovers(state_root)
            if live_state == "active":
                if parse_timestamp(current_lease["expires_at"]) <= utc_now():
                    raise ValueError("CTO_DESIGNATION_SOURCE_LEASE_UNVERIFIED")
                _assert_monitor_holder_matches_provider(current_lease, target_provider)
                if pending:
                    raise ValueError("CTO_DESIGNATION_PACKET_PENDING")
            elif live_state in {"released", "expired"}:
                if len(pending) > 1:
                    raise ValueError("CTO_ROLLOVER_AMBIGUOUS")
                if len(pending) == 1:
                    _slot, _pstate, preplacement, _pfp = pending[0]
                    if preplacement["status"] != "pending_start" or preplacement.get("cto_destination") is not None:
                        raise ValueError("CTO_ROLLOVER_ALREADY_BOUND")
                    if "cto_cancellation" not in preplacement:
                        raise ValueError("CTO_DESIGNATION_PACKET_NOT_CANCELLED")
                    ptransfer = preplacement["cto_transfer"]
                    if (
                        ptransfer.get("designation_revision") != expected_revision
                        or _cto_destination(preplacement)[0] != CTO_ROLLOVER_SLOTS[target_provider][0]
                    ):
                        raise ValueError("CTO_DESIGNATION_SOURCE_MISMATCH")
            else:
                raise ValueError("CTO_DESIGNATION_SOURCE_LEASE_UNVERIFIED")

            record = {
                "schema_version": CTO_DESIGNATION_SCHEMA_VERSION,
                "revision": existing["revision"] + 1,
                "stream_id": stream,
                "provider": target_provider,
                "account": target_account,
                "model": target_model,
                "effort": target_effort,
                "approval_ref": approval_ref,
                "state": "confirmed",
                "updated_at": now_iso,
                "confirmed_generation": source_generation,
                "rollback_of_revision": existing["revision"],
                "source": dict(orig_source),
                "tuple_digest": target_digest,
            }
            record["designation_digest"] = cto_designation_digest(record)
            validate_cto_designation_record(record, policy=policy, expected_stream=stream, check_enabled=True)
            _write_cto_designation_atomic(
                cfg,
                record,
                source_fence=(
                    (state_root, stream, source_generation, source_lease_digest, target_provider)
                    if live_state == "active"
                    else None
                ),
            )
            return record

        # Ordinary live CAS from a confirmed seat to a different target tuple.
        if existing["state"] != "confirmed":
            raise ValueError("CTO_DESIGNATION_TRANSFER_IN_PROGRESS")
        if _pending_cto_rollovers(state_root):
            raise ValueError("CTO_DESIGNATION_PACKET_PENDING")
        if target_digest == existing["tuple_digest"]:
            raise ValueError("CTO_DESIGNATION_UNCHANGED")
        for supplied, expected_val in (
            (source_provider, existing["provider"]),
            (source_account, existing["account"]),
            (source_model, existing["model"]),
            (source_effort, existing["effort"]),
            (source_tuple_digest, existing["tuple_digest"]),
        ):
            if supplied is not None and supplied != expected_val:
                raise ValueError("CTO_DESIGNATION_SOURCE_MISMATCH")
        if (
            source_provider is None
            or source_account is None
            or source_model is None
            or source_effort is None
        ):
            raise ValueError("CTO_DESIGNATION_SOURCE_MISMATCH")
        if live_state != "active" or parse_timestamp(current_lease["expires_at"]) <= utc_now():
            raise ValueError("CTO_DESIGNATION_SOURCE_LEASE_UNVERIFIED")
        if (
            live_gen != source_generation
            or live_digest != source_lease_digest
            or live_gen < existing["confirmed_generation"]
        ):
            raise ValueError("CTO_DESIGNATION_STALE_GENERATION")
        _assert_monitor_holder_matches_provider(current_lease, existing["provider"])
        _verify_bootstrap_incumbent_tuple(
            state_root=state_root,
            policy=policy,
            current_lease=current_lease,
            provider=existing["provider"],
            account=existing["account"],
            model=existing["model"],
            effort=existing["effort"],
        )

        source_obj = {
            "provider": existing["provider"],
            "account": existing["account"],
            "model": existing["model"],
            "effort": existing["effort"],
            "tuple_digest": existing["tuple_digest"],
            "stream_generation": source_generation,
            "stream_lease_digest": source_lease_digest,
        }
        record = {
            "schema_version": CTO_DESIGNATION_SCHEMA_VERSION,
            "revision": existing["revision"] + 1,
            "stream_id": stream,
            "provider": target_provider,
            "account": target_account,
            "model": target_model,
            "effort": target_effort,
            "approval_ref": approval_ref,
            "state": "pending_transfer",
            "updated_at": now_iso,
            "confirmed_generation": None,
            "rollback_of_revision": None,
            "source": source_obj,
            "tuple_digest": target_digest,
        }
        record["designation_digest"] = cto_designation_digest(record)
        validate_cto_designation_record(record, policy=policy, expected_stream=stream, check_enabled=True)
        _write_cto_designation_atomic(
            cfg,
            record,
            source_fence=(state_root, stream, source_generation, source_lease_digest, existing["provider"]),
        )
        return record


def cmd_cto_designation_set(args: argparse.Namespace) -> int:
    try:
        _, state_root = _resolve_cto_roots(args.repo_root)
        record = set_cto_designation(
            state_root=state_root,
            provider=args.provider,
            account=args.account,
            model=args.model,
            effort=args.effort,
            approval_ref=args.approval_ref,
            source_generation=args.source_generation,
            source_lease_digest=args.source_lease_digest,
            expected_revision=args.expected_revision,
            bootstrap=args.bootstrap,
            rollback=args.rollback,
            source_provider=args.source_provider,
            source_account=args.source_account,
            source_model=args.source_model,
            source_effort=args.source_effort,
            source_tuple_digest=args.source_tuple_digest,
        )
    except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
        return _cto_refusal(exc)
    print(json.dumps(record, ensure_ascii=False, sort_keys=True))
    return 0


def cmd_cto_designation_show(args: argparse.Namespace) -> int:
    try:
        resolved = _require_cto_designation(
            provider=args.provider,
            expected_revision=args.expected_revision,
            expected_digest=args.expected_digest,
            require_confirmed=args.require_confirmed,
        )
    except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
        return _cto_refusal(exc)
    public = {key: value for key, value in resolved.items() if key not in {"account_dir", "policy"}}
    print(json.dumps(public, ensure_ascii=False, sort_keys=True))
    return 0


def _current_cto_stream_lease(harness: str) -> Lease:
    from lu_machinery.session_streams.hooks import lease_from_environment
    from lu_machinery.session_streams.model import parse_timestamp
    from lu_machinery.session_supervisor.remote import RemoteEpicClient

    try:
        lease = lease_from_environment()
        if (
            os.environ.get("SESSION_SEAT") != "cto"
            or os.environ.get("SESSION_EPIC") != "epics"
            or os.environ.get("LEARN_UKRAINIAN_DISPATCH_TASK_ID")
            or lease.stream_id != cto_rollover_stream()
            or lease.holder.harness != harness
            or lease.holder.agent != ("codex" if harness == "codex-cli" else "claude")
            or (harness == "codex-cli" and lease.holder.task_id != "launcher-codex-cto")
            or lease.generation < 1
        ):
            raise ValueError
        current = RemoteEpicClient().stream(lease.stream_id, digest_limit=1)["lease"]
        if (
            current["state"] != "active"
            or current["stream_id"] != lease.stream_id
            or current["lease_digest"] != lease_digest(lease)
            or parse_timestamp(current["expires_at"]) <= utc_now()
        ):
            raise ValueError
    except (IndexError, KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
        raise ValueError("CTO_ROLLOVER_STREAM_LEASE_UNVERIFIED") from exc
    return lease


def _require_cto_thread_lease(state_root: Path, slot: str, thread_id: str) -> int:
    record, error = _read_lease_json(repo_local_path(state_root, default_thread_lease_path(slot)))
    if (
        error or record is None or record.get("state") != "held"
        or record.get("agent") != slot or record.get("owner_thread_id") != thread_id
        or not thread_id or type(generation := record.get("generation")) is not int or generation < 1
    ):
        raise ValueError("CTO_ROLLOVER_THREAD_LEASE_UNVERIFIED")
    return generation


def _require_cto_native_identity(harness: str, thread_id: str) -> None:
    if harness == "claude-code":
        if os.environ.get("LEARN_UKRAINIAN_SESSION_ID") != thread_id:
            raise ValueError("CTO_ROLLOVER_NATIVE_ID_UNVERIFIED")
        return
    from lu_machinery.session_supervisor import codex_cto_hook_identity

    try:
        codex_cto_hook_identity({
            "session_id": thread_id, "hook_event_name": "PreToolUse",
            "cwd": os.environ.get("LC_SESSION_ROOT"), "model": "gpt-6.3-astra",
        }, "PreToolUse")
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError("CTO_ROLLOVER_NATIVE_ID_UNVERIFIED") from exc


def _require_cto_note(
    note_id: str,
    predecessor: str,
    generation: int,
    provider: str,
    designation_revision: int,
    target_tuple_digest: str,
    *,
    require_newest: bool = True,
) -> dict[str, object]:
    from lu_machinery.session_canary.handoff_select import (
        read_handoff_note_by_id,
        read_newest_handoff_note,
    )

    if not _CTO_NOTE_ID.fullmatch(note_id):
        raise ValueError("CTO_ROLLOVER_NOTE_UNVERIFIED")
    note = (
        read_newest_handoff_note("cto")
        if require_newest
        else read_handoff_note_by_id("cto", note_id, allow_superseded=True)
    )
    if note is None or note.get("id") != note_id:
        raise ValueError("CTO_ROLLOVER_NOTE_UNVERIFIED")
    lines = str(note["statement"]).splitlines()
    fields = {
        "Predecessor thread: ": predecessor,
        "Stream generation: ": str(generation),
        "Destination provider: ": provider,
        "Designation revision: ": str(designation_revision),
        "Target digest: ": target_tuple_digest,
    }
    if any([line for line in lines if line.startswith(prefix)] != [prefix + value] for prefix, value in fields.items()):
        raise ValueError("CTO_ROLLOVER_NOTE_MISMATCH")
    tokens = [line.removeprefix("Handoff token: ") for line in lines if line.startswith("Handoff token: ")]
    if len(tokens) != 1 or not re.fullmatch(r"[a-zA-Z0-9._-]{1,128}", tokens[0]):
        raise ValueError("CTO_ROLLOVER_NOTE_MISMATCH")
    return note


def _cto_note_sha(note: Mapping[str, object]) -> str:
    return hashlib.sha256(json.dumps(
        [note["id"], note["created_utc"], note["statement"]], ensure_ascii=False
    ).encode()).hexdigest()


def _cto_transfer_receipt(state: dict[str, Any], replacement: dict[str, Any], agent: str) -> str:
    transfer = replacement.get("cto_transfer")
    if not isinstance(transfer, dict):
        raise ValueError("CTO_ROLLOVER_TRANSFER_INVALID")
    target = (transfer.get("target_slot"), transfer.get("target_harness"))
    source = (agent, transfer.get("source_harness"))
    predecessor = (state.get("active") or {}).get("thread_id")
    if (
        source not in CTO_ROLLOVER_SLOTS.values() or target not in CTO_ROLLOVER_SLOTS.values()
        or transfer.get("source_slot") != agent or transfer.get("predecessor_thread_id") != predecessor
        or not isinstance(predecessor, str) or not predecessor
        or transfer.get("stream") != cto_rollover_stream() or transfer["stream"] != _packet_stream(state, replacement)
        or type(transfer.get("source_generation")) is not int or transfer["source_generation"] < 1
        or not isinstance(transfer.get("source_lease_digest"), str)
        or not re.fullmatch(r"[a-f0-9]{64}", transfer["source_lease_digest"])
        or not isinstance(transfer.get("note_id"), str) or not _CTO_NOTE_ID.fullmatch(transfer["note_id"])
        or not isinstance(transfer.get("note_sha256"), str) or not re.fullmatch(r"[a-f0-9]{64}", transfer["note_sha256"])
        or type(transfer.get("designation_revision")) is not int or transfer["designation_revision"] < 1
        or not isinstance(transfer.get("designation_digest"), str)
        or not re.fullmatch(r"[a-f0-9]{64}", transfer["designation_digest"])
        or not isinstance(transfer.get("target_tuple_digest"), str)
        or not re.fullmatch(r"[a-f0-9]{64}", transfer["target_tuple_digest"])
        or not isinstance(transfer.get("source_tuple_digest"), str)
        or not re.fullmatch(r"[a-f0-9]{64}", transfer["source_tuple_digest"])
        or replacement.get("native_lifecycle") is not None
    ):
        raise ValueError("CTO_ROLLOVER_TRANSFER_INVALID")
    identity = task_identity.validate_identity(replacement.get("identity") or {})
    transition = task_identity.validate_title_transition(replacement.get("title_transition") or {}, identity)
    if transition["native_title_supported"] or identity["predecessor_task_id"] != predecessor:
        raise ValueError("CTO_ROLLOVER_TRANSFER_INVALID")
    if (
        type(replacement.get("generation")) is not int
        or type(state["active"].get("generation")) is not int
        or replacement["generation"] != state["active"]["generation"] + 1
        or (replacement["status"] == "pending_start" and replacement.get("cto_destination") is not None)
    ):
        raise ValueError("CTO_ROLLOVER_TRANSFER_INVALID")
    binding = [
        replacement["lineage_id"], replacement["rollover_id"], replacement["generation"],
        replacement["source_checkout"]["full_head"], transfer,
    ]
    receipt = hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()
    if "cto_cancellation" not in replacement:
        return receipt
    cancellation = replacement["cto_cancellation"]
    if (
        not isinstance(cancellation, dict) or cancellation.get("transfer_receipt") != receipt
        or parse_iso_datetime(cancellation.get("cancelled_at")) is None
    ):
        raise ValueError("CTO_ROLLOVER_CANCELLATION_INVALID")
    binding.append(cancellation)
    return hashlib.sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()


def _cto_destination(replacement: dict[str, Any]) -> tuple[str, str]:
    transfer = replacement["cto_transfer"]
    prefix = "source" if "cto_cancellation" in replacement else "target"
    return transfer[f"{prefix}_slot"], transfer[f"{prefix}_harness"]


def _pending_cto_rollovers(
    state_root: Path, *, receipt: str = "", thread_id: str = "",
) -> list[tuple[str, dict[str, Any], dict[str, Any], str]]:
    candidates = []
    for slot, _ in CTO_ROLLOVER_SLOTS.values():
        base = state_root / default_state_path(slot, "_").parent.parent
        try:
            lineages = sorted(base.iterdir())
        except FileNotFoundError:
            continue
        for lineage in lineages:
            if not lineage.name.startswith("lineage-"):
                continue
            path = lineage / "lease.json"
            state = load_state(path)
            if state_error_payload(state, path, state_root):
                raise ValueError("CTO_ROLLOVER_PACKET_UNREADABLE")
            raw = state.get("replacement")
            if not isinstance(raw, dict) or "cto_transfer" not in raw:
                continue
            if raw.get("status") == "started" and (not receipt or not thread_id or raw.get("thread_id") != thread_id):
                continue
            replacement, error = validate_live_lease(state, agent=slot, state_path=path)
            if error or replacement is None:
                raise ValueError("CTO_ROLLOVER_PACKET_INVALID")
            fingerprint = _cto_transfer_receipt(state, replacement, slot)
            if replacement["status"] in {"pending_start", "resumed"} or (
                receipt and receipt == fingerprint and thread_id and replacement.get("thread_id") == thread_id
            ):
                ids = {"agent": slot, "lineage_id": state["lineage_id"], "rollover_id": replacement["rollover_id"]}
                registry_path = task_family_rollover_registry.record_path(state_root, **ids)
                if registry_path.exists():
                    registry = task_family_rollover_registry.load_record(state_root, **ids)
                    if replacement["status"] != "started" and task_family_rollover_registry.is_terminal_state(
                        registry["state"]
                    ):
                        raise ValueError("CTO_ROLLOVER_PACKET_TERMINAL")
                candidates.append((slot, state, replacement, fingerprint))
    return candidates


def _check_cto_note(transfer: dict[str, Any]) -> None:
    provider = "codex" if transfer["target_harness"] == "codex-cli" else "claude"
    note = _require_cto_note(
        transfer["note_id"],
        transfer["predecessor_thread_id"],
        transfer["source_generation"],
        provider,
        transfer["designation_revision"],
        transfer["target_tuple_digest"],
        require_newest=False,
    )
    if _cto_note_sha(note) != transfer["note_sha256"]:
        raise ValueError("CTO_ROLLOVER_NOTE_CHANGED")


def _assert_transfer_matches_designation(replacement: Mapping[str, Any], designation: Mapping[str, Any]) -> None:
    transfer = replacement["cto_transfer"]
    if "cto_cancellation" not in replacement:
        if (
            transfer["designation_revision"] != designation["revision"]
            or transfer["designation_digest"] != designation["designation_digest"]
            or transfer["target_tuple_digest"] != designation["tuple_digest"]
        ):
            raise ValueError("CTO_ROLLOVER_DESIGNATION_MISMATCH")
        return
    if designation["state"] != "confirmed" or designation["tuple_digest"] != transfer["source_tuple_digest"]:
        raise ValueError("CTO_ROLLOVER_DESIGNATION_MISMATCH")
    cross_tuple = transfer["source_tuple_digest"] != transfer["target_tuple_digest"]
    if cross_tuple and designation["revision"] <= transfer["designation_revision"]:
        raise ValueError("CTO_ROLLOVER_DESIGNATION_MISMATCH")
    if not cross_tuple and designation["revision"] < transfer["designation_revision"]:
        raise ValueError("CTO_ROLLOVER_DESIGNATION_MISMATCH")


def _detect_cto_transfer(args: argparse.Namespace, state_root: Path) -> int | None:
    try:
        slot, _ = CTO_ROLLOVER_SLOTS[args.cto_target]
        stream = cto_rollover_stream()
        args.stream = args.stream or stream
        if args.agent != slot or args.stream != stream:
            raise ValueError("CTO_ROLLOVER_DESTINATION_UNVERIFIED")
        reconcile_cancelled = bool(getattr(args, "reconcile_cancelled", False))
        designation: dict[str, Any] | None = None
        if not reconcile_cancelled:
            exp_rev = getattr(args, "cto_designation_revision", None)
            exp_dig = getattr(args, "cto_designation_digest", None)
            if exp_rev is None and args.current_thread_id and os.environ.get("CTO_DESIGNATION_REVISION"):
                raw_rev = os.environ["CTO_DESIGNATION_REVISION"]
                if not re.fullmatch(r"[1-9][0-9]*", raw_rev):
                    raise ValueError("CTO_DESIGNATION_REVISION_INVALID")
                exp_rev = int(raw_rev)
            if exp_dig is None and args.current_thread_id and os.environ.get("CTO_DESIGNATION_DIGEST"):
                exp_dig = os.environ["CTO_DESIGNATION_DIGEST"]
            designation = _require_cto_designation(
                provider=args.cto_target,
                expected_revision=exp_rev,
                expected_digest=exp_dig,
            )
        expected = args.cto_receipt or ""
        candidates = _pending_cto_rollovers(state_root, receipt=expected, thread_id=args.current_thread_id)
        if not candidates and not expected:
            if reconcile_cancelled:
                raise ValueError("CTO_ROLLOVER_PACKET_INVALID")
            assert designation is not None
            if designation["state"] == "pending_transfer":
                raise ValueError("CTO_ROLLOVER_TRANSFER_REQUIRED")
            if args.cto_target == "claude" and not args.current_thread_id:
                # The established Claude SessionStart path owns undirected packets.
                print(
                    json.dumps(
                        {
                            "agent": args.agent,
                            "status": "none",
                            "designation_revision": designation["revision"],
                            "designation_digest": designation["designation_digest"],
                            "target_tuple_digest": designation["tuple_digest"],
                        }
                    )
                )
                return 0
            return None
        if len(candidates) != 1:
            raise ValueError("CTO_ROLLOVER_AMBIGUOUS" if candidates else "CTO_ROLLOVER_RECEIPT_MISMATCH")
        source, state, replacement, receipt = candidates[0]
        transfer = replacement["cto_transfer"]
        if reconcile_cancelled and "cto_cancellation" not in replacement:
            raise ValueError("CTO_ROLLOVER_NOT_CANCELLED")
        if _cto_destination(replacement)[0] != slot:
            raise ValueError("CTO_ROLLOVER_WRONG_DESTINATION")
        if (expected or args.current_thread_id) and expected != receipt:
            raise ValueError("CTO_ROLLOVER_RECEIPT_MISMATCH")
        if args.current_thread_id and (
            args.current_thread_id == transfer["predecessor_thread_id"]
            or replacement.get("resumed_thread_id") not in (None, args.current_thread_id)
        ):
            raise ValueError("CTO_ROLLOVER_THREAD_MISMATCH")
        if replacement["status"] == "resumed" and not args.current_thread_id:
            raise ValueError("CTO_ROLLOVER_ALREADY_BOUND")
        if designation is not None:
            _assert_transfer_matches_designation(replacement, designation)
        _check_cto_note(transfer)
        require_durable_handoff(replacement, state_root)
    except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
        return _cto_refusal(exc)
    payload: dict[str, Any] = {
        "status": "directed", "packet_agent": source, "lineage_id": state["lineage_id"],
        "rollover_id": replacement["rollover_id"], "generation": replacement["generation"],
        "cto_receipt": receipt, "note_id": transfer["note_id"],
        "source_provider": "codex" if source == "codex-epics" else "claude",
        "source_generation": transfer["source_generation"],
        "source_lease_digest": transfer["source_lease_digest"],
        "designation_revision": designation["revision"] if designation is not None else transfer["designation_revision"],
        "designation_digest": designation["designation_digest"] if designation is not None else transfer["designation_digest"],
        "target_tuple_digest": designation["tuple_digest"] if designation is not None else transfer["target_tuple_digest"],
    }
    if "cto_cancellation" in replacement:
        payload["cto_cancelled"] = True
        if reconcile_cancelled:
            payload["original_transfer_receipt"] = replacement["cto_cancellation"]["transfer_receipt"]
            payload["source_tuple_digest"] = transfer["source_tuple_digest"]
    print(render_cto_session_start(payload, args.current_thread_id) if args.format == "session-start" else json.dumps(payload))
    return 0


def render_cto_session_start(payload: Mapping[str, Any], thread_id: str) -> str:
    selector = (f"--agent {payload['packet_agent']} --lineage-id {payload['lineage_id']} "
                f"--rollover-id {payload['rollover_id']}")
    thread = shlex.quote(thread_id) if thread_id else "<SessionStart-ID>"
    handoff = (
        f"CTO DIRECTED ROLLOVER {payload['lineage_id']} / {payload['rollover_id']}.\n"
        f"Read tracker handoff_note {payload['note_id']} and follow thread-rollover before driving.\n"
    )
    if payload.get("cto_cancelled"):
        command = f'"$LEARN_UKRAINIAN_PYTHON" -I -m {_PACKAGE}.thread_handoff'
        return (handoff + "Transfer cancelled. Resume from the source provider's admitted session.\n"
                f"{command} bootstrap-replacement {selector} -t {thread} -e SessionStart\n"
                f"{command} confirm-replacement {selector}")
    return handoff + f"Use advance-cto {selector} --thread-id {thread}."


def cmd_cancel_cto(args: argparse.Namespace) -> int:
    from lu_machinery.session_supervisor.remote import RemoteEpicClient

    try:
        _, state_root = _resolve_cto_roots(args.repo_root)
        path = repo_local_path(state_root, default_state_path(args.agent, args.lineage_id))
        if not path.is_file():
            raise ValueError("CTO_ROLLOVER_PACKET_INVALID")
        stream = cto_rollover_stream()
        cfg = _cto_cfg_dir_from_host()
        take_start_lock = False
        if cfg is not None:
            peek = RemoteEpicClient().stream(stream, digest_limit=0).get("lease")
            if isinstance(peek, dict) and peek.get("state") != "active":
                take_start_lock = True
        with ExitStack() as stack:
            if take_start_lock and cfg is not None:
                stack.enter_context(_try_cto_start_lock(cfg, "CTO_ROLLOVER_START_IN_PROGRESS"))
            stack.enter_context(
                task_family_advisory_lock(state_root / ".agent" / "thread-rollovers" / ".cto-rollover.lock")
            )
            stack.enter_context(task_family_advisory_lock(path.parent / ".native-intent.lock"))

            state = load_state(path)
            replacement, error = validate_live_lease(state, agent=args.agent, state_path=path)
            if (
                error or replacement is None or replacement["lineage_id"] != args.lineage_id
                or replacement["rollover_id"] != args.rollover_id or replacement["generation"] != args.generation
            ):
                raise ValueError("CTO_ROLLOVER_PACKET_INVALID")
            if "cto_transfer" not in replacement:
                raise ValueError("CTO_ROLLOVER_TRANSFER_INVALID")
            if replacement["status"] != "pending_start" or any(
                replacement.get(key) is not None for key in ("thread_id", "resumed_thread_id", "cto_destination")
            ) or replacement["identity"]["replacement_task_id"] is not None:
                raise ValueError("CTO_ROLLOVER_ALREADY_BOUND")
            receipt = _cto_transfer_receipt(state, replacement, args.agent)
            if "cto_cancellation" in replacement:
                raise ValueError("CTO_ROLLOVER_ALREADY_CANCELLED")
            transfer = replacement["cto_transfer"]
            current = RemoteEpicClient().stream(transfer["stream"], digest_limit=0)["lease"]
            if not isinstance(current, dict) or current.get("stream_id") != transfer["stream"] or type(current.get("generation")) is not int:
                raise ValueError("CTO_ROLLOVER_STATE_UNVERIFIED")
            if not take_start_lock and cfg is not None and current.get("state") != "active":
                raise ValueError("CTO_ROLLOVER_STATE_CHANGED")
            if current["generation"] > transfer["source_generation"]:
                raise ValueError("CTO_ROLLOVER_STREAM_ADVANCED")
            if (current["generation"] != transfer["source_generation"]
                    or current["lease_digest"] != transfer["source_lease_digest"]
                    or current["state"] not in {"active", "released", "expired"}):
                raise ValueError("CTO_ROLLOVER_STATE_UNVERIFIED")
            cancellation = {"cancelled_at": isoformat_z(utc_now()), "transfer_receipt": receipt}
            replacement["cto_cancellation"] = cancellation
            state["replacement"] = replacement
            write_json_atomic(path, state)
    except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
        return _cto_refusal(exc)
    print(json.dumps({
        "status": "cancelled", "agent": args.agent, "lineage_id": args.lineage_id,
        "rollover_id": args.rollover_id, "generation": args.generation, "receipt": cancellation,
    }))
    return 0


def cmd_advance_cto(args: argparse.Namespace) -> int:
    from lu_machinery.session_supervisor import (
        CTO_DESIGNATION_SCHEMA_VERSION,
        cto_designation_digest,
        validate_cto_designation_record,
    )

    try:
        repo_root, state_root = _resolve_cto_roots(args.repo_root)
        path = repo_local_path(state_root, default_state_path(args.agent, args.lineage_id))
        with (
            task_family_advisory_lock(state_root / ".agent" / "thread-rollovers" / ".cto-rollover.lock"),
            task_family_advisory_lock(path.parent / ".native-intent.lock"),
        ):
            state = load_state(path)
            replacement, error = validate_live_lease(state, agent=args.agent, state_path=path)
            if error or replacement is None or replacement.get("rollover_id") != args.rollover_id:
                raise ValueError("CTO_ROLLOVER_PACKET_INVALID")
            receipt = _cto_transfer_receipt(state, replacement, args.agent)
            if receipt != os.environ.get(CTO_ROLLOVER_RECEIPT_ENV):
                raise ValueError("CTO_ROLLOVER_RECEIPT_MISMATCH")
            transfer = replacement["cto_transfer"]
            slot, harness = _cto_destination(replacement)
            provider = "codex" if harness == "codex-cli" else "claude"
            exp_rev: int | None = None
            if os.environ.get("CTO_DESIGNATION_REVISION"):
                raw_rev = os.environ["CTO_DESIGNATION_REVISION"]
                if not re.fullmatch(r"[1-9][0-9]*", raw_rev):
                    raise ValueError("CTO_DESIGNATION_REVISION_INVALID")
                exp_rev = int(raw_rev)
            exp_dig = os.environ.get("CTO_DESIGNATION_DIGEST") or None
            designation = _require_cto_designation(
                provider=provider,
                expected_revision=exp_rev,
                expected_digest=exp_dig,
            )
            _assert_transfer_matches_designation(replacement, designation)
            _check_cto_note(transfer)
            require_checkout_continuity(replacement, repo_root)
            require_durable_handoff(replacement, state_root)
            lease = _current_cto_stream_lease(harness)
            if lease.generation <= transfer["source_generation"]:
                raise ValueError("CTO_ROLLOVER_STALE_GENERATION")
            thread_id = args.thread_id
            if transfer["predecessor_thread_id"] == thread_id:
                raise ValueError("CTO_ROLLOVER_THREAD_MISMATCH")
            _require_cto_native_identity(harness, thread_id)
            thread_generation = _require_cto_thread_lease(state_root, slot, thread_id)
            destination = {
                "thread_id": thread_id, "thread_generation": thread_generation,
                "stream_generation": lease.generation, "stream_lease_id": lease.lease_id,
            }
            if replacement["status"] != "pending_start" and replacement.get("cto_destination") != destination:
                raise ValueError("CTO_ROLLOVER_DESTINATION_CHANGED")
            if replacement["status"] == "resumed" and replacement.get("resumed_thread_id") != thread_id:
                raise ValueError("CTO_ROLLOVER_DESTINATION_CHANGED")
            if replacement["status"] == "started" and replacement.get("thread_id") != thread_id:
                raise ValueError("CTO_ROLLOVER_DESTINATION_CHANGED")
            now = utc_now()
            if replacement["status"] == "pending_start":
                if args.confirm:
                    raise ValueError("CTO_ROLLOVER_RESUME_REQUIRED")
                identity, transition = task_identity.bind_replacement(
                    replacement["identity"], replacement["title_transition"],
                    replacement_task_id=thread_id, evidence="Exact destination CTO launch lease and native thread.",
                    now=isoformat_z(now),
                )
                replacement.update(identity=identity, title_transition=transition, cto_destination=destination)
                state["replacement"] = replacement
                state = resume_state(state, rollover_id=args.rollover_id, replacement_thread_id=thread_id, now=now)
                write_rollover_state(path, state_root, state, already_locked=True)
            elif not args.confirm and replacement["status"] == "started" and designation["state"] == "pending_transfer":
                raise ValueError("CTO_ROLLOVER_CONFIRM_REQUIRED")
            elif args.confirm and replacement["status"] in {"resumed", "started"}:
                if replacement["status"] == "resumed":
                    state = confirm_started(
                        state, new_thread_id=thread_id, new_automation_id=None, confirmed_by=provider, now=now,
                    )
                    write_rollover_state(path, state_root, state, already_locked=True)
                if designation["state"] == "pending_transfer":
                    confirmed_record = {
                        "schema_version": CTO_DESIGNATION_SCHEMA_VERSION,
                        "revision": designation["revision"],
                        "stream_id": designation["stream_id"],
                        "provider": designation["provider"],
                        "account": designation["account"],
                        "model": designation["model"],
                        "effort": designation["effort"],
                        "approval_ref": designation["approval_ref"],
                        "state": "confirmed",
                        "updated_at": isoformat_z(now),
                        "confirmed_generation": lease.generation,
                        "rollback_of_revision": designation["rollback_of_revision"],
                        "source": designation["source"],
                        "tuple_digest": designation["tuple_digest"],
                    }
                    confirmed_record["designation_digest"] = cto_designation_digest(confirmed_record)
                    validate_cto_designation_record(
                        confirmed_record,
                        policy=designation["policy"],
                        expected_stream=designation["stream_id"],
                        check_enabled=True,
                    )
                    _write_cto_designation_atomic(Path(designation["policy"]["CFG"]), confirmed_record)
    except (KeyError, OSError, RuntimeError, TypeError, ValueError) as exc:
        return _cto_refusal(exc)
    print(json.dumps({
        "status": state["replacement"]["status"], "rollover_id": args.rollover_id,
        "lineage_id": args.lineage_id, "thread_id": thread_id, "note_id": transfer["note_id"],
    }))
    return 0


def cmd_detect(args: argparse.Namespace) -> int:
    if getattr(args, "cto_receipt", None) and not getattr(args, "cto_target", None):
        return _cto_refusal(ValueError("CTO_ROLLOVER_TARGET_REQUIRED"))
    try:
        roots = _resolve_cto_roots if getattr(args, "cto_target", None) else resolve_roots
        _, state_root = roots(args.repo_root)
    except ValueError as exc:
        if getattr(args, "cto_target", None):
            return _cto_refusal(exc)
        print(json.dumps({"error": str(exc)}, indent=2))
        return 2
    if getattr(args, "cto_target", None):
        result = _detect_cto_transfer(args, state_root)
        if result is not None:
            return result
    agent = normalize_agent_name(args.agent)
    task_family_filter = str(getattr(args, "task_family", "") or "").strip().lower()
    stream_filter = str(getattr(args, "stream", "") or "").strip().lower()

    # Agent directories to scan. Epic slots like claude-hramatka often have packets
    # prepared under the bare `claude` namespace (#5398 / hramatka interim).
    scan_agents = [agent]
    # Epic slots (claude-hramatka, codex-folk, …) often have packets prepared under
    # the bare provider namespace — scan both (#5398 slot trap).
    if agent.startswith("claude-") and agent not in {"claude-infra", "claude-atlas"}:
        scan_agents.append("claude")
    elif agent.startswith("codex-") and agent not in {"codex-infra"}:
        scan_agents.append("codex")

    live_leases: list[tuple[Path, dict[str, Any], dict[str, Any], str]] = []
    excluded_terminal: list[dict[str, str]] = []
    registry_errors: list[str] = []
    skipped_foreign: list[dict[str, Any]] = []
    skipped_stale: list[dict[str, Any]] = []
    newest_confirmed: dict[tuple[str, str], tuple[datetime, str, str]] = {}

    for scan_agent in scan_agents:
        agent_dir = state_root / ".agent" / "thread-rollovers" / scan_agent
        if not agent_dir.exists():
            continue
        for path in sorted(agent_dir.glob("*/lease.json")):
            state = load_state(path)
            raw_replacement = state.get("replacement")
            if isinstance(raw_replacement, dict) and "cto_transfer" in raw_replacement:
                continue
            replacement, error = validate_live_lease(state, agent=scan_agent, state_path=path)
            if error:
                print(json.dumps({"error": f"invalid rollover lease {rel(path, state_root)}: {error}"}, indent=2))
                return 2
            if replacement is not None and replacement["status"] == "started":
                _record_confirmed_rollover(newest_confirmed, state, replacement, scan_agent)
            if replacement is not None and replacement["status"] in {"pending_start", "resumed"}:
                lineage_id = state.get("lineage_id")
                rollover_id = replacement.get("rollover_id")
                candidate_agent = str(state.get("agent") or scan_agent)
                if lineage_id and rollover_id:
                    try:
                        reg_path = task_family_rollover_registry.record_path(
                            state_root, agent=candidate_agent, lineage_id=lineage_id, rollover_id=rollover_id
                        )
                        if reg_path.is_file():
                            rec = task_family_rollover_registry.load_record(
                                state_root, agent=candidate_agent, lineage_id=lineage_id, rollover_id=rollover_id
                            )
                            rec_state = rec.get("state")
                            if task_family_rollover_registry.is_terminal_state(rec_state):
                                excluded_terminal.append(
                                    {
                                        "agent": candidate_agent,
                                        "lineage_id": str(lineage_id),
                                        "rollover_id": str(rollover_id),
                                        "state": str(rec_state),
                                    }
                                )
                                continue

                    except Exception as exc:
                        registry_errors.append(
                            f"registry record corrupt or unreadable for {candidate_agent}/{lineage_id}/{rollover_id}: {exc}"
                        )
                packet_stream = _packet_stream(state, replacement)
                packet_family = _candidate_task_family(state, replacement)
                mismatches = []
                if not stream_filter and scan_agent != agent:
                    mismatches.append("session stream unknown for provider fallback")
                if stream_filter and packet_stream != stream_filter and (packet_stream or scan_agent != agent):
                    mismatches.append("stream differs from session")
                if mismatches:
                    skipped_foreign.append(
                        {
                            "agent": candidate_agent,
                            "lineage_id": lineage_id,
                            "rollover_id": rollover_id,
                            "stream": packet_stream,
                            "task_family": packet_family,
                            "mismatches": mismatches,
                        }
                    )
                    continue
                if replacement["status"] == "pending_start":
                    try:
                        newer_handoff = newer_lane_handoff(
                            state_root, agent=agent, stream=stream_filter or packet_stream,
                            prepared_at=replacement.get("prepared_at"),
                            packet_agent=candidate_agent, lineage_id=lineage_id, rollover_id=rollover_id,
                        )
                    except (OSError, ValueError) as exc:
                        print(json.dumps({"error": str(exc)}, indent=2))
                        return 2
                    if newer_handoff:
                        skipped_stale.append({
                            "agent": candidate_agent,
                            "lineage_id": lineage_id,
                            "rollover_id": rollover_id,
                            "newer_handoff": newer_handoff,
                        })
                        continue
                live_leases.append((path, state, replacement, scan_agent))

    live_leases, skipped_superseded = _split_superseded_candidates(
        live_leases, newest_confirmed, current_thread_id=args.current_thread_id
    )

    # The lane's own namespace wins over older packets in the bare provider
    # namespace (#12567): those stay on disk and are reported, but they can no
    # longer make the lane's newer prepared packet ambiguous. A bare-namespace
    # packet prepared at or after the lane's newest one still competes, and a
    # packet this thread already resumed is always kept.
    skipped_fallback: list[dict[str, Any]] = []
    # Codex lanes only: Claude slots keep their existing ambiguity refusal.
    own_prepared = [
        prepared
        for _path, _state, replacement, scan_agent in live_leases
        if agent.startswith(f"{CODEX_PROVIDER_AGENT}-")
        and scan_agent == agent
        and (prepared := parse_iso_datetime(replacement.get("prepared_at"))) is not None
    ]
    if own_prepared:
        newest_own = max(own_prepared)
        kept_leases = []
        for lease in live_leases:
            _path, state, replacement, scan_agent = lease
            bound_here = bool(args.current_thread_id) and replacement.get("resumed_thread_id") == args.current_thread_id
            prepared = parse_iso_datetime(replacement.get("prepared_at"))
            if scan_agent == agent or bound_here or prepared is None or prepared >= newest_own:
                kept_leases.append(lease)
                continue
            skipped_fallback.append(
                {
                    "agent": str(state.get("agent") or scan_agent),
                    "lineage_id": state.get("lineage_id"),
                    "rollover_id": replacement.get("rollover_id"),
                    "status": replacement.get("status"),
                    "reason": f"older than the newest live packet in lane namespace {agent}",
                }
            )
        live_leases = kept_leases

    # A family is a disambiguation hint, not stream identity. If it matches no
    # live packet, retain the full candidate set and require exact-ID binding.
    if len(live_leases) > 1 and task_family_filter:
        matching = [lease for lease in live_leases if _candidate_task_family(lease[1], lease[2]) == task_family_filter]
        if matching:
            live_leases = matching

    if not live_leases:
        output: dict[str, Any] = {"agent": agent, "status": "none"}
        if excluded_terminal:
            output["excluded_terminal"] = excluded_terminal
        if registry_errors:
            output["registry_errors"] = registry_errors
        if skipped_foreign:
            output["skipped_foreign"] = skipped_foreign
        if skipped_stale:
            output["skipped_stale"] = skipped_stale
        if skipped_superseded:
            output["skipped_superseded"] = skipped_superseded
        print(
            render_session_start_context(
                output,
                agent=agent,
                current_thread_id=args.current_thread_id,
                stream_id=getattr(args, "stream", None),
            )
            if args.format == "session-start"
            else json.dumps(output, indent=2)
        )
        return 0

    if len(live_leases) > 1:
        # Each candidate names the namespace that owns its lease, so a bind
        # line for a provider-fallback packet resolves to an existing state file.
        candidates = [
            {
                **task_identity.candidate_diagnostic(
                    state,
                    replacement,
                    state_file=rel(path, state_root),
                ),
                "packet_agent": scan_agent,
            }
            for path, state, replacement, scan_agent in live_leases
        ]
        payload = {
            "error_code": "MULTIPLE_LIVE_PENDING_ROLLOVERS",
            "error": f"Multiple live pending rollovers found for agent {agent}.",
            "agent": agent,
            "status": "ambiguous",
            "candidate_count": len(candidates),
            "candidates": candidates,
            "task_family_filter": task_family_filter or None,
            "resolution_policy": (
                "Use exact candidate identifiers and receipts; never select by filesystem "
                "order, visible title, or automatic supersession. Prefer --task-family / "
                "--epic launch filter when the lane is known."
            ),
        }
        if excluded_terminal:
            payload["excluded_terminal"] = excluded_terminal
        if registry_errors:
            payload["registry_errors"] = registry_errors
        if skipped_foreign:
            payload["skipped_foreign"] = skipped_foreign
        if skipped_stale:
            payload["skipped_stale"] = skipped_stale
        if skipped_superseded:
            payload["skipped_superseded"] = skipped_superseded
        if skipped_fallback:
            payload["skipped_fallback"] = skipped_fallback

        if args.format == "session-start":
            print(
                _render_multiple_pending_session_start(
                    agent=agent,
                    candidates=candidates,
                    task_family_filter=task_family_filter,
                    excluded_terminal=excluded_terminal,
                    registry_errors=registry_errors,
                    skipped_foreign=skipped_foreign,
                )
            )
        else:
            print(json.dumps(payload, indent=2))
        return 2

    path, state, replacement, scan_agent = live_leases[0]
    if (
        replacement["status"] == "resumed"
        and args.current_thread_id
        and replacement.get("resumed_thread_id") != args.current_thread_id
    ):
        print(
            json.dumps(
                {
                    "error": "live rollover is already bound to a different replacement thread",
                    "resumed_thread_id": replacement.get("resumed_thread_id"),
                },
                indent=2,
            )
        )
        return 2

    output = {
        "agent": agent,
        "packet_agent": scan_agent,
        "lineage_id": state.get("lineage_id"),
        "rollover_id": replacement.get("rollover_id"),
        "generation": replacement.get("generation"),
        "status": replacement.get("status"),
        "state_file": rel(path, state_root),
        "state": "live",
        "runtime_path": replacement.get("runtime_path"),
        "handoff_path": replacement.get("handoff_path"),
        "bootstrap_prompt_path": replacement.get("bootstrap_prompt_path"),
        "resumed_thread_id": replacement.get("resumed_thread_id"),
        "identity_receipt_path": replacement.get("identity_receipt_path"),
        "identity": replacement.get("identity"),
        "title_transition": replacement.get("title_transition"),
        "task_family_filter": task_family_filter or None,
    }
    if excluded_terminal:
        output["excluded_terminal"] = excluded_terminal
    if registry_errors:
        output["registry_errors"] = registry_errors
    if skipped_foreign:
        output["skipped_foreign"] = skipped_foreign
    if skipped_stale:
        output["skipped_stale"] = skipped_stale
    if skipped_superseded:
        output["skipped_superseded"] = skipped_superseded
    if skipped_fallback:
        output["skipped_fallback"] = skipped_fallback

    print(
        render_session_start_context(
            output,
            agent=agent,
            current_thread_id=args.current_thread_id,
            stream_id=getattr(args, "stream", None),
        )
        if args.format == "session-start"
        else json.dumps(output, indent=2)
    )
    return 0


def _lock_timeout_exit(exc: TimeoutError) -> int:
    print(json.dumps({"error_code": "LOCK_TIMEOUT", "error": str(exc)}, indent=2))
    return 124


def cmd_claim_thread_lease(args: argparse.Namespace) -> int:
    """Claim the durable single-driver lease used during SessionStart."""
    try:
        _, state_root = resolve_roots(args.repo_root)
        agent = normalize_agent_name(args.agent)
        result = claim_thread_lease(
            state_root=state_root,
            agent=agent,
            current_thread_id=args.current_thread_id,
            now=utc_now(),
            starting_pid=args.starting_pid,
        )
    except TimeoutError as exc:
        return _lock_timeout_exit(exc)
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, indent=2))
        return 2

    lease_path = result.pop("lease_path")
    payload = {
        "agent": agent,
        "lease_file": rel(lease_path, state_root),
        **result,
    }
    if payload["status"] == "conflict":
        liveness = payload.get("liveness")
        # claim_thread_lease already computed the exact CAS-scoped command as
        # payload["resolution"]; this layer only adds the human-facing error
        # text and, for the liveness-unknown lane, a slightly different frame.
        resolution_command = payload.get("resolution") or _cas_force_release_command(
            agent, owner_thread_id=payload.get("owner_thread_id"), generation=payload.get("generation")
        )
        if liveness == "liveness_unknown":
            payload.update(
                {
                    "error_code": "THREAD_LEASE_LIVENESS_UNKNOWN",
                    "error": (
                        "durable thread lease owner's liveness could not be checked and it is "
                        "never taken over automatically (no clock-based takeover); stop to avoid "
                        "double-driving"
                    ),
                    "resolution": (
                        f"If the previous owner ({payload.get('lease_file')}) is confirmed gone, "
                        f"force-release with: {resolution_command} — then start normally "
                        f"again. Otherwise wait for it to exit and release cooperatively."
                    ),
                }
            )
        else:
            payload.update(
                {
                    "error_code": "THREAD_LEASE_CONFLICT",
                    "error": "durable thread lease is held by another live session; stop to avoid double-driving",
                    "resolution": (
                        f"Wait for the owner session to stop, or if it is confirmed gone, "
                        f"force-release with: {resolution_command}"
                    ),
                }
            )
        print(json.dumps(payload, indent=2))
        return 2
    print(json.dumps(payload, indent=2))
    return 0


def cmd_release_thread_lease(args: argparse.Namespace) -> int:
    """Release the durable single-driver lease, e.g. from a SessionEnd hook."""
    try:
        _, state_root = resolve_roots(args.repo_root)
        agent = normalize_agent_name(args.agent)
        if not args.force and not args.current_thread_id:
            raise ValueError("--current-thread-id is required unless --force is given")
        result = release_thread_lease(
            state_root=state_root,
            agent=agent,
            current_thread_id=args.current_thread_id or "",
            now=utc_now(),
            generation=args.generation,
            starting_pid=args.starting_pid,
            force=args.force,
            expect_owner_thread_id=args.expect_owner_thread_id,
            expect_generation=args.expect_generation,
            acknowledge_live_owner=args.acknowledge_live_owner,
        )
    except TimeoutError as exc:
        return _lock_timeout_exit(exc)
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, indent=2))
        return 2

    lease_path = result.pop("lease_path")
    payload = {
        "agent": agent,
        "lease_file": rel(lease_path, state_root),
        **result,
    }
    print(json.dumps(payload, indent=2))
    return 2 if payload.get("status") == "refused" else 0


def cmd_refresh_thread_lease_heartbeat(args: argparse.Namespace) -> int:
    """Best-effort heartbeat refresh from the ``Stop``/``PostToolUse`` hooks. Always exits 0."""
    try:
        _, state_root = resolve_roots(args.repo_root)
        agent = normalize_agent_name(args.agent)
        result = refresh_thread_lease_heartbeat(
            state_root=state_root,
            agent=agent,
            current_thread_id=args.current_thread_id,
            generation=args.generation,
            now=utc_now(),
            starting_pid=args.starting_pid,
            min_refresh_interval=(
                timedelta(seconds=args.min_refresh_interval_seconds)
                if args.min_refresh_interval_seconds is not None
                else None
            ),
        )
    except ValueError as exc:
        print(json.dumps({"error": str(exc)}, indent=2))
        return 0

    lease_path = result.pop("lease_path", None)
    payload = {
        "agent": agent,
        **({"lease_file": rel(lease_path, state_root)} if lease_path is not None else {}),
        **result,
    }
    print(json.dumps(payload, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path)
    parser.add_argument(
        "--monitor-base-url",
        default=os.environ.get("LU_MONITOR_LOOPBACK", os.environ.get("MONITOR_API_BASE_URL", DEFAULT_MONITOR_BASE_URL)),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    prepare = subparsers.add_parser("prepare", help="Prepare a rollover handoff and bootstrap prompt.")
    prepare.add_argument("--agent", type=argparse_agent_name, default=DEFAULT_AGENT)
    prepare.add_argument(
        "--lineage-id",
        type=argparse_lineage_id,
        help="Optional stable isolation key; otherwise derived from --active-thread-id.",
    )
    prepare.add_argument("--state-file", type=Path)
    prepare.add_argument("--current-file", type=Path, help="Override the shared docs/session-state/current.md router.")
    prepare.add_argument("--active-thread-id")
    prepare.add_argument("--active-automation-id")
    prepare.add_argument(
        "--repository",
        default=task_identity.DEFAULT_REPOSITORY,
        help="Canonical GitHub owner/repository recorded in task-identity.v1.",
    )
    prepare.add_argument("--stream-epic", type=int, help="The task's one stream epic issue number.")
    prepare.add_argument("--stream-epic-url", help="Optional exact URL; derived when omitted.")
    prepare.add_argument("--issue-number", type=int, help="Scoped GitHub issue number when applicable.")
    prepare.add_argument("--issue-url", help="Optional exact URL; derived when omitted.")
    prepare.add_argument(
        "--semantic-title",
        help="Required semantic identity for new callers; legacy callers receive a deterministic fallback.",
    )
    prepare.add_argument("--task-family", default="thread-rollover", help="Lowercase task-family slug.")
    prepare.add_argument("--role", help="Human/agent role carried across the rollover.")
    prepare.add_argument(
        "--terminal-goal",
        choices=sorted(task_identity.TERMINAL_GOALS),
        help="Terminal outcome preserved across replacement generations (merge, deploy, or certify).",
    )
    prepare.add_argument(
        "--harness",
        help="Native harness adapter name. Only declared adapters may claim title mutation/readback support.",
    )
    prepare.add_argument("--epic-title", help="Durable human epic label for the replacement title.")
    prepare.add_argument("--goal", help="Durable current goal for the replacement title.")
    prepare.add_argument("--phase", help="Durable current phase for the replacement title.")
    prepare.add_argument("--next-phase", help="Optional next phase rendered after an arrow.")
    prepare.add_argument("--context-percent", type=float)
    prepare.add_argument("--context-threshold", type=float, default=DEFAULT_CONTEXT_THRESHOLD)
    prepare.add_argument("--force-new-replacement", action="store_true")
    prepare.add_argument("--stream", help="Explicit session stream id for the lane.")
    prepare.add_argument("--cto-target", choices=CTO_ROLLOVER_SLOTS, help="Admitted native CTO successor provider.")
    prepare.add_argument("--cto-note", help="Exact ID of the committed CTO handoff note.")
    prepare.add_argument(
        "--migrate-v1", action="store_true", help="Explicitly migrate a v1 lease into a fresh v2 rollover."
    )
    prepare.add_argument(
        "--force-reset-state",
        action="store_true",
        help="Discard an unreadable lease state file and start a new lease.",
    )
    prepare.add_argument(
        "--write-current",
        action="store_true",
        help="Deprecated: also overwrite the shared current.md router. Requires --allow-git-router.",
    )
    prepare.add_argument(
        "--allow-git-router",
        action="store_true",
        help="Explicitly unlock --write-current for an approved compatibility-router update.",
    )
    prepare.add_argument("--dry-run", action="store_true", help="Print the generated packet without writing files.")
    prepare.set_defaults(func=cmd_prepare)

    repair_native_intent = subparsers.add_parser(
        "repair-native-intent",
        help="Replace one untouched legacy same-generation native receipt with the current packet-specific intent.",
    )
    repair_native_intent.add_argument("--agent", type=argparse_agent_name, default=DEFAULT_AGENT)
    repair_native_intent.add_argument("--lineage-id", type=argparse_lineage_id)
    repair_native_intent.add_argument("--state-file", type=Path)
    repair_native_intent.add_argument("--rollover-id", required=True)
    repair_native_intent.add_argument(
        "--evidence",
        required=True,
        help="Exact operator/app evidence that the legacy receipt never reached create_thread.",
    )
    repair_native_intent.set_defaults(func=cmd_repair_native_intent)

    register = subparsers.add_parser(
        "register-created",
        help="Bind the exact native-created replacement UUID and typed Task Family Manager relations.",
    )
    register.add_argument("--agent", type=argparse_agent_name, default=DEFAULT_AGENT)
    register.add_argument("--lineage-id", type=argparse_lineage_id)
    register.add_argument("--state-file", type=Path)
    register.add_argument("--rollover-id", required=True)
    register.add_argument("--replacement-thread-id", required=True)
    register.add_argument("--db", default="auto")
    register.add_argument("--evidence", required=True)
    register.set_defaults(func=cmd_register_created)

    bind_replacement = subparsers.add_parser(
        "bind-replacement",
        help="Bind the exact replacement for a harness without native title mutation and record the honest carrier fallback.",
    )
    bind_replacement.add_argument("--agent", type=argparse_agent_name, default=DEFAULT_AGENT)
    bind_replacement.add_argument("--lineage-id", type=argparse_lineage_id)
    bind_replacement.add_argument("--state-file", type=Path)
    bind_replacement.add_argument("--rollover-id", required=True)
    bind_replacement.add_argument("--replacement-task-id", required=True)
    bind_replacement.add_argument("--evidence", required=True)
    bind_replacement.set_defaults(func=cmd_bind_replacement)

    native_action = subparsers.add_parser(
        "native-action",
        help="Reconcile first, then emit at most one exact native title/archive action.",
    )
    native_action.add_argument("--agent", type=argparse_agent_name, default=DEFAULT_AGENT)
    native_action.add_argument("--lineage-id", type=argparse_lineage_id)
    native_action.add_argument("--state-file", type=Path)
    native_action.add_argument("--rollover-id", required=True)
    native_action.add_argument("--action", choices=("create", "title", "archive"), required=True)
    native_action.add_argument("--db", default="auto")
    native_action.add_argument("--source-status", default="unknown")
    native_action.add_argument("--pin-state", choices=("unpinned", "pinned", "unknown"), default="unknown")
    native_action.add_argument("--evidence", default="")
    native_action.set_defaults(func=cmd_native_action)

    native_result = subparsers.add_parser(
        "record-native-result",
        help="Persist one native tool acknowledgement or failure before read-back reconciliation.",
    )
    native_result.add_argument("--agent", type=argparse_agent_name, default=DEFAULT_AGENT)
    native_result.add_argument("--lineage-id", type=argparse_lineage_id)
    native_result.add_argument("--state-file", type=Path)
    native_result.add_argument("--rollover-id", required=True)
    native_result.add_argument("--action", choices=tuple(sorted(task_family_rollover.NATIVE_ACTIONS)), required=True)
    native_result.add_argument("--evidence", required=True)
    native_result.add_argument("--error", default="")
    native_result_group = native_result.add_mutually_exclusive_group(required=True)
    native_result_group.add_argument("--succeeded", dest="succeeded", action="store_true")
    native_result_group.add_argument("--failed", dest="succeeded", action="store_false")
    native_result.set_defaults(func=cmd_record_native_result)

    reconcile_native = subparsers.add_parser(
        "reconcile-native",
        help="Verify one exact native title/archive target and update the durable receipt.",
    )
    reconcile_native.add_argument("--agent", type=argparse_agent_name, default=DEFAULT_AGENT)
    reconcile_native.add_argument("--lineage-id", type=argparse_lineage_id)
    reconcile_native.add_argument("--state-file", type=Path)
    reconcile_native.add_argument("--rollover-id", required=True)
    reconcile_native.add_argument("--action", choices=("title", "archive"), required=True)
    reconcile_native.add_argument("--db", default="auto")
    reconcile_native.set_defaults(func=cmd_reconcile_native)

    confirm = subparsers.add_parser("confirm-started", help="Confirm that the replacement agent thread is running.")
    confirm.add_argument("--agent", type=argparse_agent_name, default=DEFAULT_AGENT)
    confirm.add_argument("--lineage-id", type=argparse_lineage_id)
    confirm.add_argument("--state-file", type=Path)
    confirm.add_argument("--rollover-id", required=True)
    confirm.add_argument("--new-thread-id", required=True)
    confirm.add_argument("--new-automation-id")
    confirm.add_argument("--confirmed-by", default=os.environ.get("USER", "operator"))
    confirm.add_argument("--stream", help="Explicit session stream id for the lane.")
    confirm.set_defaults(func=cmd_confirm_started)

    resume = subparsers.add_parser(
        "resume",
        help="Bind a new thread to a prepared local rollover packet; never provider conversation history.",
    )
    resume.add_argument("--agent", type=argparse_agent_name, default=DEFAULT_AGENT)
    resume.add_argument("--lineage-id", type=argparse_lineage_id)
    resume.add_argument("--state-file", type=Path)
    resume.add_argument("--rollover-id", required=True)
    resume.add_argument("--replacement-thread-id", required=True)
    resume.set_defaults(func=cmd_resume)

    bootstrap_replacement = subparsers.add_parser(
        "bootstrap-replacement",
        help="Bind and resume one exact replacement from its durable handoff.",
    )
    bootstrap_replacement.add_argument("-a", "--agent", type=argparse_agent_name, default=DEFAULT_AGENT)
    bootstrap_replacement.add_argument("-l", "--lineage-id", type=argparse_lineage_id)
    bootstrap_replacement.add_argument("--state-file", type=Path)
    bootstrap_replacement.add_argument("-r", "--rollover-id", required=True)
    bootstrap_replacement.add_argument("-t", "--replacement-thread-id", required=True)
    bootstrap_replacement.add_argument("-e", "--evidence", required=True)
    bootstrap_replacement.set_defaults(func=cmd_bootstrap_replacement)

    confirm_replacement = subparsers.add_parser(
        "confirm-replacement",
        help="Confirm one resumed replacement on its exact binding and lease.",
    )
    confirm_replacement.add_argument("-a", "--agent", type=argparse_agent_name, default=DEFAULT_AGENT)
    confirm_replacement.add_argument("-l", "--lineage-id", type=argparse_lineage_id)
    confirm_replacement.add_argument("--state-file", type=Path)
    confirm_replacement.add_argument("-r", "--rollover-id", required=True)
    confirm_replacement.add_argument(
        "--replacement-thread-id",
        help="Optional exact thread ID; defaults to the packet's already resumed replacement ID.",
    )
    confirm_replacement.add_argument("--new-automation-id")
    confirm_replacement.add_argument("--confirmed-by", default=os.environ.get("USER", "operator"))
    confirm_replacement.add_argument("--stream", help="Explicit session stream id for the lane.")
    confirm_replacement.set_defaults(func=cmd_confirm_replacement)

    check = subparsers.add_parser("check", help="Detect stale or unsafe handoff state.")
    check.add_argument("--agent", type=argparse_agent_name, default=DEFAULT_AGENT)
    check.add_argument("--lineage-id", type=argparse_lineage_id)
    check.add_argument("--state-file", type=Path)
    check.add_argument("--stale-hours", type=float, default=DEFAULT_STALE_HOURS)
    check.add_argument("--context-percent", type=float)
    check.add_argument("--context-threshold", type=float, default=DEFAULT_CONTEXT_THRESHOLD)
    check.set_defaults(func=cmd_check)

    audit = subparsers.add_parser("audit", help="Inspect local task identity plus Codex thread/automation metadata.")
    audit.add_argument(
        "--codex-home",
        default=None,
        help=(
            "Inspect this one Codex home. The default inspects account a and, when the "
            "accounts loader binds it, account b (b-sub). Ambient CODEX_HOME is not used."
        ),
    )
    audit.add_argument("--include-monitor", action="store_true")
    audit.set_defaults(func=cmd_audit)

    detect = subparsers.add_parser(
        "detect", help="Detect task-identity-aware pending/resumed rollovers with structured conflict diagnostics."
    )
    detect.add_argument("--agent", type=argparse_agent_name, default=DEFAULT_AGENT)
    detect.add_argument("--current-thread-id", default="")
    detect.add_argument(
        "--stream",
        default=os.environ.get("SESSION_STREAM_ID", ""),
        help=(
            "Session stream (e.g. epic:6321; default: SESSION_STREAM_ID); compare case-insensitively and skip "
            "packets from other streams. Without a stream, alias lanes only list provider-fallback packets as diagnostics."
        ),
    )
    detect.add_argument(
        "--task-family",
        default="",
        help=(
            "Narrow multiple live packets by task_family (e.g. hramatka; default: no hint). "
            "A single packet or a set with no matching family remains eligible."
        ),
    )
    detect.add_argument("--format", choices=("json", "session-start"), default="json")
    detect.add_argument("--cto-target", choices=CTO_ROLLOVER_SLOTS, help="Check directed CTO packets for this provider.")
    detect.add_argument("--cto-receipt", help="Require the exact directed receipt frozen before the launcher claim.")
    detect.add_argument("--cto-designation-revision", type=int, default=None, help="Require exact CTO designation revision.")
    detect.add_argument("--cto-designation-digest", default=None, help="Require exact CTO designation digest.")
    detect.add_argument(
        "--reconcile-cancelled",
        action="store_true",
        help="Read-only inspection of a cancelled CTO transfer before designation rollback completes.",
    )
    detect.set_defaults(func=cmd_detect)

    designation_set = subparsers.add_parser(
        "cto-designation-set",
        help="Atomically bootstrap, compare-and-swap, or roll back private cto-designation.v1.json.",
    )
    designation_set.add_argument("--provider", required=True, choices=CTO_ROLLOVER_SLOTS)
    designation_set.add_argument("--account", required=True)
    designation_set.add_argument("--model", required=True)
    designation_set.add_argument("--effort", required=True)
    designation_set.add_argument("--approval-ref", required=True)
    designation_set.add_argument("--source-generation", required=True, type=int)
    designation_set.add_argument("--source-lease-digest", required=True)
    designation_set.add_argument("--expected-revision", type=int, default=None)
    designation_set.add_argument("--bootstrap", action="store_true")
    designation_set.add_argument("--rollback", action="store_true")
    designation_set.add_argument("--source-provider", choices=CTO_ROLLOVER_SLOTS, default=None)
    designation_set.add_argument("--source-account", default=None)
    designation_set.add_argument("--source-model", default=None)
    designation_set.add_argument("--source-effort", default=None)
    designation_set.add_argument("--source-tuple-digest", default=None)
    designation_set.set_defaults(func=cmd_cto_designation_set)

    designation_show = subparsers.add_parser(
        "cto-designation-show",
        help="Resolve and print the current approved CTO designation through the single resolver.",
    )
    designation_show.add_argument("--provider", choices=CTO_ROLLOVER_SLOTS, default=None)
    designation_show.add_argument("--expected-revision", type=int, default=None)
    designation_show.add_argument("--expected-digest", default=None)
    designation_show.add_argument("--require-confirmed", action="store_true")
    designation_show.set_defaults(func=cmd_cto_designation_show)

    advance_cto = subparsers.add_parser("advance-cto", help="Resume or confirm the exact admitted CTO transfer.")
    advance_cto.add_argument("--agent", required=True, choices=[slot for slot, _ in CTO_ROLLOVER_SLOTS.values()])
    advance_cto.add_argument("--lineage-id", required=True, type=argparse_lineage_id)
    advance_cto.add_argument("--rollover-id", required=True, type=argparse_rollover_id)
    advance_cto.add_argument("--thread-id", required=True)
    advance_cto.add_argument("--confirm", action="store_true", help="Confirm after reading and reconciling the exact CTO note.")
    advance_cto.set_defaults(func=cmd_advance_cto)

    cancel_cto = subparsers.add_parser(
        "cancel-cto", help="Cancel an unstarted CTO transfer and admit recovery by its source provider.",
        description="Record a cancellation receipt for one exact unstarted directed CTO transfer.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Example:\n  .venv/bin/python -m lu_machinery.orchestration.thread_handoff cancel-cto "
            "--agent claude-epics --lineage-id lineage-a1 --rollover-id rollover-b2 --generation 1\n"
            "Outputs: a cancellation receipt in the rollover packet and on stdout.\n"
            "Exit codes: 0 on cancellation, 2 on refusal.\nRelated: detect, bootstrap-replacement, confirm-replacement."
        ),
    )
    cancel_cto.add_argument("--agent", required=True, choices=[slot for slot, _ in CTO_ROLLOVER_SLOTS.values()],
                            help="Exact source slot (packet_agent from detect).")
    cancel_cto.add_argument("--lineage-id", required=True, type=argparse_lineage_id, help="Exact packet lineage ID.")
    cancel_cto.add_argument("--rollover-id", required=True, type=argparse_rollover_id, help="Exact packet rollover ID.")
    cancel_cto.add_argument("--generation", required=True, type=int, help="Exact packet generation from detect.")
    cancel_cto.set_defaults(func=cmd_cancel_cto)

    claim_thread_lease_parser = subparsers.add_parser(
        "claim-thread-lease",
        help="Atomically claim or refresh one agent slot's durable cold-start lease.",
    )
    claim_thread_lease_parser.add_argument("--agent", type=argparse_agent_name, required=True)
    claim_thread_lease_parser.add_argument("--current-thread-id", required=True)
    claim_thread_lease_parser.add_argument(
        "--starting-pid",
        type=int,
        default=None,
        help="Override the pid the harness-ancestor walk starts from (defaults to this process's own pid).",
    )
    claim_thread_lease_parser.set_defaults(func=cmd_claim_thread_lease)

    release_thread_lease_parser = subparsers.add_parser(
        "release-thread-lease",
        help="Release one agent slot's durable cold-start lease, e.g. from a SessionEnd hook.",
    )
    release_thread_lease_parser.add_argument("--agent", type=argparse_agent_name, required=True)
    release_thread_lease_parser.add_argument("--current-thread-id", default="")
    release_thread_lease_parser.add_argument(
        "--generation",
        type=int,
        default=None,
        help=(
            "Optional when this process's identity can be reconfirmed against the lease "
            "(the strictly stronger fence); required otherwise (fail closed). Never read back "
            "off the on-disk lease as a substitute."
        ),
    )
    release_thread_lease_parser.add_argument(
        "--starting-pid",
        type=int,
        default=None,
        help="Override the pid the harness-ancestor identity walk starts from (defaults to this process's own pid).",
    )
    release_thread_lease_parser.add_argument(
        "--force",
        action="store_true",
        help=(
            "Operator escape hatch: CAS-scoped, requires --expect-owner-thread-id and "
            "--expect-generation (a bare --force is refused, never an unscoped delete)."
        ),
    )
    release_thread_lease_parser.add_argument(
        "--expect-owner-thread-id",
        default=None,
        help="Required with --force: the exact owner_thread_id the operator observed on the lease.",
    )
    release_thread_lease_parser.add_argument(
        "--expect-generation",
        type=int,
        default=None,
        help="Required with --force: the exact generation the operator observed on the lease.",
    )
    release_thread_lease_parser.add_argument(
        "--acknowledge-live-owner",
        action="store_true",
        help="Required with --force when the recorded owner process is verifiably alive.",
    )
    release_thread_lease_parser.set_defaults(func=cmd_release_thread_lease)

    refresh_heartbeat_parser = subparsers.add_parser(
        "refresh-thread-lease-heartbeat",
        help=(
            "Best-effort heartbeat refresh for the lease this exact thread already owns (Stop and PostToolUse hooks)."
        ),
    )
    refresh_heartbeat_parser.add_argument("--agent", type=argparse_agent_name, required=True)
    refresh_heartbeat_parser.add_argument("--current-thread-id", required=True)
    refresh_heartbeat_parser.add_argument(
        "--generation",
        type=int,
        default=None,
        help=(
            "Optional when this process's identity can be reconfirmed against the lease "
            "(the strictly stronger fence); when supplied, also enforced as an extra fence "
            "(the exact generation this session claimed at SessionStart, e.g. "
            "$LEARN_UKRAINIAN_THREAD_LEASE_GENERATION)."
        ),
    )
    refresh_heartbeat_parser.add_argument("--starting-pid", type=int, default=None)
    refresh_heartbeat_parser.add_argument(
        "--min-refresh-interval-seconds",
        type=float,
        default=None,
        help=(
            "Throttle: no-op (cheap read only) unless the existing heartbeat is older than "
            "this many seconds. Omit for an unconditional refresh (e.g. the Stop hook)."
        ),
    )
    refresh_heartbeat_parser.set_defaults(func=cmd_refresh_thread_lease_heartbeat)
    return parser


def _redact_home(text: str, home: Path) -> str:
    """Replace one account's resolved home and its directory name."""
    resolved = home.resolve()
    for variant in (str(resolved), str(home)):
        if variant:
            text = text.replace(variant, "[codex-home]")
    name = resolved.name
    if name and name not in {".", ".."}:
        text = re.sub(
            rf"(?<![A-Za-z0-9._-]){re.escape(name)}(?![A-Za-z0-9._-])",
            "[codex-home]",
            text,
        )
    return text


def _redact_homes(text: str, homes: Iterable[Path]) -> str:
    """Replace every resolved account home, longest path first."""
    ordered = sorted(homes, key=lambda path: len(str(path.resolve())), reverse=True)
    for home in ordered:
        text = _redact_home(text, home)
    return text


def _public_codex_audit(codex_home: Path, account: str, homes: Iterable[Path] | None = None) -> dict[str, Any]:
    """Thread facts for one account. Paths stay out of this object."""
    raw = inspect_codex_home(codex_home)
    covered = (codex_home,) if homes is None else homes
    threads = []
    for row in raw.get("recent_threads", []):
        if isinstance(row, dict):
            title = row.get("title")
            if isinstance(title, str):
                title = _redact_homes(title, covered)
            threads.append({"id": row.get("id"), "title": title, "archived": row.get("archived")})
    return {
        "account": account,
        "exists": bool(raw.get("exists")),
        "thread_count": raw.get("thread_count"),
        "recent_threads": threads,
        "state_database_count": len(raw.get("state_databases") or []),
        "automation_count": len(raw.get("automation_toml_files") or []),
    }


def codex_account_audits(environ: Mapping[str, str] | None = None) -> dict[str, dict[str, Any]]:
    """One public audit per subscription account whose home the loader resolves.

    Account a (``sub``) is always present. ``b-sub`` is present only when its
    binding resolves. Ambient ``CODEX_HOME`` is not an account.
    """
    from lu_machinery.agent_runtime.codex_accounts import (
        CODEX_SUBSCRIPTION_ACCOUNTS,
        CodexAccountRefused,
        codex_account_home,
    )

    resolved: list[tuple[str, Path]] = []
    for label in CODEX_SUBSCRIPTION_ACCOUNTS:
        try:
            home = codex_account_home(label, environ)
        except CodexAccountRefused:
            continue
        resolved.append((label, home))
    homes = tuple(path for _, path in resolved)
    return {label: _public_codex_audit(home, label, homes) for label, home in resolved}


def _begin_codex_audit(args: argparse.Namespace) -> dict[str, Any]:
    """Account a, plus account b when the loader binds it. One explicit home stays one."""
    from lu_machinery.agent_runtime.codex_accounts import codex_account_home

    if args.codex_home:
        audit = inspect_codex_home(Path(args.codex_home).expanduser().resolve())
        return audit
    audit = inspect_codex_home(codex_account_home("sub").resolve())
    accounts = codex_account_audits()
    if len(accounts) > 1:
        audit["codex_accounts"] = accounts
    return audit


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    apply_lane_slot(args)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
