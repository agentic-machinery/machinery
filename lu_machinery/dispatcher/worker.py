"""Detached supervision, client waits and process-group cancellation."""

import contextlib
import ctypes
import hashlib
import io
import json
import logging
import math
import os
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
import time
import uuid
from collections.abc import Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path

import psutil

from lu_machinery import dispatch_settle, host_context
from lu_machinery.agent_runtime import bounded_advisory, model_pause
from lu_machinery.agent_runtime.attempt_boundary import (
    CLAUDE_API_KEY_ACCOUNT_LABELS,
    DEFAULT_CLAUDE_ACCOUNT,
    claude_subscription_labels,
)
from lu_machinery.agent_runtime.codex_accounts import (
    CodexAccountRefused,
    default_codex_home,
    resolve_codex_account_label,
)
from lu_machinery.agent_runtime.env_sanitize import CLAUDE_LAUNCH_GUARD_EXIT
from lu_machinery.agent_runtime.failure_codes import PROVIDER_RETRY_DEADLINE_TIMEOUT
from lu_machinery.agent_runtime.read_only_tmp import create_dispatch_lease, discard_dispatch_lease, dispatch_lease
from lu_machinery.ai_agent_bridge.routing_guard import SAVANT_PROVIDER
from lu_machinery.common import json_depth, task_log_io, task_scratch
from lu_machinery.common.nofollow_walk import ComponentOpenError, open_directory_component
from lu_machinery.common.repo_root import (
    PRODUCT_ROOT_ENV,
    configured_host_state_root,
    configured_primary_root,
    in_tree_source,
    machinery_path,
    state_root,
)
from lu_machinery.common.safe_open import safe_open_below
from lu_machinery.common.scratch import ensure_scratch_root
from lu_machinery.common.task_scratch import TaskScratchError
from lu_machinery.dispatcher import (
    admission,
    agy_sandbox,
    brief_gate,
    change_audit,
    change_capture,
    change_report,
    git,
    headroom,
    item_owner,
    lineage,
    ownership,
    placement,
    pool_selector,
    providers,
    queue,
    runtime_context,
    scratch,
    seat_parent,
    session_retention,
    store,
    verdict_record,
    write_boundary,
)
from lu_machinery.dispatcher.environment import (
    PLACED_BOUNDARY_KEY_ENV,
    canonical_host_roots,
    child_env,
    write_boundary_scratch_path,
)
from lu_machinery.dispatcher.types import Invocation, ParsedResult, SafetyFilterRefusal, StartRefusal, TaskSpec
from lu_machinery.dispatcher.watchdog import (
    TERMINAL_EXIT_GRACE_S,
    DeadlineExpired,
    StoppedCommand,
    activity_observer,
    communicate,
    deadlines,
)
from lu_machinery.fleet import claude_account_lane
from lu_machinery.orchestration import dispatch_isolation, task_record_causes
from lu_machinery.orchestration.fleet_repos import ascii_repo_slug, same_repository
from lu_machinery.orchestration.task_record_store import iter_task_records, read_listed_task_record
from lu_machinery.review.model_catalog import advisory_role_policy
from lu_machinery.review.product_hooks import attempt_hooks


def _seal_advisory_result(record: dict, result: Path) -> None:
    """Seal an advisory decision's result as written (``bounded_advisory.seal_advisor_result``).

    A seal that cannot be computed is left out, so every consumer refuses the
    result as unsealed; it never stops the record from settling.
    """
    try:
        fence = advisory_role_policy(record["advisory_role"]).fence
        response = result.read_bytes().decode("utf-8")
    except (KeyError, OSError, UnicodeDecodeError, ValueError) as exc:
        record["advisory_seal_error"] = f"{type(exc).__name__}: {exc}"[:300]
        return
    record[bounded_advisory.SEAL_FIELD] = bounded_advisory.seal_advisor_result(
        response, model=record.get("model"), run_nonce=record.get("run_nonce"), fence=fence
    )


# Re-creatable caches a worker leaves in its own task output directories. Settlement removes these directories
# and keeps every log, result, receipt and hand-off beside them (C-4946(a)).
TASK_CACHE_DIRS = frozenset({"venv", ".venv", "buildvenv", "npm-cache", ".npm", "node_modules", "pip-cache", ".cache",
                             "__pycache__"})


def _readonly_parent_empty_cache(dir_fd: int, name: str) -> bool:
    """True when ``name`` is an empty directory we own and its parent lacks owner write.

    Unlinking that directory needs write permission on the parent. The parent is not a cache,
    so settlement must not chmod it. An empty leftover is not residue: the owned contents are
    already gone, and a later hourly pass has nothing further it may remove.
    """
    if stat.S_IMODE(os.fstat(dir_fd).st_mode) & stat.S_IWUSR:
        return False
    try:
        info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        return False
    try:
        child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dir_fd)
    except OSError:
        return False
    try:
        with os.scandir(child) as entries:
            return next(entries, None) is None
    finally:
        os.close(child)


def _remove_cache_entry(dir_fd: int, name: str) -> None:
    """Unlink a cache-named link, or remove one cache directory, relative to ``dir_fd``.

    A link is unlinked and never followed. A directory is removed by the same remover
    task scratch settlement uses (``scratch.settle``): this directory gets owner rwx when it lacks it, children
    are repaired on descent, and another device or a mount point is refused before anything
    is unlinked. The chmod and the deletion stay inside ``name``.

    A parent that lacks owner write is not chmod'd. When that parent is not itself a cache,
    the cache contents are still removed and the empty directory is left in place. That
    leftover is not a failure, so it is not recorded as residue.
    """
    info = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
    if stat.S_ISLNK(info.st_mode):
        os.unlink(name, dir_fd=dir_fd)
        return
    if not stat.S_ISDIR(info.st_mode):
        return
    parent = os.fstat(dir_fd)
    mount_id = task_scratch.fd_mount_id(dir_fd)
    if info.st_dev != parent.st_dev:
        raise task_scratch.ContainmentError(f"cache {name!r} is on another filesystem")
    if mount_id is None:
        raise task_scratch.ContainmentError("mount information unavailable")
    if stat.S_IMODE(info.st_mode) & stat.S_IRWXU != stat.S_IRWXU:
        # A read-only top directory would refuse to give up its entries; children are repaired on descent.
        task_scratch.grant_owner_rwx(dir_fd, name, info, device=parent.st_dev, mount_id=mount_id)
    # The held descriptor's path is what mountinfo names. The scratch remover refuses a mount
    # below this directory before it unlinks anything, and it never chmods outside the directory.
    try:
        task_scratch._remove_invocation_dir(
            dir_fd,
            name,
            namespace=Path(os.readlink(f"/proc/self/fd/{dir_fd}")),
            expected_dev=info.st_dev,
            expected_ino=info.st_ino,
        )
    except PermissionError:
        if not _readonly_parent_empty_cache(dir_fd, name):
            raise


def _task_caches(task_id: str, *, remove: bool) -> tuple[list[str], list[str]]:
    """The cache directories in ``<task_id>.artifacts`` and ``<task_id>.evidence``, and what could not be walked or removed.

    os.fwalk holds each directory open and checks it with lstat, open and fstat before it descends, so neither a
    link nor an ancestor swapped during the walk takes it outside the task's outputs. A non-cache directory that
    mountinfo names as a mount point is not entered (RV298-F2): refusal at deletion does not stop that descent.
    Removal acts relative to the held parent. ``DirEntry.is_dir`` follows links, so a dangling cache link or a link to a file is listed in
    ``files``; those names are unlinked too. A real directory goes through the scratch remover.
    """
    tasks = store.record_path(task_id).parent  # refuses an invalid task id before any path is built from it
    found: list[str] = []
    failed: list[str] = []

    def refused(error: OSError) -> None:
        failed.append(f"{error.filename}: {type(error).__name__}")

    def drop(directory: str, dir_fd: int, name: str) -> None:
        found.append(f"{directory}/{name}")
        if not remove:
            return
        try:
            _remove_cache_entry(dir_fd, name)
        except (OSError, task_scratch.ContainmentError) as exc:
            failed.append(f"{directory}/{name}: {type(exc).__name__}")

    tasks_fd = os.open(tasks, os.O_RDONLY | os.O_DIRECTORY)
    try:
        mounts = task_scratch.mount_points()
        for root in (f"{task_id}.artifacts", f"{task_id}.evidence"):
            try:
                os.stat(root, dir_fd=tasks_fd, follow_symlinks=False)
            except FileNotFoundError:
                continue
            try:
                for directory, names, files, dir_fd in os.fwalk(root, onerror=refused, dir_fd=tasks_fd):
                    if mounts:
                        try:
                            held = os.readlink(f"/proc/self/fd/{dir_fd}")
                        except OSError:
                            held = ""
                        if held:
                            for name in [
                                name for name in names
                                if name not in TASK_CACHE_DIRS and os.path.join(held, name) in mounts
                            ]:
                                names.remove(name)  # do not descend into a non-cache mount
                    for name in [name for name in names if name in TASK_CACHE_DIRS]:
                        names.remove(name)  # do not descend into a directory this pass is removing
                        # An empty cache under a non-cache parent we must not chmod is not residue.
                        if not remove and _readonly_parent_empty_cache(dir_fd, name):
                            continue
                        drop(directory, dir_fd, name)
                    for name in files:
                        if name not in TASK_CACHE_DIRS:
                            continue
                        try:
                            linked = stat.S_ISLNK(os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode)
                        except OSError as exc:
                            failed.append(f"{directory}/{name}: {type(exc).__name__}")
                            continue
                        if linked:
                            drop(directory, dir_fd, name)
            except OSError as exc:  # the root, or a listing os.fwalk does not pass to onerror
                failed.append(f"{root}: {type(exc).__name__}")
    finally:
        os.close(tasks_fd)
    return found, failed


def _clear_task_caches(record: dict) -> bool:
    """Remove a finished task's re-creatable caches from its own output directories; True when the record changed.

    The caller holds the task state lock. ``task_cache_residue`` records the result: whatever could not
    be walked or removed, which the scheduled settlement sweep retries, or an empty list once nothing
    is left, which ends the sweep's walks of this task's output directories (PR298-F3). The empty list
    is recorded only when the provider was proven gone before the walk; while it may still run and
    write a cache, no result is recorded and the sweep walks again.
    """
    if not _finished(record):
        return False
    try:
        gone = _provider_alive(record) is False
    except Exception:  # unknown liveness is not proof the provider is gone
        gone = False
    try:
        residue = _task_caches(record["task_id"], remove=True)[1]
    except Exception as exc:  # cache removal never stops the worktree settlement that follows it
        residue = [f"scan: {type(exc).__name__}"]
    if not residue and not gone:
        return record.pop("task_cache_residue", None) is not None
    try:
        evidence = store.compact_file_rows(store.record_path(record["task_id"]), "task_cache_residue", residue)
    except OSError as exc:
        evidence = [f"receipt: {type(exc).__name__}"]
    if evidence == record.get("task_cache_residue"):
        return False
    record["task_cache_residue"] = evidence
    return True


def _identity(pid: int | None) -> str | None:
    if not pid:
        return None
    try:
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        boot = Path("/proc/sys/kernel/random/boot_id").read_text().strip()
        return None if fields[0] == "Z" else f"{boot}:{fields[19]}"
    except (OSError, IndexError):
        return None


_LIVENESS_UNKNOWN: set[tuple[str, object]] = set()  # runs this process already reported as liveness unknown


def _observe(record: dict, *, placement_reconcile: bool = True) -> dict:
    if _spawn_expired(record):
        path = store.record_path(record["task_id"])
        with store.task_state_lock(path):
            current = store.read(record["task_id"], record["run_nonce"])
            if current.get("started_at") == record.get("started_at") and _spawn_expired(current):
                current.update(status="crashed", finished_at=store.now(),
                               returncode_reason="spawn_process_missing", error="spawn never produced a supervisor")
                store.replace(current, path)
            record = current
        item_owner.hand_over([record])
        if "orchestrator" not in record and _finished(record):
            _release_parent_stream_if_settled(record)
    if (record.get("schema_version") == 2 and record.get("status") in store.ACTIVE
            and record.get("pid") is None and record.get("admission_hold")):
        from lu_machinery.dispatcher.host_admission import heal_dead

        heal_dead(store.record_path(record["task_id"]), record)
        healed = _reread_run(record["task_id"], record["run_nonce"], record)
        if isinstance(healed, dict):
            item_owner.hand_over([healed])
            if "orchestrator" not in healed and _finished(healed):
                _release_parent_stream_if_settled(healed)
            return healed
        return record
    if (
        record.get("schema_version") == 2
        and record["status"] in store.ACTIVE
        and record.get("pid")
        and _identity(record["pid"]) != record.get("process_start")
    ):
        from lu_machinery.orchestration.dead_worker_state import worker_liveness

        # A changed identity proves death only from the PID view the supervisor ran in (#2502): from another
        # PID namespace (a bwrap --unshare-pid sandbox) the supervisor is invisible, so liveness is unknown
        # and no terminal state is written.
        alive = worker_liveness(record)
        if alive is not False:
            if alive is None and (run := (record["task_id"], record.get("run_nonce"))) not in _LIVENESS_UNKNOWN:
                _LIVENESS_UNKNOWN.add(run)  # once per run: wait observes on every poll
                print(f"dispatcher: task {record['task_id']} supervisor liveness unknown from this PID view; "
                      f"record left {record['status']}", file=sys.stderr)
            return record
        path = store.record_path(record["task_id"])
        recovered = None
        placed_run = None
        if _placed_server(record):
            try:
                placed_run = _open_placed_run(path, record)
            except FileNotFoundError:
                pass  # PlacementRun.create precedes prepare and start.
            except placement.PlacementError as exc:
                if exc.code not in {"placement_settings_invalid", "placement_server_ineligible"}:
                    raise
                return record  # An observer without a peer binding cannot prove it is quiet.
            if placed_run is not None:
                placed_run.recover_after_supervisor_death()
                recovered = placed_run.read()
        settled: dict | None = None
        with store.task_state_lock(path):
            current = store.read(record["task_id"], record["run_nonce"])
            if current is None:
                return record
            if current["status"] not in store.ACTIVE:
                settled = current
            else:
                current.update(status="crashed", finished_at=store.now(),
                               error=current.get("supervisor_error") or "supervisor exited without a result")
                if recovered is not None:
                    _project_placement(current, recovered)
                    verdict_record.mark(current)
                if _placed_server(current):
                    current["provider_pgid"] = None  # there was never a local provider process
                crashed_agent = current.get("agent")
                if current.get("session") is None and isinstance(crashed_agent, str) and crashed_agent in session_retention.SUPPORTED_PROVIDERS:
                    if placed_srv := _placed_server(current):
                        current["session"] = session_retention.missing_session(
                            crashed_agent,
                            server=str(placed_srv),
                            account=_session_account(current),
                            reason="supervisor_crashed_before_placement_recovery",
                        )
                    else:
                        crashed_logs = current.get("log_paths")
                        raw_stdout = crashed_logs.get("stdout") if isinstance(crashed_logs, dict) else None
                        crashed_stdout = (
                            Path(raw_stdout) if isinstance(raw_stdout, str) and raw_stdout
                            else path.parent / "logs" / f"{current['task_id']}.stdout.log"
                        )
                        try:
                            current["session"] = _finalize_local_session(
                                current, _spec(current, {}), path,
                                stdout_path=crashed_stdout, invocation_env=None, start_refusal=None,
                            )
                        except (OSError, ValueError, RuntimeError) as exc:
                            current["session"] = session_retention.missing_session(
                                crashed_agent,
                                server="main",
                                account=_session_account(current),
                                reason=f"observe_session_error:{type(exc).__name__}",
                            )
                _discard_read_only_scratch(current)  # a killed supervisor never reached its own cleanup
                current["duration_s"] = (
                    datetime.fromisoformat(current["finished_at"]) - datetime.fromisoformat(current["started_at"])
                ).total_seconds()
                if not _peer_only_reader(current):
                    current.update(git.snapshot_delivery(_spec(current, {}), current))
                    if "placement_open_stack" in current and current["status"] == "done":
                        _enforce_delivery(current)
                change_audit.settle(current, _spec(current, {}).worktree, placed=bool(_placed_server(current)))
                if current.get("worktree_disposition_reason") != "task_record_damaged":
                    current["log_compression"] = {"stdout": "deferred", "stderr": "deferred"}
                store.replace(current, path)
                if current.get("worktree_disposition_reason") != "task_record_damaged":
                    _reap_settled(current, patience=0)
                    store.replace(current, path, require_existing=True)
                settled = current
        record.clear()
        record.update(settled)
        if placed_run is not None and placement_reconcile:
            verdict_record.settle(record)
            reconcile_placement(path.parent, placed_run.hands, placed_run.settings,
                                settled_run=(record["task_id"], record["run_nonce"]))
            if scratch.pending(record):
                _settle_placed_task_scratch(path, record, placed_run)
        item_owner.hand_over([record])
        if "orchestrator" not in record and _finished(record):
            _release_parent_stream_if_settled(record)
    if placement_reconcile and verdict_record.unfinished(record):
        from lu_machinery.orchestration.dead_worker_state import worker_liveness

        if worker_liveness(record) is False:  # a living supervisor records it itself
            verdict_record.settle(record)
    return record


def _dispatcher_code() -> dict:
    """The checkout whose dispatcher supervises this task: its HEAD, whether its code is unmodified, and sealed.

    Recorded when the supervisor starts and again when it settles. A review-contract canary
    needs both to be the same clean, read-only checkout at the head it reviewed (#12399). An
    unreadable checkout records ``head`` None, which no canary accepts.

    Only a Git checkout attests, and only when this file is loaded through no symbolic link
    from ``<top level>/<package>/dispatcher/worker.py``, where the top level is the parent
    of the package directory: the in-tree copy's product checkout, or a standalone or linked
    machinery worktree. An installed distribution (site-packages, even inside a product
    checkout's venv) is no such top level, so product Git never attests it.

    ``clean`` compares bytes, never the index or ``git status``: every regular file in HEAD's
    tree must hash to its blob, and every file on disk outside root Git metadata must be
    in that tree. Ignore rules, assume-unchanged and skip-worktree flags, filters
    and replace refs cannot hide a change. Python may run cached bytecode in place of a source,
    so a ``__pycache__`` file is untracked like any other: an attesting dispatcher runs on a
    fresh checkout without caches. Any probe error, link, file that is not regular, or other
    tree entry is unclean; an untracked file is never opened.

    ``read_only`` is true only when creating a file in every checkout directory fails with
    ``EROFS`` and every file outside Git metadata sits on a read-only mount (``statvfs``), so a writable bind
    mount over one file is caught: the checkout is a read-only mount for this process (the
    canary's read-only image), and no participating process, nested sandboxes included, can
    have written code or a cache there. Any other outcome, including a writable directory or
    file, or another error, is false.
    """
    import errno
    import tomllib

    from lu_machinery.common.git_context import sanitized_git_env

    loaded = os.path.abspath(__file__)
    root = Path(loaded).parents[2]  # <top level>/<package>/dispatcher/worker.py
    package = Path(loaded).parents[1].name  # the machinery package directory
    # Inline config, repository redirects and replace refs cannot steer the probes.
    env = {**sanitized_git_env(strip_config_injection=True), "GIT_NO_REPLACE_OBJECTS": "1"}

    def git_out(*args: str) -> str | None:
        try:
            return subprocess.run(["git", "--no-replace-objects", *args], cwd=root, env=env, capture_output=True,
                                  check=True, timeout=30).stdout.decode()
        except (OSError, subprocess.SubprocessError, UnicodeDecodeError):
            return None

    def read(path: str) -> bytes:
        # A FIFO or device swapped in after the walk's check must not block the open.
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise OSError(f"{path} is not a regular file")
            return handle.read()

    def unreadable(exc: OSError) -> None:
        raise exc

    def unmodified(top: str, listing: str, algorithm: str) -> bool:
        blobs: dict[str, str] = {}
        for entry in filter(None, listing.split("\0")):
            meta, _, path = entry.partition("\t")
            mode, kind, oid = meta.split(" ")
            if kind != "blob" or mode not in {"100644", "100755"}:
                return False  # a link or submodule is never attested code
            blobs[path] = oid
        if f"{package}/dispatcher/worker.py" not in blobs:
            return False
        directories = {str(parent).replace(os.sep, "/") for path in blobs for parent in Path(path).parents}
        seen: set[str] = set()
        # Any tracked top-level tree can shadow an import, not only the package.
        for current, dirs, files in os.walk(top, onerror=unreadable):
            if current == top:
                dirs[:] = [name for name in dirs if name != ".git"]
                files = [name for name in files if name != ".git"]
            for name in (*dirs, *files):
                path = os.path.join(current, name)
                if stat.S_ISLNK(os.lstat(path).st_mode):
                    return False
                relative = os.path.relpath(path, top).replace(os.sep, "/")
                if name in dirs:
                    if relative not in directories:
                        return False
                    continue
                if relative not in blobs or not stat.S_ISREG(os.lstat(path).st_mode):
                    return False
                data = read(path)
                if hashlib.new(algorithm, b"blob %d\0" % len(data) + data).hexdigest() != blobs[relative]:
                    return False
                seen.add(relative)
        return seen == set(blobs)

    def sealed(top: str) -> bool:
        for current, dirs, files in os.walk(top, onerror=unreadable):
            if current == top:
                dirs[:] = [name for name in dirs if name != ".git"]
                files = [name for name in files if name != ".git"]
            try:
                # An unnamed file leaves nothing behind if the directory is writable.
                os.close(os.open(current, os.O_WRONLY | os.O_TMPFILE, 0o600))
                return False
            except OSError as exc:
                if exc.errno != errno.EROFS:
                    return False
            # A file can be its own mount, even below an otherwise sealed tree.
            if not all(os.statvfs(os.path.join(current, name)).f_flag & os.ST_RDONLY for name in files):
                return False
        return True

    def attest() -> dict | None:
        # Never ask Git to search ancestors of an installed package. A standalone
        # source checkout identifies its project before any Git subprocess runs.
        if not (root / ".git").exists():
            return None
        if not in_tree_source() and (
            tomllib.loads(read(str(root / "pyproject.toml")).decode()).get("project", {}).get("name") != "lu-machinery"
        ):
            return None
        top = (git_out("rev-parse", "--show-toplevel") or "").rstrip("\n")
        if (
            not top
            or loaded != os.path.realpath(loaded)  # no link anywhere on the loaded path
            or loaded != os.path.join(top, package, "dispatcher", "worker.py")
            or str(root) != top
        ):
            return None
        head = (git_out("rev-parse", "--verify", "--quiet", "HEAD^{commit}") or "").strip() or None
        listing = git_out("ls-tree", "-r", "-z", "--full-tree", f"{head}^{{tree}}") if head else None
        algorithm = (git_out("rev-parse", "--show-object-format") or "").strip()
        try:
            clean = listing is not None and algorithm in {"sha1", "sha256"} and unmodified(top, listing, algorithm)
        except Exception:  # an unreadable or unexpected file is unclean, never a supervisor failure
            clean = False
        try:
            read_only = sealed(top)
        except Exception:  # no O_TMPFILE, or an unreadable directory: not proven read-only
            read_only = False
        return {"root": str(root), "head": head, "clean": clean, "read_only": read_only}

    try:
        attested = attest()
    except Exception:  # an unresolvable location attests nothing, never a supervisor failure
        attested = None
    # Product Git metadata cannot attest the installed distribution.
    return attested or {
        "root": str(root if in_tree_source() else (configured_primary_root() or state_root())),
        "head": None, "clean": False, "read_only": False,
    }


def _discard_read_only_scratch(record: dict) -> None:
    """Remove a dispatched Codex read-only task's scratch; residue is recorded, never raised."""
    if record["agent"] == "codex" and record["mode"] == "read-only" and (
        residue := discard_dispatch_lease(record["task_id"], record.get("read_only_scratch"))
    ):
        record["read_only_scratch_cleanup"] = residue


def _spawn_expired(record: dict) -> bool:
    """Recover old pid-less launches, preserving a live or unprovable setup owner."""
    from lu_machinery.orchestration import dispatch_admission

    if (record.get("schema_version") != 2 or record.get("status") != "spawning"
            or record.get("pid") is not None or record.get("admission_hold") or record.get("worktree_prep")
            or any(name.startswith("launch_") for name in record)):
        return False
    try:
        started = datetime.fromisoformat(record["started_at"].replace("Z", "+00:00"))
        age = (datetime.now(UTC) - started.replace(tzinfo=started.tzinfo or UTC)).total_seconds()
    except (KeyError, TypeError, ValueError, AttributeError):
        return False
    return age > dispatch_admission.PIDLESS_SPAWNING_GRACE_S


def _stream_attestation(source: str, model: str | None) -> dict:
    """A record's model attestation from that provider's own stream-json, pending until the stream names one."""
    return dict(resolved_model=model if model is not None else "unknown", resolved_model_known=model is not None,
                resolved_model_source=source if model is not None else "pending")


def _submitted_prompt_already_published(record: dict, prompt: bytes, failed: str | None) -> bool:
    """True when exclusive prompt publication collided with the submitted bytes.

    ``store.create`` writes ``record["prompt_file"]`` with ``"xb"`` (``store.py``). A review
    brief is often already that path: ``--prompt-file batch_state/tasks/<task_id>.prompt``.
    The exclusive create then raises ``FileExistsError`` before any supervisor exists, and
    ``start`` records ``spawn_setup_failed``. The same bytes are the prompt this launch
    would publish, so the collision is the source file, not a foreign occupant. A different
    file, a symlink, or a ``FileExistsError`` from another path still fails closed.
    """
    expected = record.get("prompt_file")
    if not isinstance(failed, str) or not isinstance(expected, str) or not expected:
        return False
    if os.path.normpath(failed) != os.path.normpath(expected):
        return False
    path = Path(expected)
    try:
        info = path.lstat()
        held = path.read_bytes() if stat.S_ISREG(info.st_mode) else None
    except OSError:
        return False
    return held == prompt


def _launch_cleanup_text(exc: BaseException) -> str:
    return f"{type(exc).__name__}: {exc}"[:300]


def _record_failed_launch(path: Path, spec: TaskSpec, record: dict, exc: BaseException,
                          cleanup_error: BaseException | None = None) -> None:
    """Record the launch error. A cleanup failure is a separate field, never that error."""
    settled = None
    with store.task_state_lock(path):
        current = store.read(spec.task_id, missing_ok=True)
        if (current is None or current.get("run_nonce") != record["run_nonce"]
                or current.get("status") not in store.ACTIVE):
            return
        fields = (dict(exc.fields) if isinstance(exc, admission.LaunchRefused) else
                  dict(status="failed" if current.get("pid") is None else "crashed",
                       error="supervisor launch failed"))
        explicit_reason = fields.get("returncode_reason") if isinstance(exc, admission.LaunchRefused) else None
        reason = (
            explicit_reason
            if isinstance(explicit_reason, str) and explicit_reason
            else fields["error"].split(":", 1)[0]
            if isinstance(exc, admission.LaunchRefused)
            else "spawn_setup_failed"
            if current.get("pid") is None
            else "supervisor_launch_failed"
        )
        if not isinstance(exc, admission.LaunchRefused):
            fields["error"] = f"{reason}: {type(exc).__name__}"
        if reason in {
            "spawn_setup_failed",
            "dispatch_fallback_refused",
            "dispatch_isolation_failed",
            "worker_spawn_failed",
            "worker_memory_cap_unverified",
        }:
            # start() sends the launch payload only after placement returns and the PID is recorded.
            fields.update(usage=None, never_started_reason=(
                StartRefusal.SETUP if reason == "spawn_setup_failed" else StartRefusal.PLACEMENT))
        if (isinstance(exc, admission.LaunchRefused) and not exc.never_started
                and reason in {"dispatch_isolation_failed", "dispatch_fallback_refused"}):
            # A scope launch ran or ended ambiguously: record launch evidence so per-turn child cap
            # and settlement never exclude this record as a verified pre-launch refusal.
            fields["launch_mode"] = "scope"
        if isinstance(exc, admission.LaunchRefused) and exc.never_started:
            # Distinguish "no provider" from a supervisor lost before it reported its group.
            # Otherwise worktree settlement records provider_liveness_unknown for a refused launch.
            fields["provider_pgid"] = None
        if cleanup_error is not None:
            fields["launch_cleanup_error"] = _launch_cleanup_text(cleanup_error)
        current.update(fields, finished_at=store.now(), returncode_reason=reason)
        store.replace(current, path)
        settled = current
    if settled is not None:
        item_owner.hand_over([settled])
        _release_parent_stream_if_settled(settled)


def _guard_launch_cleanup(path: Path, spec: TaskSpec, record: dict, exc: BaseException) -> None:
    """Record the failed launch. A cleanup failure is logged and kept on the record; the launch error still propagates."""
    try:
        _record_failed_launch(path, spec, record, exc)
    except BaseException as cleanup_exc:
        logging.getLogger(__name__).warning(
            "launch cleanup failed for %s: %s", spec.task_id, _launch_cleanup_text(cleanup_exc))
        try:
            _record_failed_launch(path, spec, record, exc, cleanup_exc)
        except BaseException as again:
            logging.getLogger(__name__).warning(
                "launch cleanup failed for %s: %s", spec.task_id, _launch_cleanup_text(again))


def _take_over_from_seat(turn: dict) -> None:
    """Give a starting turn the live runs that a T3 Code seat before it on the stream leaves. They need no parent field."""
    try:
        left = seat_parent.taken_over(turn["orchestrator"]["stream"], turn["run_nonce"])
    except (OSError, ValueError, LookupError, TypeError, RuntimeError, sqlite3.Error) as exc:
        # The turn must start. Its workers still end and report to whoever holds the stream.
        print(f"dispatcher: the workers of the seat before this turn are unknown: {type(exc).__name__}", file=sys.stderr)
        return
    known = turn.get(lineage.ADOPTED_CHILDREN_KEY) or []
    if new := [run for run in left if run not in known]:
        turn[lineage.ADOPTED_CHILDREN_KEY] = [*known, *new]


def start(spec: TaskSpec, record: dict, prompt: bytes, hard_timeout: float, *, progress: dict | None = None,
          scope_limits: tuple[int, int, float] | None = None,
          memory_limits: admission.dispatch_isolation.ScopeMemoryLimits | None = None) -> None:
    """Publish the task record and spawn its supervisor.

    ``progress`` is the caller's launch progress: ``progress["record"]`` is set immediately before the record
    that names the prompt file can be published, and ``progress["started"]`` immediately before the first
    supervisor spawn attempt, so a failure before it (record, prompt or log setup) proves no supervisor ran.
    ``scope_limits`` (an orchestrator turn's ``RuntimeMaxSec``, ``TimeoutStopSec`` and latest scope start)
    bounds a scope launch and refuses the plain-process fallback. A launch refused before any of its processes
    started (``LaunchRefused.never_started``) sets ``progress["refused_before_start"]`` once its failure is recorded.
    ``memory_limits`` are the scope's memory limits if the caller has read them; else they are read here.
    """
    from lu_machinery.orchestration import dispatch_isolation
    from lu_machinery.orchestration.dispatch_admission import new_admission_hold

    source = getattr(providers.load(spec.agent), "MODEL_SOURCE", None)
    if source:
        record.update(_stream_attestation(source, None))
    if not record.get("admission_hold"):
        record["admission_hold"] = new_admission_hold(record["run_nonce"])
    path = store.record_path(spec.task_id)
    _, stderr_path = store.name_stream_logs(record, path)
    cap_mode = _worker_cap_mode(record, getattr(spec, "mode", None) or record.get("mode"))
    try:
        if progress is not None:
            progress["record"] = True  # from here a record of this run may name the prompt file
        # A borrowed tree attaches here under the repository lock. For a new tree, the
        # reservation already persisted in the admission hold takes precedence at create().
        if "worktree_path" in record:
            record["worktree_reserved_at"] = store.now()
        predecessor = None
        if "orchestrator" in record:
            predecessor = lineage.adopt(record, prompt, lease_digest=(progress or {}).get("predecessor_lease_digest"))
            _take_over_from_seat(record)
        try:
            store.create(record, prompt)
        except FileExistsError as exc:
            if not _submitted_prompt_already_published(record, prompt, exc.filename):
                raise
        if predecessor is not None:
            lineage.record_adoption(predecessor, {"task_id": spec.task_id, "run_nonce": record["run_nonce"]})
        if memory_limits is None and isinstance(cap_mode, str):
            try:
                memory_limits = admission.worker_scope_memory_limits(cap_mode)
            except (OSError, ValueError) as exc:
                message = f"worker memory cap config invalid: {exc}"[:500]
                raise admission.LaunchRefused(
                    message,
                    {
                        "status": "failed",
                        "error": f"worker_memory_cap_unverified: {message}",
                        "returncode_reason": "dispatch_isolation_failed",
                    },
                    never_started=True,
                ) from None
        effective_scope_limits: dispatch_isolation.ScopeLimits | tuple[int, int, float] | None
        if scope_limits is not None:
            effective_scope_limits = dispatch_isolation.ScopeLimits(
                runtime_max_s=scope_limits[0],
                stop_timeout_s=scope_limits[1],
                start_by=scope_limits[2],
                memory=memory_limits,
                allow_fallback=False,
            )
        elif memory_limits is not None:
            effective_scope_limits = dispatch_isolation.ScopeLimits(memory=memory_limits)
        else:
            effective_scope_limits = None
        stderr_path.parent.mkdir(exist_ok=True, mode=0o700)
        with open(stderr_path, "ab", opener=lambda p, f: os.open(p, f, 0o600)) as err:
            mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGINT})
            try:
                # The spawn's inputs can refuse (a root conflict, #2067); they are read before the start marker, so
                # such a refusal still proves no supervisor ran.
                cwd = state_root()
                env = {**_supervisor_trace_env(record), "LEARN_UKRAINIAN_DISPATCH_TASK_ID": spec.task_id,
                       "LEARN_UKRAINIAN_DISPATCH_AGENT": spec.agent}
                if progress is not None:
                    progress["started"] = True  # from here on a supervisor may run
                process, launch = admission.spawn_supervisor(
                    [sys.executable, "-I", "-m", "lu_machinery.dispatcher.worker", str(path)],
                    task_id=spec.task_id, run_nonce=record["run_nonce"], cwd=cwd,
                    stderr=err, stderr_log=stderr_path, env=env,
                    **({} if effective_scope_limits is None else {"scope_limits": effective_scope_limits}),
                )
            finally:
                signal.pthread_sigmask(signal.SIG_SETMASK, mask)
        record.update(pid=process.pid, process_start=_identity(process.pid), **launch)
        if record.get("launch_mode") == "scope":
            # Crash recovery reads the scope's members to prove the whole task tree has exited.
            record["launch_cgroup"] = _cgroup(process.pid)
            if memory_limits is not None:
                record["worker_memory_cap_bytes"] = memory_limits.memory_max_bytes
                record["worker_memory_swap_max_bytes"] = memory_limits.memory_swap_max_bytes
        if scope_limits is not None:
            record["scope_runtime_max_s"] = scope_limits[0]
            record["scope_stop_timeout_s"] = scope_limits[1]
        store.replace(record, path)
        payload = json.dumps({"options": spec.options, "hard_timeout": hard_timeout}).encode()
        process.stdin.write(payload)
        process.stdin.close()
    except BaseException as exc:
        # create() can publish the record before prompt/log setup fails. Never
        # overwrite another run, or a supervisor that has already settled.
        # Recording that failure is cleanup: its own error must not replace the launch error.
        _guard_launch_cleanup(path, spec, record, exc)
        if progress is not None and isinstance(exc, admission.LaunchRefused) and exc.never_started:
            progress["refused_before_start"] = True
        raise


class _Cancelled(Exception):
    pass


def _spec(record: dict, options: dict) -> TaskSpec:
    merged_options = {**record.get("options", {}), **options}
    orchestrator = record.get("orchestrator")
    if isinstance(orchestrator, dict) and isinstance(orchestrator.get("stream"), str):
        merged_options.setdefault("orchestrator_stream", orchestrator["stream"])
    if isinstance(record.get("run_nonce"), str) and "orchestrator" in record:
        merged_options.setdefault("orchestrator_run_nonce", record["run_nonce"])
    return TaskSpec(
        record["task_id"],
        record["agent"],
        record["model"],
        record["effort"],
        record["mode"],
        # TaskSpec also describes local providers. Fail closed if a peer-only launch ever tries a local cwd.
        Path(os.devnull) if _peer_only_reader(record) else Path(record["worktree_path"]),
        Path(record["prompt_file"]),
        Path(record["result_file"]),
        record["claude_account"],
        record["provider"],
        merged_options,
        codex_account=record.get("codex_account"),
        agy_account=record.get("agy_account"),
    )


def _outside_cause(paths, owned) -> str | None:
    from lu_machinery.guardrails.delegate_ownership import sanitize_for_display
    from lu_machinery.secret_redactor import redact_text

    outside = ownership.outside_owned(paths, owned)
    if not outside:
        return None
    cause = "outside_owned_paths: " + ", ".join(sanitize_for_display(redact_text(path)) for path in outside)
    return cause if len(cause) <= 1024 else cause[:1009] + "... (truncated)"


def _verification_cause(exc: Exception) -> str:
    """Name what stopped the ownership check: the failing Git step, or the check's own refusal."""
    detail = str(exc) if isinstance(exc, git.VerificationFetchError) else ownership.failure_detail(exc)
    return f"owned_paths_verification_failed: {detail}"[:200]


def _savant_draft(record: dict) -> list[str] | None:
    """The paths of a Savant write run's draft patch, from its verified boundary receipt; None for any other run.

    The launcher staged the patch beside the task record after the sandbox exited (``write_boundary``); the run
    left the worktree untouched, so a normal worker applies the patch and lands it (docs/runbooks/savant.md).
    A long list is a task artifact whose digest and count the record holds (#1927). A malformed path list, or an
    artifact that fails its check, reads as empty, never as its well-formed part.
    """
    boundary = record.get("write_boundary")
    draft = boundary.get("import") if isinstance(boundary, dict) else None
    if (record.get("agent") != "opencode" or record.get("provider") != SAVANT_PROVIDER or not isinstance(draft, dict)
            or draft.get("status") != "drafted"):
        return None
    paths = draft.get("paths")
    if isinstance(paths, dict):
        try:
            paths = store.read_file_rows(store.record_path(record["task_id"]), write_boundary.DRAFT_PATHS_FIELD, paths)
        except (OSError, ValueError, RecursionError):
            return []
    return paths if isinstance(paths, list) and all(isinstance(path, str) and path for path in paths) else []


def _savant_write(record: dict) -> bool:
    return bool((record.get("agent"), record.get("provider"), record.get("mode")) == ("opencode", SAVANT_PROVIDER,
                                                                                     "workspace-write"))


def _settle_savant_patch(record: dict, task_file: Path, descriptor: int | None) -> None:
    """Name a Savant write run's patch ``<task>.patch`` when it settles ``done`` (``_keep_savant_patch``).

    Called at the supervisor's publication cutoff, once the status is final and before it is published. The
    deliverable is the ``done`` record's ``write_boundary.import.patch_sha256``: a landing worker applies a patch
    file only after checking it against that digest (docs/runbooks/savant.md). A ``<task>.patch`` beside any other
    record is never trusted, and a ``done`` record without its file is never landable, so no other path names or
    removes it.
    """
    if not _savant_write(record):
        return
    if record["status"] == "done" and (cause := _keep_savant_patch(record, task_file, descriptor)):
        record.update(status="no_deliverable", error=cause, no_deliverable_reason=cause)


def _keep_savant_patch(record: dict, task_file: Path, descriptor: int | None) -> str | None:
    """Link the supervisor's unnamed patch file as ``<task>.patch``; the refusal, or None.

    The launcher wrote the patch into ``descriptor``, an ``O_TMPFILE`` the supervisor opened. It must still be
    unnamed and hold exactly the size and SHA-256 the receipt names. That very file is linked, never replacing an
    existing path. The link names the task directory by descriptor and the file by its basename, so CPython
    calls ``linkat`` with ``AT_SYMLINK_FOLLOW`` on every supported version (a bare ``os.link`` of the
    ``/proc/self/fd`` path calls ``link`` on 3.12, which does not follow it and fails ``EXDEV``).
    """
    paths = _savant_draft(record)
    if paths is None:
        return "savant_draft_missing"
    draft = record["write_boundary"]["import"]
    digest, size = draft.get("patch_sha256"), draft.get("bytes")
    if not paths or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest) or (
            type(size) is not int or size <= 0):
        return "savant_draft_receipt_malformed"
    if descriptor is None:
        return "savant_draft_patch_missing_or_changed"
    try:
        info, hasher, read = os.fstat(descriptor), hashlib.sha256(), 0
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 0 or info.st_size != size:
            return "savant_draft_patch_missing_or_changed"
        while chunk := os.pread(descriptor, 1 << 20, read):
            hasher.update(chunk)
            read += len(chunk)
        if read != size or hasher.hexdigest() != digest:
            return "savant_draft_patch_missing_or_changed"
        final = write_boundary.draft_patch(task_file)
        directory = os.open(final.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            os.link(f"/proc/self/fd/{descriptor}", final.name, dst_dir_fd=directory, follow_symlinks=True)
        finally:
            os.close(directory)
    except OSError:
        return "savant_draft_patch_missing_or_changed"
    draft["patch"] = str(final)
    return None


_PRE_LAUNCH_TERMINAL_REASONS = frozenset({
    "spawn_process_missing",
    "dispatch_died_after_admission",
    "spawn_setup_failed",
})


def _placement_released(record: dict) -> bool:
    """A local scope cannot prove a peer stopped. Only reconciliation retires an admitted peer charge."""
    if placement.is_local_task(record):
        return True
    server = _placed_server(record)
    if not server or server != record.get("server"):
        return False
    try:
        root = placement.state_directory(store.record_path(record["task_id"]).parent)
        return placement.ChargeIndex(root).lookup(server, record["task_id"], record["run_nonce"]) is None
    except (OSError, ValueError, KeyError, TypeError):
        return False


def _terminal_child_unsettled_state(other: dict) -> str | None:
    """Return ``'live'`` or ``'unknown'`` when a terminal child lacks proof that its processes and services stopped."""
    from lu_machinery.dispatcher import queue
    from lu_machinery.orchestration import dispatch_isolation
    from lu_machinery.orchestration.dispatch_admission import (
        NEVER_STARTED_LAUNCH_FIELDS,
        classify_never_started_refusal,
    )

    is_pre_launch_refusal, refusal_contradiction = classify_never_started_refusal(other)
    if refusal_contradiction is not None:
        return "unknown"
    disp_reason = other.get("worktree_disposition_reason")
    if disp_reason is not None and not isinstance(disp_reason, str):
        return "unknown"
    survivors = other.get("fallback_survivors")
    if survivors is not None and not isinstance(survivors, dict):
        return "unknown"
    launch_mode = other.get("launch_mode")
    if launch_mode is not None and not isinstance(launch_mode, str):
        return "unknown"
    rc_reason = other.get("returncode_reason")
    if rc_reason is not None and not isinstance(rc_reason, str):
        return "unknown"

    queued_cancelled = (
        other.get("status") == "cancelled"
        and isinstance(other.get("admission_queue"), dict)
        and other.get("error") == queue._CANCELLED
        and all(other.get(k) is None for k in NEVER_STARTED_LAUNCH_FIELDS)
    )
    pre_launch_terminated = is_pre_launch_refusal or queued_cancelled or (
        isinstance(rc_reason, str)
        and rc_reason in _PRE_LAUNCH_TERMINAL_REASONS
        and all(other.get(k) is None for k in NEVER_STARTED_LAUNCH_FIELDS)
    )
    if pre_launch_terminated and any(
        other.get(k) is not None for k in ("provider_started_at", "first_output_at", "last_output_at")
    ):
        return "unknown"
    if disp_reason == "provider_processes_alive" or (isinstance(survivors, dict) and bool(survivors)):
        return "live"
    # Retention is a snapshot. A verified refusal never launched, and a named scope can
    # prove whole-tree exit afresh below. A fallback group cannot rule out escaped descendants.
    if disp_reason == "task_record_damaged" or (
        disp_reason == "provider_liveness_unknown" and not pre_launch_terminated
        and not (launch_mode == "scope" and other.get("launch_unit"))
    ):
        return "unknown"
    try:
        listed_services = dispatch_isolation.listed_task_services(other)
    except Exception:
        return "unknown"
    if listed_services is None:
        return "unknown"
    stops = other.get("task_service_stops")
    if stops is not None and (not isinstance(stops, list) or any(
        not isinstance(row, dict) or row.get("postcondition") != "true" for row in stops
    )):
        return "unknown"
    if listed_services:
        stopped_units = {
            row.get("unit")
            for row in (stops if isinstance(stops, list) else ())
            if isinstance(row, dict) and row.get("postcondition") == "true" and isinstance(row.get("unit"), str)
        }
        if not set(listed_services).issubset(stopped_units):
            return "unknown"
    if not pre_launch_terminated:
        if not _placement_released(other):
            return "unknown"
        has_launch_evidence = (
            launch_mode in {"scope", "popen-fallback"}
            or other.get("pid") is not None
            or other.get("provider_pgid") is not None
            or other.get("launch_unit") is not None
            or other.get("launch_cgroup") is not None
        )
        if not has_launch_evidence:
            return "unknown"
        try:
            alive = _provider_alive(other)
        except Exception:
            return "unknown"
        if alive is True:
            return "live"
        if alive is None:
            return "unknown"
    # Scope launches prove full process-tree exit via _provider_alive(other) is False above, and pre-launch
    # terminations never started a supervisor; a missing worktree_disposition alone does not leave them unsettled.
    # Non-scope workspace-write launches still require worktree_disposition because fallback survivors are only
    # bounded by the supervisor's own settlement sweep.
    if (not pre_launch_terminated and launch_mode != "scope"
            and other.get("mode") == "workspace-write" and other.get("worktree_path")
            and other.get("worktree_disposition") is None):
        return "unknown"
    return None


def _scan_turn_children(record: dict) -> dict:
    """Inspect every child task dispatched by this turn; fail closed on unreadable or unknown records.

    Both hot and archived stores are scanned strictly under ``task_archive_lock`` so a damaged,
    misnamed, or unreadable file in either store cannot hide a live or unsettled child. Foreign
    JSON files that ``parse_task_record`` classifies as non-records (``None``) are skipped. An
    absent archive directory is ignored, while an existing archive that cannot be enumerated fails
    closed.

    A file last written before this turn started (``store.run_cutoff``) is not opened: a child names its
    parent when its record is created, so whatever that file holds, it is no child of this turn. Only an
    adopted child can be older, so the scan then goes back to the start of the oldest one, and reads every
    file when the record of one of those runs cannot say when it started.
    """
    from lu_machinery.dispatcher import placement, queue
    from lu_machinery.orchestration.dispatch_admission import (
        _is_valid_run_identity,
        is_safe_identical_copy,
        scan_record_candidates,
    )
    from lu_machinery.orchestration.task_record_store import (
        ARCHIVE_DIR_NAME,
        TaskIdentityMismatch,
        parse_task_record,
        task_archive_lock,
        written_before,
    )

    own_id = record.get("task_id")
    own_nonce = record.get("run_nonce")
    # Runs taken over from the turn that handed off to this one; their records still name that turn as parent.
    adopted = {(row["task_id"], row["run_nonce"]) for row in record.get(lineage.ADOPTED_CHILDREN_KEY) or ()}
    cutoffs = [store.run_cutoff(record)]
    try:
        cutoffs += [store.run_cutoff(store.read(*child) or {}) for child in adopted]
    except (OSError, ValueError):
        cutoffs.append(None)
    known = [cutoff for cutoff in cutoffs if cutoff is not None]
    cutoff = min(known) if len(known) == len(cutoffs) else None
    children: dict[tuple[str, str | None, str | None], dict] = {}
    live: list[str] = []
    unknown: list[str] = []
    unreadable: list[str] = []
    try:
        root = store.tasks_dir()
    except (OSError, ValueError):
        return {"children": [], "live": [], "unknown": [], "unreadable": ["tasks_dir_unavailable"]}

    def classify(other: dict, fallback_name: str, fallback_key: str) -> None:
        tid = other.get("task_id")
        if tid == own_id:
            return
        parent_nonce = other.get("parent_run_nonce")
        nonce_malformed = parent_nonce is not None and not _is_valid_run_identity(parent_nonce)
        if (tid, other.get("run_nonce")) not in adopted and (other.get("parent_task_id") != own_id or (
                not nonce_malformed and parent_nonce is not None and _is_valid_run_identity(own_nonce)
                and parent_nonce != own_nonce)):
            return
        child_id = tid if isinstance(tid, str) and _is_valid_run_identity(tid) else fallback_name
        child_nonce = other.get("run_nonce")
        child_status = other.get("status")
        valid_nonce = isinstance(child_nonce, str) and _is_valid_run_identity(child_nonce)
        run_key = (child_id, child_nonce, None) if valid_nonce else (child_id, None, fallback_key)
        child_started = other.get("started_at") if isinstance(other.get("started_at"), str) else None
        child_finished = other.get("finished_at") if isinstance(other.get("finished_at"), str) else None
        children.setdefault(
            run_key,
            {
                "task_id": child_id,
                "run_nonce": child_nonce if valid_nonce else None,
                "status": child_status if isinstance(child_status, str) else None,
                "started_at": child_started,
                "finished_at": child_finished,
            },
        )
        if isinstance(child_status, str) and child_status in store.ACTIVE:
            live.append(child_id)
        elif nonce_malformed or not valid_nonce or not isinstance(child_status, str) or child_status not in store.TERMINAL:
            unknown.append(child_id)
        elif unsettled := _terminal_child_unsettled_state(other):
            (live if unsettled == "live" else unknown).append(child_id)

    def read_regular_no_follow(path: Path) -> bytes:
        flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0)
        fd = os.open(path, flags)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError(f"non-regular task record {path.name}")
        except BaseException:
            os.close(fd)
            raise
        with os.fdopen(fd, "rb") as handle:
            return handle.read()

    def scan_entry(listed: Path, label_prefix: str, key_prefix: str) -> None:
        label = f"{label_prefix}{listed.name}"
        try:
            raw = read_regular_no_follow(listed)
            parsed = parse_task_record(listed, raw)
        except TaskIdentityMismatch as exc:
            if not is_safe_identical_copy(exc):
                unreadable.append(label)
            return
        except (OSError, ValueError, RecursionError):
            unreadable.append(label)
            return
        if parsed is None:
            return
        if not isinstance(parsed, dict) or not _is_valid_run_identity(parsed.get("task_id")):
            unreadable.append(label)
            return
        classify(parsed, listed.stem, f"{key_prefix}:{listed.name}")

    try:
        with task_archive_lock(root):
            # Snapshot admission-queue tickets BEFORE scanning hot/archive records so a child that
            # transitions from ticket to task record mid-scan is guaranteed to be seen in at least one.
            queued_snapshot: list[dict] = []
            queue_dir = root / queue.DIRECTORY
            try:
                queue_stat = queue_dir.lstat()
            except FileNotFoundError:
                queue_present = False
            except OSError:
                queue_present = False
                unreadable.append(queue.DIRECTORY)
            else:
                if stat.S_ISDIR(queue_stat.st_mode):
                    queue_present = True
                else:
                    queue_present = False
                    unreadable.append(queue.DIRECTORY)
            if queue_present:
                try:
                    queue_names = sorted(name for name in os.listdir(queue_dir) if name.endswith(".json"))
                except OSError:
                    unreadable.append(queue.DIRECTORY)
                    queue_names = []
                for name in queue_names:
                    ticket_path = queue_dir / name
                    try:
                        raw = read_regular_no_follow(ticket_path)
                        parsed_ticket = json_depth.loads(raw, max_depth=placement._JSON_MAX_DEPTH)
                    except FileNotFoundError:
                        continue  # unlinked concurrently; the hot record scan below sees any created record
                    except (OSError, ValueError, RecursionError):
                        unreadable.append(f"{queue.DIRECTORY}/{name}")
                        continue
                    if not isinstance(parsed_ticket, dict):
                        unreadable.append(f"{queue.DIRECTORY}/{name}")
                        continue
                    queued_snapshot.append(parsed_ticket)
            for listed in scan_record_candidates(root):
                if not written_before(listed, cutoff):
                    scan_entry(listed, "", "hot")
            archive_dir = root / ARCHIVE_DIR_NAME
            try:
                archive_dir.lstat()
            except FileNotFoundError:
                archive_present = False
            except OSError:
                archive_present = False
                unreadable.append(ARCHIVE_DIR_NAME)
            else:
                archive_present = True
            if archive_present:
                try:
                    archive_candidates = scan_record_candidates(archive_dir)
                except OSError:
                    unreadable.append(ARCHIVE_DIR_NAME)
                    archive_candidates = []
                for listed in archive_candidates:
                    if not written_before(listed, cutoff):
                        scan_entry(listed, f"{ARCHIVE_DIR_NAME}/", "archive")
            for ticket in queued_snapshot:
                t_id = ticket.get("task_id")
                t_nonce = ticket.get("run_nonce")
                t_turn = ticket.get("turn")
                if t_id == own_id:
                    continue
                if (t_id, t_nonce) not in adopted and not (
                    _is_valid_run_identity(own_nonce) and t_turn == own_nonce
                ):
                    continue
                if (isinstance(t_id, str) and isinstance(t_nonce, str)
                        and _is_valid_run_identity(t_id) and _is_valid_run_identity(t_nonce)):
                    if (t_id, t_nonce, None) in children:
                        continue
                    try:
                        own_rec = queue._own_record(ticket, root)
                    except (OSError, ValueError):
                        unreadable.append(f"{queue.DIRECTORY}/{t_id}")
                        continue
                    if own_rec is not None:
                        classify(own_rec, t_id, f"{queue.DIRECTORY}:{t_id}")
                        continue
                    if (ticket.get("cancelling") or "pid" not in ticket
                            or "process_start" not in ticket or not queue._alive(ticket)):
                        continue
                    children[(t_id, t_nonce, None)] = {
                        "task_id": t_id,
                        "run_nonce": t_nonce,
                        "status": "queued",
                        "started_at": ticket.get("queued_at") if isinstance(ticket.get("queued_at"), str) else None,
                        "finished_at": None,
                    }
                    live.append(t_id)
                elif not ticket.get("cancelling") and "pid" in ticket and "process_start" in ticket and queue._alive(ticket):
                    unknown.append(
                        t_id if isinstance(t_id, str) and t_id else str(ticket.get("file") or queue.DIRECTORY)
                    )
    except (OSError, ValueError):
        unreadable.append("task_store_unreadable")
    return {
        "children": [children[k] for k in sorted(children, key=lambda k: (k[0], k[1] or "", k[2] or ""))],
        "live": sorted(set(live)),
        "unknown": sorted(set(unknown)),
        "unreadable": sorted(set(unreadable)),
    }


def _child_state_refusal(scan: dict) -> str | None:
    """Why the turn's children keep it from settling ``done``, or None.

    A turn hands its running, spawning, and queued children to the next turn and its stream lease
    stays held for them (``_release_stream``), so those do not block ``done`` or handoff verification.
    An unknown or unreadable child proves nothing, so those block.
    """
    parts: list[str] = []
    if scan["unknown"]:
        parts.append(f"unknown={', '.join(scan['unknown'])}")
    if scan["unreadable"]:
        parts.append(f"unreadable={', '.join(scan['unreadable'])}")
    if not parts:
        return None
    return f"orchestrator_orphaned_children: child state blocks completion ({'; '.join(parts)})"


def _first_child_dispatched_at(children: list[dict]) -> str | None:
    """Earliest valid UTC ``started_at`` among scanned child tasks, or None."""
    earliest: tuple[datetime, str] | None = None
    for row in children:
        raw = row.get("started_at")
        parsed = store.parse_utc_timestamp(raw)
        if parsed is not None and isinstance(raw, str) and (earliest is None or parsed < earliest[0]):
            earliest = (parsed, raw)
    return earliest[1] if earliest is not None else None


def _record_turn_children(record: dict, scan: dict) -> None:
    record["child_tasks"] = scan["children"]
    record["first_child_dispatched_at"] = _first_child_dispatched_at(scan["children"])
    if scan["live"]:
        record["orphaned_child_tasks"] = scan["live"]
    else:
        record.pop("orphaned_child_tasks", None)
    if scan["unknown"]:
        record["unknown_child_tasks"] = scan["unknown"]
    else:
        record.pop("unknown_child_tasks", None)
    if scan["unreadable"]:
        record["unreadable_child_records"] = scan["unreadable"]
    else:
        record.pop("unreadable_child_records", None)


def _enforce_orchestrator(record: dict) -> None:
    """An orchestrator turn delivers its verified handoff receipt, never a product change (DRIVERS-1122).

    It settles ``done`` only when its worktree is clean and still at its start commit, no child task
    is unknown or unreadable (running, spawning, and queued children are listed in ``orphaned_child_tasks``
    and keep the stream lease held until settled or adopted), its record holds the one valid receipt
    for its stream, task and run with ``outcome == "done"``, and ``lu-driver-state show`` verifies that
    the referenced handoff_note exists, has kind ``handoff_note``, belongs to the stream's lane and was
    created after the turn started. ``blocked`` and ``handoff`` outcomes settle ``no_deliverable`` with
    typed reasons. A merged pull request never stands in. A provider failure keeps its status.
    """
    from lu_machinery.orchestration.dispatch_admission import orchestrator_stream

    record["owned_path_grants_used"] = []
    scan = _scan_turn_children(record)
    _record_turn_children(record, scan)
    if record["status"] != "done":
        return
    cause: str | None
    start = record.get("worktree_start_sha", record.get("worktree_base_sha"))
    if (record.get("commits_ahead") != 0 or record.get("worktree_dirty_on_exit") is not False
            or not isinstance(start, str) or record.get("head_sha") != start):
        cause = ("orchestrator_product_write: the turn's worktree left its start commit, has changes, or its "
                 "state is unknown")
    elif child_cause := _child_state_refusal(scan):
        cause = child_cause
    else:
        cause = store.handoff_receipt_refusal(record)
        if cause is None:
            receipt = record[store.HANDOFF_RECEIPT_KEY]
            try:
                stream = orchestrator_stream(record)
            except ValueError:
                stream = None
            if stream is None:
                cause = "orchestrator_handoff_receipt_invalid"
            elif note_cause := store.verify_handoff_note(record, stream, receipt["handoff_ref"]):
                cause = note_cause
            elif receipt["outcome"] == "blocked":
                cause = f"orchestrator_blocked: turn ended blocked (handoff_ref={receipt['handoff_ref']})"
            elif receipt["outcome"] == "handoff":
                cause = f"orchestrator_handoff: turn handed off (handoff_ref={receipt['handoff_ref']})"
    if cause:
        record.update(status="no_deliverable", error=cause, no_deliverable_reason=cause)


def _turn_tree_unproven(record: dict) -> bool:
    """End a finished turn's services and leftover processes; True unless they are proven gone (DRIVERS-1122).

    A turn is judged on its final tree, so nothing it started may still write it when the snapshot is taken.
    Only a scope launch can prove that: its cgroup holds every descendant, while a fallback launch records one
    process group, which a descendant can leave. No other task can write the tree: dispatch refuses a --cwd
    attachment to a turn's tree and from a turn's child (host_admission.turn_tree_refusal); a service an older
    record lists is still stopped and verified.
    """
    if record.get("launch_mode") != "scope":
        return True
    try:
        _stop_task_services(record)
        stops = record.get("task_service_stops")
        if stops is not None and (not isinstance(stops, list) or any(
                not isinstance(row, dict) or row.get("postcondition") != "true" for row in stops)):
            return True
        return _liveness_kept(record, _end_own_scope(record), time.monotonic() + SETTLE_PATIENCE) is not None
    except Exception:  # an unreadable boundary is not proof, and never ends this settlement
        return True


def _turn_lease_child_block_reason(published: dict, scan: dict | None = None) -> str | None:
    """Summarize unsettled child state that withholds stream-claim release, or None when clear."""
    def _collect(field: str, extra: list[str]) -> tuple[list[str], bool]:
        raw = published.get(field)
        if raw is None:
            names: list[str] = []
        elif isinstance(raw, list) and all(isinstance(item, str) and item for item in raw):
            names = list(raw)
        else:
            return [], True
        # Stored names are the settlement snapshot. A later proof uses the fresh scan only;
        # a child that is terminal now must not keep blocking because it was live then.
        # A malformed snapshot still refuses, with or without a scan.
        if scan is not None:
            return sorted(set(extra)), False
        return sorted(set(names)), False

    live, bad_live = _collect("orphaned_child_tasks", scan["live"] if scan else [])
    unknown, bad_unknown = _collect("unknown_child_tasks", scan["unknown"] if scan else [])
    unreadable, bad_unreadable = _collect("unreadable_child_records", scan["unreadable"] if scan else [])
    parts: list[str] = []
    if live:
        parts.append(f"live={', '.join(live)}")
    if unknown:
        parts.append(f"unknown={', '.join(unknown)}")
    if unreadable:
        parts.append(f"unreadable={', '.join(unreadable)}")
    if bad_live or bad_unknown or bad_unreadable:
        parts.append("malformed_child_state")
    if not parts:
        return None
    return f"children_unsettled: {'; '.join(parts)}"


def _record_turn_lease_disposition(
    record: dict, disposition: str, reason: str, *, child_scan: dict | None = None,
) -> None:
    """Persist ``turn_lease_disposition``, its bounded reason, and lease timing on this exact settled turn's record."""
    from lu_machinery.dispatcher import host_admission

    cleaned = " ".join("".join(ch if ch.isprintable() else " " for ch in reason).split())[:300]
    when = store.now()
    record["turn_lease_disposition"] = disposition
    record["turn_lease_disposition_reason"] = cleaned
    if disposition == "released" and not isinstance(record.get("turn_lease_released_at"), str):
        record["turn_lease_released_at"] = when
    if child_scan is not None:
        record["child_tasks"] = child_scan["children"]
        record["first_child_dispatched_at"] = _first_child_dispatched_at(child_scan["children"])
    try:
        path = store.record_path(record["task_id"])
        with store.task_state_lock(path):
            current = store.read(record["task_id"], record["run_nonce"], missing_ok=True)
            if (not isinstance(current, dict) or not _finished(current)
                    or not host_admission.same_typed(current.get(host_admission.TURN_LEASE_KEY),
                                                     record.get(host_admission.TURN_LEASE_KEY))):
                return
            current["turn_lease_disposition"] = disposition
            current["turn_lease_disposition_reason"] = cleaned
            if isinstance(current.get("turn_lease_held_at"), str):
                record["turn_lease_held_at"] = current["turn_lease_held_at"]
            if disposition == "released":
                if not isinstance(current.get("turn_lease_released_at"), str):
                    current["turn_lease_released_at"] = record["turn_lease_released_at"]
                else:
                    record["turn_lease_released_at"] = current["turn_lease_released_at"]
            if child_scan is not None:
                current["child_tasks"] = child_scan["children"]
                current["first_child_dispatched_at"] = _first_child_dispatched_at(child_scan["children"])
            store.replace(current, path, require_existing=True)
    except Exception as exc:  # diagnostic persistence never raises out of settlement
        logging.getLogger(__name__).warning("turn lease disposition not recorded: %s", type(exc).__name__)


def _release_stream(record: dict, *, evidence_lost: bool, adopted: bool = False) -> bool:
    """Release a settled orchestrator turn's Monitor stream lease once nothing of its run can write (DRIVERS-1122).

    Only on proof: the published record is terminal and still this run's turn, its launch was a scope whose
    probe (``_provider_alive``) answers False, so every descendant has exited, it lists no task service, and
    no child task is live, unknown or unreadable. ``evidence_lost`` (the record was found damaged, replaced or
    missing and had to be rebuilt) keeps the lease, as do a fallback launch, a probe error and anything unknown;
    so does a supervisor that dies first. ``adopted`` says a verified successor is taking the turn's live children
    over (host_admission.claim_turn), so those alone no longer keep it. Only the exact lease this run claimed is
    released, at the Monitor that granted it; a Monitor outage or a lost answer keeps it held until its exact
    holder or an operator releases it. Once the published record is verified as this run's terminal turn,
    ``turn_lease_disposition`` and ``turn_lease_disposition_reason`` record whether the claim was released or why it
    stayed held.
    True when this call released the lease, or a concurrent release of the same lease already recorded that.
    """
    if evidence_lost:
        return False
    from lu_machinery.dispatcher import host_admission
    from lu_machinery.orchestration import dispatch_isolation
    from lu_machinery.orchestration.dispatch_admission import orchestrator_stream

    try:
        published = store.read(record["task_id"], record["run_nonce"])
        if not isinstance(published, dict):
            return False
        stream = orchestrator_stream(published)
        if (stream is None or stream != orchestrator_stream(record) or not _finished(published)
                # The lease the dispatcher claimed and handed this supervisor, never one a rewritten record names.
                or not host_admission.same_typed(published.get(host_admission.TURN_LEASE_KEY),
                                                 record.get(host_admission.TURN_LEASE_KEY))):
            return False
    except Exception:  # unreadable or foreign record: never release and never write
        return False

    withheld: str | None = None
    child_scan: dict | None = None
    try:
        if published.get("launch_mode") != "scope":
            withheld = "launch_mode_not_scope"
        elif (services := dispatch_isolation.listed_task_services(published)) != []:
            withheld = ("task_services_unreadable" if services is None
                        else f"task_services_present: {', '.join(services)}")
        elif not _placement_released(published):
            withheld = "placement_release_unproven"
        elif (alive := _provider_alive(published)) is not False:
            withheld = "provider_processes_alive" if alive is True else "provider_liveness_unknown"
        else:
            # Always the fresh scan. The stored child lists are not current state.
            child_scan = _scan_turn_children(published)
            withheld = _turn_lease_child_block_reason(published, {**child_scan, "live": []} if adopted else child_scan)
    except Exception as exc:  # any unreadable state is not proof, and never ends this settlement
        withheld = f"proof_check_failed: {type(exc).__name__}"

    if withheld is not None:
        _record_turn_lease_disposition(record, "held", withheld, child_scan=child_scan)
        return False
    if reason := host_admission.release_turn(published.get(host_admission.TURN_LEASE_KEY), stream=stream,
                                             task_id=published["task_id"], run_nonce=published["run_nonce"]):
        if reason.startswith("orchestrator_lease_release_fenced:"):
            # A concurrent last-child release may already have freed this exact lease.
            try:
                current = store.read(published["task_id"], published["run_nonce"], missing_ok=True)
            except Exception:
                current = None
            if isinstance(current, dict) and current.get("turn_lease_disposition") == "released":
                return True
        _record_turn_lease_disposition(record, "held", reason, child_scan=child_scan)
        print(f"dispatcher: {stream} stays leased: {reason}", file=sys.stderr)
        return False
    _record_turn_lease_disposition(record, "released", "adopted" if adopted else "settled", child_scan=child_scan)
    return True


def _children_hold_may_rerelease(record: dict) -> bool:
    """Retry the full proof only for a recorded child or peer settlement hold.

    Both holds passed the evidence-lost gate. Missing evidence and other holds stay fenced.
    """
    try:
        if record.get("turn_lease_disposition") != "held":
            return False
        reason = record.get("turn_lease_disposition_reason")
        return isinstance(reason, str) and (reason.startswith("children_unsettled:") or reason == "placement_release_unproven")
    except Exception:
        return False


def _release_parent_stream_if_settled(child: dict) -> None:
    """Release a settled parent turn's stream claim once this child is terminal and nothing else blocks.

    The parent's own settlement keeps the claim while any child is live, unknown or unreadable
    (PR #1310) and does not run again. Only recorded child or peer settlement holds are re-proved.
    Fail closed: a running parent, a sibling that still blocks, a missing lease, lost evidence,
    or any unreadable state leaves the claim held. Never raises.
    """
    try:
        if not isinstance(child, dict) or not _finished(child):
            return
        parent_id = child.get("parent_task_id")
        if not isinstance(parent_id, str) or not parent_id or parent_id == child.get("task_id"):
            return
        parent = store.read(parent_id, missing_ok=True)
        if not isinstance(parent, dict) or not _finished(parent):
            return
        parent_nonce = child.get("parent_run_nonce")
        if isinstance(parent_nonce, str) and parent_nonce and parent.get("run_nonce") != parent_nonce:
            return
        parent = lineage.adopter(parent_id) or parent
        if not _finished(parent):
            return
        from lu_machinery.dispatcher import host_admission
        from lu_machinery.orchestration.dispatch_admission import orchestrator_stream

        if orchestrator_stream(parent) is None:
            return
        if not isinstance(parent.get(host_admission.TURN_LEASE_KEY), dict):
            return
        if parent.get("turn_lease_disposition") == "released":
            return
        if not _children_hold_may_rerelease(parent):
            return
        _release_stream(parent, evidence_lost=False)
    except Exception as exc:  # a parent release never fails the child's own settlement
        logging.getLogger(__name__).warning("parent stream release skipped: %s", type(exc).__name__)


def _record_grants_used(record: dict, paths: list[str]) -> str | None:
    rows = ownership.grants_used(record, paths)
    try:
        record["owned_path_grants_used"] = store.compact_file_rows(
            store.record_path(record["task_id"]), "owned_path_grants_used", rows,
        )
    except OSError as exc:
        record.pop("owned_path_grants_used", None)
        return f"owned_path_grants_used_publication_failed: {type(exc).__name__}"
    return None


def _enforce_delivery(record: dict) -> None:
    if record["mode"] == "read-only":
        return
    if "orchestrator" in record:
        _enforce_orchestrator(record)
        return
    provider_failed = record["status"] == "failed" and record.get("provider_terminal_failure") is True
    if record["status"] != "done" and not provider_failed:
        return
    if provider_failed:
        record.update(provider_terminal_status="failed", provider_terminal_error=record.get("error"))
    cause = None
    paths = []
    try:
        owned = ownership.effective_scope(record)
    except (ValueError, TypeError) as exc:
        if provider_failed:
            return
        record.update(status="no_deliverable", error=_verification_cause(exc),
                      no_deliverable_reason=_verification_cause(exc))
        return
    if _savant_write(record):
        # A Savant write delivers only its draft patch, never a commit, a branch or a merged PR found elsewhere:
        # owned paths only, and the worktree it never wrote is clean with no commits. A provider failure keeps
        # its own status.
        if provider_failed:
            return
        if (drafted := _savant_draft(record)) is None:
            record.update(status="no_deliverable", error="savant_draft_missing", no_deliverable_reason="savant_draft_missing")
            return
        cause = (_outside_cause(drafted, owned) if owned and drafted else "savant_draft_unowned_or_empty")
        if cause is None and (record.get("commits_ahead") != 0 or record.get("worktree_dirty_on_exit") is not False):
            cause = "savant_draft_worktree_changed_or_unknown"
        evidence_failure = _record_grants_used(record, drafted)
        cause = cause or evidence_failure
        if cause:
            record.update(status="no_deliverable", error=cause, no_deliverable_reason=cause)
        return
    # An unmatched branch cannot prove delivery. A merged PR can supply separate proof below.
    # A dirty snapshot can still have a matching remote ref whose commits need checking.
    branch_observed = record.get("push_state") == "pushed" or record.get("remote_ref") is not None
    if owned:
        try:
            base_refusal = record.get("push_state_reason")
            if base_refusal in (
                "WORKTREE_BASE_SHA_MISSING", "WORKTREE_BASE_SHA_INVALID", "WORKTREE_BASE_SHA_NOT_COMMIT",
                "WORKTREE_START_SHA_INVALID", "WORKTREE_START_SHA_NOT_COMMIT",
            ):
                raise ownership.TaskBaseError(base_refusal)
            if branch_observed and (record.get("commits_ahead") or 0) > 0:
                _, start_sha = ownership.task_base_and_start(record)
                with git.ownership_git(record) as run:
                    upstream_sha = run("rev-parse", "--verify", "refs/heads/upstream^{commit}")
                    if "placement_open_stack" in record:
                        # The snapshot rechecked the PRs and refs. Walk the same range as landing,
                        # from the original start, with objects fetched independently of the bundle.
                        stack = record["placement_open_stack"]
                        if (stack["tip"] != record["head_sha"] or stack["ref"] != record["remote_ref"]
                                or run("merge-base", "--all", stack["tip"], upstream_sha) != start_sha):
                            raise ValueError("stack snapshot changed")
                        git.verify_stack_history(record, run, stack)
                    paths = ownership.delivered_paths(run, record["head_sha"], upstream_sha, start_sha,
                                                      commits_expected=True,
                                                      record=record)
                if "audit_before" in record or "audit_peer" in record:
                    record["audit_committed"] = [path for path in paths if path]
                cause = _outside_cause(paths, owned)
        except ownership.TaskBaseError as exc:
            record["owned_path_grants_used"] = []
            if not provider_failed:
                cause = _verification_cause(exc)
                record.update(status="no_deliverable", error=cause, no_deliverable_reason=cause)
            return
        except (OSError, ValueError, TypeError, IndexError, KeyError, TaskScratchError, subprocess.SubprocessError) as exc:
            cause = _verification_cause(exc)
    if cause is None:
        ahead = record.get("commits_ahead")
        # A failed comparison can stop the snapshot before Git checks the tree.
        # Still require the same independent clean-tree proof for either PR rescue below.
        dirty = record.get("worktree_dirty_on_exit")
        detail = record.get("commit_count_reason")
        if ahead is None and dirty is not True and detail in ("git_timeout", "git_failed"):
            cause = f"commit_count_unknown: {detail}"
        elif dirty is not False:
            cause = "worktree_dirty_or_unknown"
        elif type(ahead) is not int or ahead <= 0:
            if (not provider_failed and type(ahead) is int and ahead == 0
                    and detail is None and task_record_causes.is_delivered_report_record(record)):
                cause = None
            elif type(ahead) is int and ahead == 0:
                cause = "no_commits_no_changes"
            else:
                cause = "commit_count_unknown: count_missing"
        elif record.get("push_state") != "pushed":
            cause = "work_not_pushed_or_unknown"
    # Merged work leaves nothing on the task branch to inspect (it may be reset or deleted), so the
    # merged pull request is the evidence; it refuses an outside-owned path the same way.
    code = cause.partition(":")[0] if cause else None
    rescuable = code is None or code in MERGE_RESCUABLE
    merged = None
    open_scoped = None
    if (provider_failed or cause) and rescuable and (
            record.get("worktree_dirty_on_exit") is False or record.get("worktree_untracked_only_on_exit") is True):
        if merged := git.merged_delivery(record):
            if record.get("placement_followup"):
                merged["paths"] = sorted(set(merged["paths"]).union(record["audit_committed"]))
            _record_delivery(record, merged)
            paths = merged["paths"]
            cause = _outside_cause(paths, owned) if owned else None
            record.update(status="done", error=None)
            record.pop("no_deliverable_reason", None)
        elif (not provider_failed and code in COMMIT_COUNT_CAUSES
              and record.get("worktree_dirty_on_exit") is False
              and (open_scoped := git.open_scoped_pr_delivery(record))):
            _record_open_scoped_delivery(record, open_scoped)
            paths = open_scoped["paths"]
            cause = _outside_cause(paths, owned) if owned else None
            record.update(status="done", error=None)
            record.pop("no_deliverable_reason", None)
        elif record.get("merged_delivery_lookup") != "ambiguous_task_attribution":
            # The pull request may merge after exit, or GitHub refused this read: a later pass that finds it
            # merged answers this refusal (_answer_merged_refusal). An ambiguous attribution is a final refusal.
            record["merged_delivery_recheck_until"] = (
                datetime.now(UTC) + MERGED_DELIVERY_RECHECK_WINDOW).isoformat()
    if provider_failed and rescuable and not merged:
        return  # absent merged proof, a provider failure keeps its original status and error
    evidence_failure = _record_grants_used(record, paths)
    cause = cause or evidence_failure
    if cause:
        record.update(status="no_deliverable", error=cause, no_deliverable_reason=cause)


def _forge_merge_timestamp(value: object) -> str | None:
    """Authoritative timezone-aware Forge merge timestamp normalized to UTC Z, or None when absent/invalid."""
    if not isinstance(value, str) or not value or len(value) > 64 or not value.isascii() or value != value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _record_delivery(record: dict, merged: dict) -> None:
    """Name the merged pull requests ``git.merged_delivery`` attributed to this task."""
    if "audit_before" in record or "change_audit" in record or "audit_peer" in record:
        change_audit.merged(record, merged.get("paths", []))
    prs = merged.get("pull_requests") or [merged]
    record["delivery_pr"] = f"{merged['repo']}#{merged['number']}"
    record["delivery_merge_sha"] = merged["merge_sha"]
    record["delivery_merged_at"] = _forge_merge_timestamp(merged.get("merged_at"))
    record["delivery_prs"] = [f"{pr['repo']}#{pr['number']}" for pr in prs]
    record["delivery_pr_merged_at"] = {
        f"{pr['repo']}#{pr['number']}": _forge_merge_timestamp(pr.get("merged_at")) for pr in prs
    }


def _record_open_scoped_delivery(record: dict, scoped: dict) -> None:
    """Name the open ``--pr-scope`` pull requests carrying this task's published commits (#3167)."""
    if "audit_before" in record or "change_audit" in record or "audit_peer" in record:
        change_audit.merged(record, scoped.get("paths", []))
    prs = scoped.get("pull_requests") or [scoped]
    record["delivery_pr"] = f"{scoped['repo']}#{scoped['number']}"
    record["delivery_prs"] = [f"{pr['repo']}#{pr['number']}" for pr in prs]


def _answer_merged_refusal(record: dict, merged: dict) -> None:
    """Settle, from merged proof found after exit, the refusal ``_enforce_delivery`` left open for it.

    Exit settlement marks (``merged_delivery_recheck_until``) only a refusal its own merged rescue would have
    answered, so the same outside-owned-path check decides here: ``done``, or ``no_deliverable`` naming the
    path. A record without the mark (any other refusal, or one settled before the mark existed) keeps its status,
    and so does a run the client cancelled or timed out after that check.
    """
    if "merged_delivery_recheck_until" not in record or record.get("status") not in {"no_deliverable", "failed"}:
        return
    try:
        owned = ownership.effective_scope(record)
    except (ValueError, TypeError):
        return  # exit settlement read this scope; a record that no longer yields one keeps its refusal
    record.pop("merged_delivery_recheck_until")
    record["merged_delivery_recheck"] = "answered"
    cause = _outside_cause(merged["paths"], owned) if owned else None
    record.update(status="done", error=None)
    record.pop("no_deliverable_reason", None)
    cause = cause or _record_grants_used(record, merged["paths"])
    if cause:
        record.update(status="no_deliverable", error=cause, no_deliverable_reason=cause)
    change_report.enforce(record)


# Refusals that a merged pull request answers: the local branch could not show the delivery, or the tree
# held only untracked files (worktree_untracked_only_on_exit), which settlement's removal preserves.
COMMIT_COUNT_CAUSES = frozenset({"no_commits_no_changes", "commit_count_unknown", "no_commits_or_unknown"})
MERGE_RESCUABLE = COMMIT_COUNT_CAUSES | {"owned_paths_verification_failed", "work_not_pushed_or_unknown",
                                         "worktree_dirty_or_unknown"}
# How long after exit a merged pull request may still answer a refusal settlement left open. A tree whose merged
# lookup GitHub refused is kept that long for the hourly sweep's reap (_merged_proof_deferred), never for ever.
MERGED_DELIVERY_RECHECK_WINDOW = timedelta(hours=24)


def _cgroup(pid: int) -> str | None:
    with contextlib.suppress(OSError):
        return next((line[3:] for line in Path(f"/proc/{pid}/cgroup").read_text().splitlines()
                     if line.startswith("0::")), None)
    return None


def _scope_cgroups(unit: str) -> list[str] | None:
    """Every cgroup the tree holds for ``unit``'s scope; None when the traversal was not complete."""
    root, failed, found = "/sys/fs/cgroup", [], []

    def refused(error: OSError) -> None:
        failed.append(error)

    for directory, _names, _files in os.walk(root, onerror=refused):
        if os.path.basename(directory) == f"{unit}.scope":
            found.append(directory.removeprefix(root))
    return None if failed else found


def _run_scope_cgroups(unit: str, task_id: str, run_nonce: str) -> list[str] | None:
    """Every scope in ``unit``'s dispatch slice named for this task and run nonce, whatever its launch token.

    None when the slice cannot be listed; a slice that does not exist holds no scope.
    """
    from lu_machinery.orchestration import dispatch_isolation

    parent = dispatch_isolation.scope_cgroup(unit, uid=os.getuid()).rpartition("/")[0]
    try:
        names = os.listdir("/sys/fs/cgroup" + parent)
    except FileNotFoundError:
        return []
    except OSError:
        return None
    return [f"{parent}/{name}" for name in names if name.endswith(".scope") and dispatch_isolation.scope_unit_matches(
        name.removesuffix(".scope"), task_id=task_id, run_nonce=run_nonce)]


def _provider_alive(record: dict) -> bool | None:
    """Whether the provider's process tree still runs, from the identity recorded for it; None when unknown."""
    if record.get("launch_mode") == "scope":
        # The scope holds every descendant, including ones that left the provider's process group. Only this
        # launch's own scope proves anything, so the unit must be the one named for this task and run nonce
        # before either lookup; any other unit is unknown.
        from lu_machinery.orchestration import dispatch_isolation

        unit, task_id, nonce = record.get("launch_unit"), record.get("task_id"), record.get("run_nonce")
        if not (isinstance(unit, str) and re.fullmatch(r"lu-worker-[A-Za-z0-9._-]+", unit)
                and isinstance(task_id, str) and isinstance(nonce, str)
                and dispatch_isolation.scope_unit_matches(unit, task_id=task_id, run_nonce=nonce)):
            return None
        cgroup = record.get("launch_cgroup")
        if cgroup is not None:
            # A recorded cgroup counts only as that unit's canonical path. Anything else, [] or "" included, is
            # unknown: a damaged path's missing cgroup file proves nothing.
            if cgroup != dispatch_isolation.scope_cgroup(unit, uid=os.getuid()):
                return None
            cgroups = [cgroup]
        else:
            # A supervisor that ended before it read the provider's cgroup still named the scope's unit,
            # which is found wherever it was placed.
            cgroups = _scope_cgroups(unit)
            if cgroups is None:
                return None
        # A re-dispatch that reuses the run nonce launches under a fresh token, so the recorded scope's absence proves
        # nothing while another scope named for this task and run nonce still holds a process.
        siblings = _run_scope_cgroups(unit, task_id, nonce)
        if siblings is None:
            return None
        cgroups = [*cgroups, *(sibling for sibling in siblings if sibling not in cgroups)]
        controllers = Path("/sys/fs/cgroup/cgroup.controllers").exists()
        alive = nested = False
        for cgroup in cgroups:
            try:
                procs = Path("/sys/fs/cgroup" + cgroup, "cgroup.procs").read_text().split()
                # cgroup.procs names only the scope's own members: a process moved into a child cgroup is in
                # none of them, so the probe proves exit only for a leaf scope (systemd delegates none).
                with os.scandir("/sys/fs/cgroup" + cgroup) as entries:
                    nested = nested or any(entry.is_dir(follow_symlinks=False) for entry in entries)
            except FileNotFoundError:
                # The kernel refuses to remove a cgroup that still holds processes, so a gone scope is empty.
                if not controllers:
                    return None
                continue
            except OSError:
                return None
            alive = alive or any(int(pid) != os.getpid() for pid in procs)
        if not alive and nested:
            return None
        # No scope under the unit's name is a gone scope, which held nothing, on a cgroup v2 host.
        return alive if cgroups or controllers else None
    if "provider_pgid" not in record:
        # The supervisor ended before recording whether it started a provider. A launch that the
        # dispatcher itself recorded as never having produced a supervisor started none.
        # spawn_setup_failed is that record: start() settled with no pid before a provider existed.
        never_ran = record.get("returncode_reason") in {
            "spawn_process_missing", "dispatch_died_after_admission", "spawn_setup_failed",
        }
        return False if never_ran and record.get("pid") is None and record.get("process_start") is None else None
    pgid = record["provider_pgid"]
    if pgid is None:
        return False
    if type(pgid) is not int or not 0 < pgid < 2**31:
        return None  # a damaged group id is unknown, never an error that ends the sweep for later records
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        # A descendant that left the group is named by the stop that could not end it (#12520).
        return any(_identity(int(pid)) == identity for pid, identity in record.get("fallback_survivors", {}).items())
    except PermissionError:
        pass
    return True


def _same_tree(left: str | None, right: str | None) -> bool:
    """Whether two recorded paths name one directory: by inode while both exist, else by resolved path."""
    if not (left and right and isinstance(left, str) and isinstance(right, str)):
        return False
    with contextlib.suppress(OSError):
        return os.path.samefile(left, right)
    return os.path.realpath(left) == os.path.realpath(right)


class _BorrowerPaths:
    """Reuse unchanged path fields within one sweep. Read matching records fresh for liveness."""

    def __init__(self) -> None:
        self._paths: dict[Path, tuple[tuple[int, int, int, int, int], str | None]] = {}

    @staticmethod
    def _version(path: Path) -> tuple[int, int, int, int, int]:
        info = path.stat()
        return info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size

    def matching(self, tree: str) -> Iterator[dict]:
        root = store.tasks_dir()
        # Enumerate again under each caller's removal guard so new borrowers cannot be missed.
        for path in iter_task_records(root, include_archive=False):
            with contextlib.suppress(OSError, ValueError, RecursionError):
                version = self._version(path)
                cached = self._paths.get(path)
                if cached is not None and cached[0] == version:
                    if _same_tree(cached[1], tree):
                        current = read_listed_task_record(path, tasks_dir=root)
                        if current is not None:
                            yield current
                    continue
                current = read_listed_task_record(path, tasks_dir=root)
                claimed = _text(current.get("worktree_path")) if current is not None else None
                if self._version(path) == version:
                    self._paths[path] = version, claimed
                if current is not None and _same_tree(claimed, tree):
                    yield current


def _borrowed(record: dict, borrower_paths: _BorrowerPaths | None = None) -> bool:
    """Whether another task may still work in this task's worktree (dispatched there with --cwd).

    Liveness outranks status: a terminal borrower (a crashed supervisor) holds the tree until its
    provider is proven gone. A borrower whose supervisor never started (no pid) never ran a provider.
    A borrower attaches to a tree that this task's own dispatch created, so its record is never older than
    this run (``store.run_cutoff``).
    """
    others = store.list_tasks(
        not_before=store.run_cutoff(record),
        match_record=lambda other: _same_tree(other.get("worktree_path"), record.get("worktree_path")),
    ) if borrower_paths is None else borrower_paths.matching(record["worktree_path"])
    return any(
        other.get("task_id") != record["task_id"] and _same_tree(other.get("worktree_path"), record.get("worktree_path"))
        and (not _finished(other) or (other.get("pid") is not None and _provider_alive(other) is not False))
        for other in others)


def _running_children(record: dict) -> list[str]:
    """Tasks this run dispatched that are still running as it settles: no one is left to read their results.

    A child whose status is not a string is not running: no record may stop this settlement.
    """
    own_nonce = record.get("run_nonce")

    def running_child(other: dict) -> bool:
        return (other.get("parent_task_id") == record["task_id"]
                and (other.get("parent_run_nonce") is None or own_nonce is None
                     or other.get("parent_run_nonce") == own_nonce)
                and isinstance(other.get("status"), str) and other["status"] in store.ACTIVE)

    with contextlib.suppress(OSError, ValueError):
        return sorted(other["task_id"] for other in store.list_tasks(
            match_record=running_child, not_before=store.run_cutoff(record)))
    return []


def _children_at(record: dict, deadline: float, checkpoint) -> list[str]:
    """Child tasks still running at ``deadline``.

    Polls until they leave the active states or the deadline passes. A hard
    timeout of zero does not wait: the caller is already out of time. Cancel
    is checked on each poll, the same way the provider wait checks it.
    """
    children = _running_children(record)
    while children and time.monotonic() < deadline:
        checkpoint()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(1.0, remaining))
        children = _running_children(record)
    return children


def _agy_follow_up(spec: TaskSpec, record: dict, parsed: ParsedResult, started: float,
                   hard_timeout: float, resumes: int, checkpoint, *, exit_code: int = 0) -> tuple[str | None, ParsedResult]:
    """Resume an AGY workspace-write turn that closed while its work was still open.

    Returns ``(conversation id, parsed)`` to launch again, or ``(None, parsed)``
    to settle ``parsed``. A child still active at the task deadline becomes a
    typed failure naming that child. An orchestrator turn never waits for its
    children: it hands them to the next turn. The resume flag is the adapter's
    ``--conversation``.
    """
    from lu_machinery.dispatcher.providers.agy import CONTINUATION_LIMIT, conversation_id

    if spec.agent != "agy" or spec.mode != "workspace-write" or parsed.error == "print_timeout":
        return None, parsed
    incomplete = parsed.incomplete or parsed.error == "agy: incomplete run"
    if "orchestrator" in record and (
        parsed.rate_limited
        or parsed.start_refusal is not None
        or (not incomplete and (exit_code != 0 or parsed.error is not None))
    ):
        # Preserve genuine terminal AGY provider failures; settlement still scans children and holds the lease.
        return None, parsed
    children = [] if "orchestrator" in record else _running_children(record)
    if not incomplete and not children:
        return None, parsed
    deadline = started + hard_timeout if hard_timeout > 0 else time.monotonic()
    saw_children = bool(children)
    if children:
        children = _children_at(record, deadline, checkpoint)
    if children:
        named = ", ".join(children)
        return None, replace(parsed, error=f"agy_child_still_running: {named}", incomplete=True)
    if resumes >= CONTINUATION_LIMIT or time.monotonic() >= deadline:
        return None, _agy_unfinished(parsed)
    if not incomplete and not saw_children:
        return None, parsed
    log = spec.final_file.with_suffix(".log")
    conversation = conversation_id(log) if log.is_file() else None
    if not conversation:
        return None, _agy_unfinished(parsed)
    return conversation, parsed


def _agy_unfinished(parsed: ParsedResult) -> ParsedResult:
    """An interim success is not final when no continuation produced a later result."""
    return replace(parsed, error=parsed.error or "agy: incomplete run", incomplete=True)


# Dispositions that can change once other processes end, the tree is committed or reverted, the work is
# published (pushed or merged after the task ended), or a transient Git, lock, claim or removal failure
# clears; the scheduled cleanup retries these under the same removal proofs.
# Admission and worker exit never retry unrelated tasks. A public-push refusal
# (opsec_refused) and an owner retention hold (retention_hold) are absent on purpose:
# automation must not retry either.
# The worktree reasons settlement records when it cannot prove the provider's process tree gone.
LIVENESS_REASONS = frozenset({"provider_processes_alive", "provider_liveness_unknown"})
RETRY_REASONS = frozenset({"dirty", *LIVENESS_REASONS, "borrowed_by_live_task",
                           "unpublished", "remote_mismatch", "unknown", "removal_refused",
                           "worktree_remove_failed", "settlement_failed",
                           "salvage_failed", "salvage_unverified", "large_ignored_output",
                           "nested_repository_unpushed", "github_deferred", git.CODE_UNAVAILABLE})


def _load_bound_review_code() -> None:
    """Import what a bound formal review attempt (``review_attempt.run``) imports on demand.

    Only that kind of run needs the build engine's manifest, the evidence sources, the review prompt checks and
    the agent runner with its ``ai_llm`` package. The runner imports ``ai_llm`` from ``scripts/``, which
    ``review_attempt.run`` puts on ``sys.path`` just before it imports the runner; do the same, and leave ``sys.path`` as it was.
    """
    scripts_dir = str(machinery_path("agent_runtime").parent)
    added = scripts_dir not in sys.path
    if added:
        sys.path.insert(0, scripts_dir)
    try:
        with contextlib.suppress(Exception):
            attempt_hooks().bind_bound_review_modules()
        with contextlib.suppress(Exception):
            from lu_machinery.agent_runtime import runner  # noqa: F401
    finally:
        if added:
            sys.path.remove(scripts_dir)


def _load_provider_modules() -> None:
    """Import the provider modules in their own scope.

    ``load_post_start_code`` also imports ``scripts.agent_runtime.adapters`` under the names ``agy``, ``claude``, ``codex``,
    ``cursor`` and ``muse``. Binding those names twice in one function is a mypy ``no-redef`` error. The imports stay
    literal, and each module still lands in ``sys.modules``.
    """
    with contextlib.suppress(Exception):
        from lu_machinery.dispatcher.providers import (  # noqa: F401
            agy,
            claude,
            codex,
            cursor,
            grok,
            muse,
            opencode,
            stream_json,
        )


def load_post_start_code(bound_review: bool = False) -> None:
    """Import, as the worker starts, the modules its later steps import inside functions.

    Settlement and the other steps after the provider runs import part of their code on demand, from the
    primary checkout. A dispatcher change that merged while the worker ran gave them new modules next to
    the old ones loaded at start, and removal failed on the mix (#12634). Loading them now makes the whole
    run use the version it started with. The list holds the deferred imports of the modules a worker runs
    after start (this one, ``git``, the provider registry, the settlement chain, review attempts and
    their helpers) and the modules the dispatcher tests loaded after start. A new deferred import in
    those steps belongs here; ``bound_review`` adds what only a bound review attempt imports. Each group is skipped whole when any module in it fails to import, whatever
    the error, so the worker still starts; a step that then cannot load its code records
    ``git.CODE_UNAVAILABLE`` and the scheduled cleanup completes it from a fresh process.
    """
    with contextlib.suppress(Exception):
        from lu_machinery.agent_runtime import (  # noqa: F401
            agy_hook_config,
            attempt_boundary,
            attempt_network,
            binary_resolve,
            codex_accounts,
            env_sanitize,
            failure_codes,
            jsonl,
            review_mcp,
            sources_read_only,
            telemetry,
            tool_calls,
        )
        from lu_machinery.agent_runtime.adapters import (  # noqa: F401
            _output_schema,
            agy,
            base,
            claude,
            codex,
            codex_events,
            cursor,
            grok_build,
            muse,
        )
    if bound_review:
        _load_bound_review_code()
    with contextlib.suppress(Exception):
        from lu_machinery.common import fallback_substitutions, nofollow_walk, release_layout, safe_open  # noqa: F401

        attempt_hooks().bind_evidence_modules()
        from lu_machinery.guardrails import delegate_ownership  # noqa: F401
        from lu_machinery.lib import git_identity  # noqa: F401
        from lu_machinery.opsec import git_push  # noqa: F401
        from lu_machinery.session_supervisor import remote  # noqa: F401
        from lu_machinery.utils import claude_version  # noqa: F401
    with contextlib.suppress(Exception):
        from lu_machinery.review import (  # noqa: F401
            capability_failure,
            capacity,
            isolation,
            record_cf_verdict,
            render_contract,
            repair_round,
            review_contract,
            review_lineage,
            reviewer_resolver,
            role_resolution,
            subject_seat,
            verdict_parser,
        )

        attempt_hooks().bind_receipt_modules()
    with contextlib.suppress(Exception):
        from lu_machinery.dispatcher import checks, host_admission, output_schema, review_attempt, scope  # noqa: F401
    with contextlib.suppress(Exception):
        from lu_machinery.fleet_comms import notify  # noqa: F401
    with contextlib.suppress(Exception):
        from lu_machinery.api import pool_burn_attribution  # noqa: F401
        from lu_machinery.dispatcher import allowance_pacing, pace_ledger  # noqa: F401
    _load_provider_modules()
    with contextlib.suppress(Exception):
        from lu_machinery.fleet import (  # noqa: F401
            credit_lane,
            ignored_task_output,
            pr_owner_check,
            regenerable_output,
            reset_reserve,
            terminal_abandon,
        )
    with contextlib.suppress(Exception):
        from lu_machinery.orchestration import (  # noqa: F401
            admission_shadow,
            dead_worker_state,
            dispatch_admission,
            pool_headroom,
            pr_ownership,
            preparation_evidence,
            reaper_lifecycle,
            release_pause,
            slot_routing,
            task_record_causes,
            worker_leftovers,
            worktree_artifacts,
            worktree_claims,
            worktree_git,
            worktree_prep,
        )
    with contextlib.suppress(Exception):
        from lu_machinery.orchestration import merge_closeout, task_closeout, task_lifecycle  # noqa: F401


# Seconds settlement waits for a provider's lingering processes to exit before it retains the tree.
SETTLE_PATIENCE = 10
# Extra fallback scans, 0.2 s apart, before an unreadable one keeps the worktree.
FALLBACK_SCAN_RETRIES = 10
# Ancestry walks of one candidate, restarted when an ancestor exits during the walk.
ANCESTRY_ATTEMPTS = 5
# Parents followed from one candidate; a deeper chain is unknown, never a stranger.
ANCESTRY_DEPTH = 64


def _cgroup_holds_other_active_task(record: dict, cgroup: str) -> bool:
    """Whether another still-active task has its supervisor or provider in ``cgroup``.

    A fallback child started from inside this scope stays in it. Stopping the
    scope would cancel that task. Membership that cannot be read counts too,
    and so does a task record or task directory that cannot be read, so the
    stop is skipped and the liveness check keeps the tree. A child that has
    its own scope is not a member here and does not block the stop. Whatever runs in this scope started
    after this run did, so an older record (``store.run_cutoff``) is not read.
    """
    from lu_machinery.orchestration import worker_leftovers

    try:
        members = worker_leftovers.ProcFsReader().cgroup_procs(cgroup)
    except worker_leftovers.ScanUnknown:
        return True
    if not members:
        return False
    task_id = record.get("task_id")
    try:
        root = store.tasks_dir()
        if not root.is_dir():
            return True
        next(root.iterdir(), None)
        others = store.list_tasks(  # a damaged status counts as active
            strict=True, not_before=store.run_cutoff(record),
            match_record=lambda other: other.get("task_id") != task_id and not _finished(other))
    except (OSError, ValueError):
        return True
    protected: set[int] = set()
    for other in others:
        for key in ("pid", "provider_pgid"):
            value = other.get(key)
            if type(value) is int and value > 0:
                protected.add(value)
    return any(pid in protected for pid in members)


def _own_tree() -> set[int]:
    """Every process the supervisor started, whatever group or session it moved to (it adopts orphans)."""
    return {child.pid for child in psutil.Process().children(recursive=True)}


def _is_own_descendant(pid: int) -> bool:
    """Whether ``pid`` is in the supervisor's process tree now, which the marker alone does not prove.

    A client that inherited the task's marker, or a task this one dispatched, is not the task's descendant.
    ``stop_leftovers`` asks this of each candidate as it is listed and again after its pidfd is open, so a
    process that appears mid-stop is judged at that moment. An ancestor that exits during the walk has just
    reparented the candidate to the supervisor, so the walk starts again; ancestry that stays unresolved or
    unreadable raises ``ScanUnknown`` (the stop is then not ok) and is never read as "not a descendant".
    """
    from lu_machinery.orchestration import worker_leftovers

    me = os.getpid()
    for _ in range(ANCESTRY_ATTEMPTS):
        current, settled = pid, True
        for _ in range(ANCESTRY_DEPTH):
            try:
                parent = psutil.Process(current).ppid()
            except psutil.NoSuchProcess:
                if current == pid:
                    return False  # the candidate itself has exited
                settled = False
                break
            except psutil.Error as exc:
                raise worker_leftovers.ScanUnknown(f"ancestry of {pid} unreadable: {exc}") from None
            if parent == me:
                return True
            if parent <= 1:
                return False
            current = parent
        if settled:
            raise worker_leftovers.ScanUnknown(f"ancestry of {pid} is deeper than {ANCESTRY_DEPTH} processes")
    raise worker_leftovers.ScanUnknown(f"ancestry of {pid} kept changing")


def _fallback_tree_reader():
    """A host reader for the fallback stop that leaves out unreadable processes outside the supervisor's tree.

    A fallback launch has no cgroup of its own, so the scan reads the dispatch marker of every process on the
    host started after the supervisor. A process of this user that is not dumpable, or that runs as another
    user in the same cgroup, hides that marker, and the scan reported the whole stop as unknown, which kept a
    finished task's worktree as ``provider_liveness_unknown``. The stop only acts on processes in the
    supervisor's own tree (``_is_own_descendant``). So a hidden marker on any other process cannot change
    its result: that process reads as unmarked. A hidden marker on a descendant still fails closed.
    """
    from lu_machinery.orchestration import worker_leftovers

    class Reader(worker_leftovers.ProcFsReader):
        def dispatch_task_id(self, pid: int) -> str | None:
            try:
                return super().dispatch_task_id(pid)
            except worker_leftovers.ScanUnknown:
                if _is_own_descendant(pid):
                    raise
                return None

    return Reader()


def _stop_fallback_tree(task_id: str, nonce: str):
    """Stop the processes a Popen-fallback supervisor started, once; a scan that cannot be read is not ok."""
    from lu_machinery.orchestration import worker_leftovers

    reader = _fallback_tree_reader()
    try:
        scope = worker_leftovers.worker_scope_at_exit(
            task_id=task_id, launch_mode="popen-fallback", launch_unit=None, run_nonce=nonce, reader=reader)
        stopped = worker_leftovers.stop_leftovers(scope, reader=reader, owned=_is_own_descendant)
        for pid in _own_tree():
            # An adopted descendant stays a zombie in its old process group until reaped, which the group
            # liveness check would read as a live provider.
            with contextlib.suppress(ChildProcessError, OSError):
                os.waitpid(pid, os.WNOHANG)
        return stopped
    except (OSError, ValueError, psutil.Error, worker_leftovers.ScanUnknown):
        return worker_leftovers.StopResult(ok=False, error="fallback boundary unreadable")


def _end_own_scope(record: dict):
    """End processes left in this finished task's own boundary; return the stop result, None when none ran.

    A scope stays alive while any member remains. Settlement used to read those
    members as a live provider and keep the worktree. A scope launch stops only
    the unit ``dispatch_isolation`` derives for this task and nonce: a recorded
    cgroup that is not that unit's scope is left alone, another active task's
    supervisor or provider in this cgroup is left alone, and the caller and its
    ancestors are not signalled. A Popen-fallback launch has no cgroup to stop, and
    ``killpg`` misses a descendant in another process group (GNU ``timeout``
    puts its child in one) or session, so the marked processes of the supervisor's
    own tree are stopped instead (#12520). A stop that cannot be proven
    leaves the processes for the liveness check, which keeps a scope's tree; the
    caller keeps a fallback tree from a failed stop. Only the supervisor sweeps a
    fallback launch (None otherwise): it alone knows the cgroup its jobs keep and the tree it adopted.
    """
    launch_mode = record.get("launch_mode")
    task_id, unit, nonce = record.get("task_id"), record.get("launch_unit"), record.get("run_nonce")
    if launch_mode == "popen-fallback":
        if not (isinstance(task_id, str) and task_id and isinstance(nonce, str) and nonce):
            return None
        if record.get("pid") != os.getpid():
            # Only the supervisor knows the cgroup its jobs keep, which a closed environment is judged by (#9514);
            # a later sweep from another process cannot bound the scan, so it leaves the task's processes alone.
            return None
        # A process that is mid-exec on a busy host reads as closed for an instant; only a scan that stays
        # unreadable keeps the tree.
        stopped = _stop_fallback_tree(task_id, nonce)
        for _ in range(FALLBACK_SCAN_RETRIES):
            if stopped.ok or stopped.survivors:
                break
            time.sleep(0.2)
            stopped = _stop_fallback_tree(task_id, nonce)
        return stopped
    if launch_mode != "scope":
        return None
    if not all(isinstance(value, str) and value for value in (task_id, unit, nonce)):
        return None
    from lu_machinery.orchestration import dispatch_isolation, worker_leftovers

    if not dispatch_isolation.scope_unit_matches(unit, task_id=task_id, run_nonce=nonce):
        return None
    cgroup = dispatch_isolation.scope_cgroup(unit, uid=os.getuid())
    recorded = record.get("launch_cgroup")
    # A recorded boundary that is not this unit's scope is not ours to stop.
    if isinstance(recorded, str) and recorded and recorded != cgroup:
        return None
    if _cgroup_holds_other_active_task(record, cgroup):
        return None
    scope = worker_leftovers.WorkerScope(
        task_id=task_id, launch_mode=dispatch_isolation.LAUNCH_SCOPE, unit=unit, cgroup=cgroup, run_nonce=nonce)
    try:
        if record.get("kill_reason") == "worker_runaway":
            # Allow one poll for signal delivery before retargeting a new generation.
            return worker_leftovers.stop_leftovers(scope, reader=worker_leftovers.ProcFsReader(), grace_s=worker_leftovers._POLL_S)
        return worker_leftovers.stop_leftovers(scope, reader=worker_leftovers.ProcFsReader())
    except (OSError, ValueError, worker_leftovers.ScanUnknown):
        return None


def _stop_task_services(record: dict) -> None:
    """Stop transient services this task started. A failure is recorded, never raised."""
    from lu_machinery.orchestration import dispatch_isolation

    try:
        dispatch_isolation.stop_task_services(record)
    except Exception as exc:
        stops = list(record.get("task_service_stops") or [])
        stops.append({
            "unit": "", "result": "unverified", "postcondition": "unknown",
            "error": type(exc).__name__,
        })
        record["task_service_stops"] = stops


def _run_merge_closeout(request: dict) -> dict:
    """``merge_closeout --apply`` for a merged delivery, after the supervisor removes its worktree.

    The target comes from the verified merged delivery, not a boundary broker.
    """
    pr, repo, root = request.get("pr"), request.get("repo"), request.get("repo_root")
    if not (type(pr) is int and pr > 0 and isinstance(repo, str)
            and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{0,38}/[A-Za-z0-9._-]{1,100}", repo)
            and isinstance(root, str) and Path(root).is_absolute() and Path(root).is_dir()):
        return {"pr": pr, "returncode": None, "reason": "the closeout request is malformed"}
    stdout = io.StringIO()
    stderr = io.StringIO()
    try:
        from lu_machinery.orchestration import merge_closeout

        # Keep the supervisor's release and pinned registry across an on-disk package replacement.
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            returncode = merge_closeout.main([str(pr), "--repo", repo, "--repo-root", root, "--apply", "--json"])
    except Exception as exc:
        # A closeout crash must remain a receipt, as it was in the separate process.
        return {"pr": pr, "returncode": None, "reason": f"{type(exc).__name__}"}
    return {"pr": pr, "returncode": returncode, "stdout": stdout.getvalue()[-4000:], "stderr": stderr.getvalue()[-2000:]}


def _record_opened_prs(record: dict) -> None:
    """Record ``opened_prs``: the PRs (``owner/name#N``, any state) opened from this task's recorded branches
    since it started, so telemetry joins an author run to its PR while it is open, closed or merged by a successor.

    It reads the same conditional branch listing ``merged_delivery`` just read (a 304 when unchanged). A PR opened
    before the task started belongs to an earlier task on that branch. A failed read leaves ``opened_prs`` unset and
    records the typed unknown ``opened_prs_lookup`` (exception type only), so a later pass retries it.
    """
    try:
        repo, _base = git._repo_and_base(record)
        if repo is None:
            raise ValueError("the recorded remote is not a GitHub repository")
        started = datetime.fromisoformat(record["started_at"].replace("Z", "+00:00"))
        numbers: set[int] = set()
        for branch in sorted({record["worktree_branch"], record.get("publish_branch")} - {None}):
            for pr in git._branch_pulls(repo, branch):
                head = pr.get("head")
                number, created = pr.get("number"), pr.get("created_at")
                if type(number) is not int or number <= 0 or not isinstance(created, str):
                    raise ValueError("branch pull-request row has unexpected shape")
                if (isinstance(head, dict) and head.get("ref") == branch and git._same_repo_pr(pr, repo)
                        and datetime.fromisoformat(created.replace("Z", "+00:00")) >= started):
                    numbers.add(number)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RuntimeError, subprocess.SubprocessError) as exc:
        record["opened_prs_lookup"] = f"error:{type(exc).__name__}"
        return
    record.pop("opened_prs_lookup", None)
    record["opened_prs"] = [f"{repo}#{number}" for number in sorted(numbers)]


def _close_out(record: dict, merged: dict) -> None:
    """Run ``merge_closeout`` for each merged delivery once the worktree is removed; keep the first failed receipt."""
    try:
        root, _repository = git.resolve_repo(record.get("repo"))
    except (OSError, ValueError) as exc:
        record["closeout"] = {"pr": merged["number"], "returncode": None, "reason": type(exc).__name__}
        return
    receipts = [_run_merge_closeout({"pr": pr["number"], "repo": pr["repo"], "repo_root": str(root)})
                for pr in merged.get("pull_requests", [merged])]
    record["closeout"] = next((r for r in receipts if r.get("returncode") != 0), receipts[0])
    if len(receipts) > 1:
        record["closeouts"] = receipts


def _merged_proof_deferred(record: dict) -> bool:
    """Whether GitHub could not be asked for the merged proof a refusal awaits, before its deadline.

    Only a lookup that failed (``merged_delivery_lookup: error:<type>``, such as a rate-limit hold) defers; an
    answered ``no_match`` does not. An unreadable or past deadline ends the wait.
    """
    until = _text(record.get("merged_delivery_recheck_until"))
    lookup = _text(record.get("merged_delivery_lookup")) or ""
    if until is None or not lookup.startswith("error:") or _text(record.get("status")) not in {"no_deliverable", "failed"}:
        return False
    try:
        deadline = datetime.fromisoformat(until)
        return deadline.tzinfo is not None and datetime.now(UTC) < deadline
    except ValueError:
        return False


def _closeout_failed(record: dict) -> bool:
    """Whether the record holds a closeout receipt that is not a clean ``returncode: 0``."""
    closeout = record.get("closeout")
    return "closeout" in record and (not isinstance(closeout, dict) or closeout.get("returncode") != 0)


def _reap_settled(record: dict, patience: float = 0, salvage: bool = False, *,
                  borrower_paths: _BorrowerPaths | None = None) -> None:
    """Settle services and the worktree, close out merged delivery, then remove scratch.

    Merged proof found here also answers the refusal exit settlement left open for it (_answer_merged_refusal).
    The closeout receipt is housekeeping after the merge, never the delivery's status: a failed one is retained
    and makes ``wait`` exit non-zero (_closeout_failed).
    """
    _stop_task_services(record)
    # An orchestrator turn publishes nothing: no merged delivery is its result, and no salvage commits or
    # pushes what it left in its tree, which stays retained like any other dirty tree (DRIVERS-1122).
    if "orchestrator" in record:
        salvage = False
    # Attribution needs the checkout's origin. Keep it even when removal is refused.
    merged = None
    if record.get("mode") == "workspace-write" and "closeout" not in record and "orchestrator" not in record:
        merged = git.merged_delivery(record)
    if merged:
        _record_delivery(record, merged)
        _answer_merged_refusal(record, merged)
    if record.get("mode") == "workspace-write" and "orchestrator" not in record and "opened_prs" not in record:
        _record_opened_prs(record)
    # The merged lookup reads the tree's own origin, so a tree whose lookup GitHub refused stays for the sweep's reap.
    reap_worktree = _reap_worktree if borrower_paths is None else partial(_reap_worktree, borrower_paths=borrower_paths)
    reap_worktree(record, patience=patience, salvage=salvage,
                  verified_merged_head=record.get("head_sha") if merged else None,
                  keep_reason="github_deferred" if not merged and _merged_proof_deferred(record) else None)
    if record.get("worktree_disposition") == "removed":
        if merged:
            _close_out(record, merged)
        elif record.pop("merged_delivery_recheck_until", None) is not None:
            record["merged_delivery_recheck"] = "unanswered"  # the tree is gone, and with it the lookup's origin
    if scratch.settleable(record):
        liveness_kept = _text(record.get("worktree_disposition_reason")) in LIVENESS_REASONS
        _settle_task_scratch(record, liveness_kept=liveness_kept)
    _settle_read_only_boundary_scratch(
        record, liveness_kept=_text(record.get("worktree_disposition_reason")) in LIVENESS_REASONS,
    )
    _settle_test_artifacts(record)
    _compress_settled_logs(
        record,
        liveness_kept=_text(record.get("worktree_disposition_reason")) in LIVENESS_REASONS,
    )


def _settle_read_only_boundary_scratch(record: dict, *, liveness_kept: bool) -> None:
    """Remove local read-only boundary scratch after dead-supervisor recovery once the provider is quiet."""
    if liveness_kept or _placed_server(record) is not None or _provider_alive(record) is not False:
        return
    task_id = record.get("task_id")
    if not isinstance(task_id, str) or not task_id:
        return
    wb_recorded = record.get("write_boundary_scratch")
    if isinstance(wb_recorded, str):
        try:
            expected_wb = str(write_boundary_scratch_path(task_id))
        except ValueError:
            expected_wb = None
        if expected_wb is not None and wb_recorded == expected_wb and os.path.lexists(wb_recorded) and (
            residue := write_boundary.discard(task_id)
        ):
            record["write_boundary_cleanup"] = residue
    agy_recorded = record.get("read_only_boundary_scratch")
    if isinstance(agy_recorded, str):
        try:
            expected_agy = str(agy_sandbox.scratch(task_id))
        except ValueError:
            expected_agy = None
        if expected_agy is not None and agy_recorded == expected_agy and os.path.lexists(agy_recorded) and (
            residue := agy_sandbox.discard(task_id)
        ):
            record["read_only_boundary_cleanup"] = residue


def _settle_test_artifacts(record: dict) -> None:
    """Under the settlement lock, after worktree liveness checks. Retention retries uncertain cases."""
    if (not _finished(record) or store.parse_utc_timestamp(record.get("finished_at")) is None
            or record.get("admission_hold") is not None
            or record.get("launch_mode") != "scope" or _unsettled(record) or _placed_server(record) is not None
            or "test_artifacts" in record):
        return
    try:
        task_id = record["task_id"]
        path = store.record_path(task_id)
        if not os.path.lexists(path.with_suffix(".artifacts")):
            return
        from lu_machinery.orchestration import release_pause
        from lu_machinery.orchestration.dead_worker_state import worker_liveness

        current = store.read(task_id, record["run_nonce"])
        if (not current or current.get("task_id") != task_id or not _finished(current)
                or current.get("admission_hold") is not None or current.get("finished_at") != record["finished_at"]
                or (record.get("pid") not in (None, os.getpid()) and worker_liveness(record) is not False)
                or _task_log_hold_reason(task_id, current) or _provider_alive(record) is not False
                or any(task_id in pause["targets"] for pause in release_pause.inspect_active_pauses(path.parent))):
            return
        root = os.open(path.parent, scratch._DIR_FLAGS)
        try:
            # A reused ID can share artifacts with older answers. Only retention checks the whole history.
            with store.task_archive_lock(path.parent):
                if store.candidate_task_record_names(task_id, os.listdir(root)) != (path.name,):
                    return
                with contextlib.suppress(FileNotFoundError):
                    archive = os.open(store.ARCHIVE_DIR_NAME, scratch._DIR_FLAGS, dir_fd=root)
                    try:
                        if store.candidate_task_record_names(task_id, os.listdir(archive)):
                            return
                    finally:
                        os.close(archive)
            answer = scratch.artifact_reference(root, f"{task_id}.result", digest=current.get("result_sha256"))
            refs = scratch.reference_text(answer, json.dumps(record, ensure_ascii=False))
            for other in store.list_tasks(active_only=True):
                prompt = store.record_path(other["task_id"]).with_suffix(".prompt")
                text = scratch.reference_text(json.dumps(other, ensure_ascii=False), scratch.artifact_reference(root, prompt.name))
                if f"{task_id}.artifacts/" in text:
                    refs += "\n" + text
            tests = scratch.TestArtifacts(refs)
            scratch.check_receipt_space(record)
            tests.prune(root, f"{task_id}.artifacts", apply=True)
            record["test_artifacts"] = tests.summary()
        finally:
            os.close(root)
    except (OSError, ValueError, RuntimeError, KeyError, TypeError, ImportError, OverflowError) as exc:
        logging.getLogger(__name__).warning("artifact cleanup deferred: %s", type(exc).__name__)


_LOG_COMPRESS_RETRY_STATES = frozenset({"deferred", "compress_refused"})


def _set_log_compression(record: dict, outcomes: dict[str, str]) -> bool:
    if record.get("log_compression") == outcomes:
        return False
    record["log_compression"] = outcomes
    return True


def _logs_need_compression(record: dict) -> bool:
    """Whether a settled task's log compression was deferred or interrupted and should retry."""
    if not _finished(record):
        return False
    recorded = record.get("log_compression")
    return isinstance(recorded, dict) and any(state in _LOG_COMPRESS_RETRY_STATES for state in recorded.values())


def _task_log_hold_reason(task_id: str, record: dict) -> str | None:
    """Return a hold reason when retention policy requires keeping this task's logs raw."""
    if store.retention_hold_error(record):
        return "held:retention_hold_invalid"
    if record.get("worktree_retention_hold") is True:
        return "held:retention_hold"
    try:
        from lu_machinery.hygiene import batch_state_retention

        holds = [
            entry["parts"][1:]
            for entry in batch_state_retention.load_holds(batch_state_retention.RETENTION_LIST)
            if entry["parts"][0] == "tasks"
        ]
    except (OSError, ValueError, KeyError, TypeError, ImportError):
        return "held:retention_list_unavailable"
    for hold in holds:
        if not hold:
            return "held:batch_state_hold"
        if hold[0] == "logs" and len(hold) == 1:
            return "held:batch_state_hold"
        for stream in ("stdout", "stderr"):
            parts = ("logs", f"{task_id}.{stream}.log")
            if parts[: len(hold)] == hold or hold[: len(parts)] == parts:
                return "held:batch_state_hold"
        head = hold[1] if hold[0] in {"archive", "logs"} and len(hold) > 1 else hold[0]
        if head == task_id or head.startswith(f"{task_id}."):
            return "held:batch_state_hold"
    return None


def _compress_settled_logs(record: dict, *, liveness_kept: bool = False) -> bool:
    """Losslessly gzip-compress a settled task's stdout and stderr logs under the task-state lock.

    Preserves live runs, retention holds, preexisting compressed logs on task-ID reuse, and
    unsafe filesystem entries. Never raises out of settlement; transient failures record
    ``compress_refused`` or ``deferred`` for retry by ``settle_left_worktrees``.
    """
    if not _finished(record) or record.get("admission_hold") is not None:
        return False
    task_id = _text(record.get("task_id"))
    run_nonce = _text(record.get("run_nonce"))
    if not task_id or not run_nonce:
        return False
    if (hold := _task_log_hold_reason(task_id, record)) is not None:
        return _set_log_compression(record, {"stdout": hold, "stderr": hold})
    if liveness_kept or _text(record.get("worktree_disposition_reason")) in LIVENESS_REASONS:
        if "log_compression" in record:
            return _set_log_compression(record, {"stdout": "deferred", "stderr": "deferred"})
        return False
    try:
        provider_alive = _provider_alive(record)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        provider_alive = None
    if provider_alive is not False:
        if "log_compression" in record:
            return _set_log_compression(record, {"stdout": "deferred", "stderr": "deferred"})
        return False
    pid = record.get("pid")
    if type(pid) is int and pid != os.getpid():
        try:
            from lu_machinery.orchestration.dead_worker_state import worker_liveness

            if worker_liveness(record) is not False:
                if "log_compression" in record:
                    return _set_log_compression(record, {"stdout": "deferred", "stderr": "deferred"})
                return False
        except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, ImportError):
            if "log_compression" in record:
                return _set_log_compression(record, {"stdout": "deferred", "stderr": "deferred"})
            return False
    try:
        from lu_machinery.config_layer import ConfigLayerError, load_config_data

        min_bytes = int(load_config_data("task_log_retention.yaml")["compression"]["min_bytes"])
    except (ConfigLayerError, OSError, ValueError, KeyError, TypeError, ImportError):
        if "log_compression" in record:
            return _set_log_compression(record, {"stdout": "deferred", "stderr": "deferred"})
        return False
    try:
        path = store.record_path(task_id)
    except ValueError:
        return _set_log_compression(record, {"stdout": "compress_refused", "stderr": "compress_refused"})
    logs_dir = path.parent / "logs"
    try:
        logs_fd = os.open(logs_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return _set_log_compression(record, {"stdout": "missing", "stderr": "missing"})
    except OSError:
        return _set_log_compression(record, {"stdout": "compress_refused", "stderr": "compress_refused"})
    try:
        task_log_io.cleanup_compress_tmp_below(logs_fd, task_id)
        is_live_supervisor = type(pid) is int and pid == os.getpid()

        def _record_unchanged() -> bool:
            try:
                current = store.read(task_id, run_nonce)
            except (OSError, ValueError):
                return False
            return (
                isinstance(current, dict)
                and current.get("task_id") == task_id
                and current.get("run_nonce") == run_nonce
                and _finished(current)
                and current.get("admission_hold") is None
                and not store.retention_hold_error(current)
                and current.get("worktree_retention_hold") is not True
            )

        outcomes: dict[str, str] = {}
        for stream in ("stdout", "stderr"):
            name = f"{task_id}.{stream}.log"
            # While the supervisor itself is still running, fd 2 points at stderr.log; defer large
            # stderr until after supervisor exit so post-settlement diagnostics are not unlinked (#3859 F3).
            if stream == "stderr" and is_live_supervisor:
                try:
                    info = os.stat(name, dir_fd=logs_fd, follow_symlinks=False)
                except FileNotFoundError:
                    outcomes[stream] = "missing"
                    continue
                except OSError:
                    outcomes[stream] = "compress_refused"
                    continue
                if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
                    outcomes[stream] = "compress_refused"
                elif info.st_size <= min_bytes:
                    outcomes[stream] = "below_compress_threshold"
                else:
                    outcomes[stream] = "deferred"
                continue
            outcome, _before, _after = task_log_io.compress_task_log_below(
                logs_fd,
                name,
                task_id=task_id,
                min_bytes=min_bytes,
                verify_unchanged=_record_unchanged,
            )
            outcomes[stream] = outcome
    except (OSError, ValueError, KeyError, TypeError):
        return _set_log_compression(record, {"stdout": "compress_refused", "stderr": "compress_refused"})
    finally:
        os.close(logs_fd)
    return _set_log_compression(record, outcomes)


_VALID_SCRATCH_DISPOSITIONS = frozenset({"removed", "absent", "retained", "in_use", "failed", "kept", "refused"})


def _record_placed_scratch_outcome(
    path: Path, record: dict, disposition: str, reason: str, found_bytes: int | None
) -> None:
    """Persist a placed task's scratch disposition under the task-state lock and mirror it into ``record``."""
    with store.task_state_lock(path):
        current = store.read(record["task_id"], record.get("run_nonce"), missing_ok=True)
        if (
            isinstance(current, dict)
            and current.get("task_id") == record["task_id"]
            and current.get("run_nonce") == record.get("run_nonce")
            and scratch.settleable(current)
        ):
            current.update(
                task_scratch_disposition=disposition,
                task_scratch_disposition_reason=reason,
                task_scratch_bytes=found_bytes,
            )
            store.replace(current, path, require_existing=True, settlement_retry=True)
    record.update(
        task_scratch_disposition=disposition,
        task_scratch_disposition_reason=reason,
        task_scratch_bytes=found_bytes,
    )


def _settle_placed_task_scratch(
    path: Path, record: dict, placed_run: placement.PlacementRun | None = None
) -> None:
    """Settle a placed write task's scratch on its peer server outside the task-state lock (#3198 AC-02).

    Requires declared artifacts to be taken over (``promoted`` or ``none``) before asking the peer to settle,
    and relies on the peer's own quiet-launch check to prove the process gone. A lost connection or refusal
    leaves the disposition retried (never ``removed``) for the next hourly pass.
    """
    if _placed_server(record) is None or record.get("mode") != "workspace-write" or not scratch.pending(record):
        return
    if placed_run is None:
        try:
            placed_run = _open_placed_run(path, record)
        except FileNotFoundError:
            _record_placed_scratch_outcome(path, record, "absent", "no scratch created by this run", None)
            return
        except placement.PlacementError:
            _record_placed_scratch_outcome(path, record, "retained", "placement configuration unavailable", None)
            return
    try:
        outcome = placed_run.read()
    except (OSError, ValueError, placement.PlacementError):
        _record_placed_scratch_outcome(path, record, "retained", "placement record unreadable", None)
        return
    raw_launches = outcome.get("launches")
    launches = raw_launches if isinstance(raw_launches, dict) else {}
    n = outcome.get("current_launch")
    if n is None and not launches:
        _record_placed_scratch_outcome(path, record, "absent", "no scratch created by this run", None)
        return
    if type(n) is not int or n < 1:
        n = max((int(k) for k in launches if isinstance(k, str) and k.isdigit()), default=1)
    artifacts = outcome.get("artifacts")
    if not isinstance(artifacts, dict) or artifacts.get("state") not in ("promoted", "none"):
        _record_placed_scratch_outcome(path, record, "retained", "placed artifacts not yet taken over", None)
        return
    h = outcome.get("h")
    expected_h = placement.run_hash(record["task_id"], str(record.get("run_nonce") or ""))
    if not isinstance(h, str) or h != expected_h:
        _record_placed_scratch_outcome(path, record, "refused", "placement run identity mismatch", None)
        return
    try:
        raw = placed_run.hands.get(h, n, "scratch-settle", 0, 4096, timeout=placed_run.settings.import_seconds)
    except (placement.HandsUnreachable, placement.HandsReplyLost, OSError):
        _record_placed_scratch_outcome(path, record, "retained", "peer scratch settlement unanswered", None)
        return
    except placement.HandsRefused as exc:
        if exc.code == "not_collected":
            _record_placed_scratch_outcome(path, record, "retained", "the provider is not proven gone", None)
        elif exc.code == "not_listed":
            _record_placed_scratch_outcome(path, record, "retained", "peer does not support scratch settlement", None)
        elif exc.code == "released":
            _record_placed_scratch_outcome(path, record, "retained", "peer scratch identity unavailable", None)
        else:
            _record_placed_scratch_outcome(path, record, "failed", f"peer_refused:{exc.code}"[:300], None)
        return
    try:
        doc = json_depth.loads(raw.decode("utf-8"), max_depth=4)  # not-a-parameter: fixed three-field scratch-outcome reply depth
    except (UnicodeDecodeError, ValueError, RecursionError):
        _record_placed_scratch_outcome(path, record, "retained", "peer scratch settlement reply invalid", None)
        return
    if (
        not isinstance(doc, dict)
        or set(doc) != {"disposition", "reason", "bytes"}
        or not isinstance(doc["disposition"], str)
        or doc["disposition"] not in _VALID_SCRATCH_DISPOSITIONS
        or not isinstance(doc["reason"], str)
        or not (doc["bytes"] is None or (type(doc["bytes"]) is int and doc["bytes"] >= 0))
    ):
        _record_placed_scratch_outcome(path, record, "retained", "peer scratch settlement reply invalid", None)
        return
    _record_placed_scratch_outcome(path, record, doc["disposition"], doc["reason"][:300], doc["bytes"])


def _retry_placed_task_scratch(path: Path, record: dict) -> None:
    """Hourly retry for a placed write task's scratch: finish pending artifact/release reconciliation, then settle."""
    if _placed_server(record) is None or record.get("mode") != "workspace-write" or not scratch.pending(record):
        return
    try:
        placed_run = _open_placed_run(path, record)
    except FileNotFoundError:
        _record_placed_scratch_outcome(path, record, "absent", "no scratch created by this run", None)
        return
    except placement.PlacementError:
        _record_placed_scratch_outcome(path, record, "retained", "placement configuration unavailable", None)
        return
    with contextlib.suppress(
        OSError,
        ValueError,
        placement.PlacementError,
        placement.HandsUnreachable,
        placement.HandsReplyLost,
        placement.HandsRefused,
    ):
        outcome = placed_run.read()
        artifacts = outcome.get("artifacts")
        charge = placement.ChargeIndex(placement.state_directory(path.parent)).lookup(
            placed_run.hands.server, record["task_id"], str(record.get("run_nonce") or "")
        )
        if charge is not None or not isinstance(artifacts, dict) or artifacts.get("state") not in ("promoted", "none"):
            reconcile_placement(
                path.parent,
                placed_run.hands,
                placed_run.settings,
                settled_run=(record["task_id"], str(record.get("run_nonce") or "")),
            )
    _settle_placed_task_scratch(path, record, placed_run)


def _settle_task_scratch(record: dict, *, liveness_kept: bool = False) -> None:
    """Remove the task's scratch, its write worker's TMPDIR, once the provider is proven gone (scratch.settle).

    The proof is taken fresh from the run's own identity on every pass, whatever the worktree or task status
    says. ``liveness_kept`` is this pass's own verdict that the provider may still run, which keeps it too.
    A service this task started that is not proven stopped once the provider is gone keeps it too: the scratch
    holds the list of them. Only a scope launch's probe sees every descendant from any process, so only a scope
    launch's scratch is released here. A fallback launch's scratch is kept for good (``kept``) and left to
    tmp_sweep's settled-task rule. Placed write tasks settle on their peer outside the task-state lock.
    """
    if _placed_server(record) is not None and record.get("mode") == "workspace-write":
        if "task_scratch_disposition" not in record:
            record.update(
                task_scratch_disposition="retained",
                task_scratch_disposition_reason="placed scratch awaiting peer settlement",
                task_scratch_bytes=None,
            )
        return

    def provider_gone() -> bool:
        return not liveness_kept and _provider_alive(record) is False

    def services_running() -> str | None:
        # Asked only once the provider is proven gone, when no task process is left to register another service.
        # The scratch's task-services.txt names them (dispatch_isolation), so every one is stopped and checked first.
        _stop_task_services(record)
        stops = record.get("task_service_stops")
        unstopped = stops is not None and (not isinstance(stops, list) or any(
            not isinstance(row, dict) or row.get("postcondition") != "true" for row in stops))
        return "task services not proven stopped" if unstopped else None

    if record.get("launch_mode") != "scope":
        kept = "a fallback launch's process tree is never proven gone; kept for tmp_sweep's settled-task rule"
        scratch.settle(record, provider_gone, kept, final=True)
        return
    scratch.settle(record, provider_gone, hold=services_running)


def _liveness_kept(record: dict, stopped, deadline: float) -> str | None:
    """Why the provider's process tree may still run after ``_end_own_scope`` returned ``stopped``; None once gone.

    Waits until ``deadline`` for the tree to empty. A failed fallback stop names each survivor it saw.
    """
    if record.get("launch_mode") == "popen-fallback" and stopped is not None and not stopped.ok:
        # Only the process group's id is recorded for a fallback launch, so a descendant that left it is
        # invisible to the liveness check below. Name each survivor so a later retry still sees it.
        survivors = {str(proc.pid): identity for proc in stopped.survivors if (identity := _identity(proc.pid))}
        record["fallback_survivors"] = survivors
        return "provider_processes_alive" if survivors else "provider_liveness_unknown"
    while (alive := _provider_alive(record)) and time.monotonic() < deadline:
        time.sleep(0.05)
    if alive is not False:
        return "provider_processes_alive" if alive else "provider_liveness_unknown"
    return None


def _reap_worktree(record: dict, patience: float = 0, salvage: bool = False, *,
                   verified_merged_head: str | None = None, keep_reason: str | None = None,
                   borrower_paths: _BorrowerPaths | None = None) -> None:
    """Record the task worktree's disposition and remove the task's caches.

    The worktree goes only once the provider's whole process tree is proven gone; liveness that
    cannot be proven either way keeps it. A finished scope launch first ends whatever that scope
    still holds, so a stray descendant cannot keep a published tree. With salvage
    (git.settle_worktree), that proof is taken again with the borrower check, before the salvage
    push and under the removal lock.
    """
    deadline = time.monotonic() + patience
    record.pop("worktree_disposition_detail", None)  # a retry replaces an earlier attempt's detail
    stopped = _end_own_scope(record)
    try:
        if (reason := _liveness_kept(record, stopped, deadline)) is not None:
            record.update(worktree_disposition="retained", worktree_disposition_reason=reason)
            return
        if keep_reason is not None:  # the caller still needs the tree: kept after the same liveness decision
            record.update(worktree_disposition="retained", worktree_disposition_reason=keep_reason)
            return

        if _peer_only_reader(record):
            record.update(worktree_disposition="absent", worktree_disposition_reason="peer_only")
            return

        def borrowed() -> bool:
            return (salvage and _provider_alive(record) is not False) or _borrowed(record, borrower_paths)

        try:
            record.update(git.settle_worktree(record, borrowed=borrowed, salvage=salvage,
                                              verified_merged_head=verified_merged_head))
            if _placed_server(record) is not None:
                _apply_placed_worktree_disposition(record)
        except ImportError as exc:
            # Settlement's code could not be loaded: keep the tree and let the scheduled cleanup, a fresh process, finish.
            record.update(worktree_disposition="retained", worktree_disposition_reason=git.CODE_UNAVAILABLE,
                          worktree_disposition_detail=f"{type(exc).__name__}: {exc}")
        except Exception:
            record.update(worktree_disposition="error", worktree_disposition_reason="settlement_failed")
    finally:
        # After the liveness decision, so the recorded result is not taken while the provider can still
        # write a cache; a retained tree is retried by the sweep, and its caches with it (PR298-F3).
        _clear_task_caches(record)


def _holds_task_caches(record: dict) -> bool:
    """Whether a finished task may still have caches to remove, or a walk or removal failure to retry.

    Decided from the record, without a walk: an empty ``task_cache_residue`` is settlement's empty-cache
    result, anything else recorded is residue to retry, and a record without one (settled before the
    result was recorded, never reaped, or with a provider not yet proven gone) is walked by the locked
    removal, which records its result.
    """
    if not _finished(record):
        return False
    return bool(record.get("task_cache_residue") != [])


def _text(value: object) -> str | None:
    """A record field read for a membership test: a string, else None, so a malformed value never raises."""
    return value if isinstance(value, str) else None


def _finished(record: dict) -> bool:
    """A task with a known terminal status; a malformed or unknown status reads as live."""
    return _text(record.get("status")) in store.TERMINAL


def _unsettled(record: dict) -> bool:
    return _finished(record) and (
        record.get("worktree_disposition") is None or _text(record.get("worktree_disposition_reason")) in RETRY_REASONS)


def _tree_needs_retry(record: dict) -> bool:
    worktree = record.get("worktree_path")
    return _unsettled(record) and isinstance(worktree, str) and bool(worktree) and Path(worktree).is_dir()


def settle_left_worktrees(salvage: bool = False) -> None:
    """Retry finished tasks' worktrees and remove their caches during scheduled cleanup, including crash recovery.

    Admission and worker exit do not call this store-wide sweep. Each worker settles only
    its own task. The hourly hygiene run passes salvage for the trees settlement keeps.
    """
    undisposed: list[dict] = []
    retained: list[dict] = []
    housekeeping: list[dict] = []
    owned: list[dict] = []
    unrecorded: list[dict] = []
    active_session_places: set[str] = set()
    for record in store.list_tasks():
        if record.get("schema_version") != 2:
            continue
        with contextlib.suppress(OSError, ValueError, KeyError, TypeError, AttributeError):
            if _text(record.get("status")) in store.ACTIVE:
                record = _observe(record)
            if _text(record.get("status")) in store.ACTIVE:
                sess = record.get("session")
                if isinstance(sess, dict) and isinstance(sess.get("place"), str):
                    active_session_places.add(sess["place"])
            if "owner" in record and _finished(record):
                owned.append(record)
            if verdict_record.due(record):
                unrecorded.append(record)
            if _tree_needs_retry(record):
                queue = undisposed if record.get("worktree_disposition") is None else retained
                queue.append(record)
            elif (_holds_task_caches(record) or scratch.pending(record) or _logs_need_compression(record)
                  or session_retention.session_expired(record)):
                housekeeping.append(record)

    # Give every new terminal tree a disposition before attempting salvage on old retained trees or
    # walking caches and scratch for runs that have no remaining worktree.
    borrower_paths = _BorrowerPaths()
    for record in (*undisposed, *retained, *housekeeping):
        # A damaged record is skipped, never allowed to end the sweep for the records after it.
        with contextlib.suppress(OSError, ValueError, KeyError, TypeError, AttributeError):
            _settle_left(record, salvage, borrower_paths)
    with contextlib.suppress(OSError, ValueError):
        session_retention.expire_kept_sessions_dir(active_places=frozenset(active_session_places), apply=True)
    item_owner.hand_over(owned)
    for record in unrecorded:
        verdict_record.settle(record)


def _settle_left(record: dict, salvage: bool, borrower_paths: _BorrowerPaths | None = None) -> None:
    """One finished task's retry: its worktree, else its caches and scratch, under its task-state lock."""
    path = store.record_path(record["task_id"])
    reaped: dict | None = None
    placed_scratch_record: dict | None = None
    # wait() takes this lock before it reports a terminal task, so it never returns mid-removal.
    with store.task_state_lock(path):
        current = json_depth.loads(store.read_regular_bytes(path), max_depth=512)
        if (not isinstance(current, dict) or current.get("task_id") != record["task_id"]
                or current.get("run_nonce") != record.get("run_nonce")):
            return
        if _tree_needs_retry(current):
            _reap_settled(current, salvage=salvage, borrower_paths=borrower_paths)
            store.replace(current, path, require_existing=True, settlement_retry=True)
            reaped = current
        else:
            # A task settled without a worktree, or by an earlier pass, still sheds its caches and scratch.
            before = current.copy()
            if _holds_task_caches(current):
                _clear_task_caches(current)
            if scratch.pending(current):
                _settle_task_scratch(current)
            if _logs_need_compression(current):
                _compress_settled_logs(current)
            if session_retention.session_expired(current):
                session_retention.expire_record_session(current)
            if current != before:
                store.replace(current, path, require_existing=True, settlement_retry=True)
        if _placed_server(current) is not None and scratch.pending(current):
            placed_scratch_record = dict(current)
    if placed_scratch_record is not None:
        _retry_placed_task_scratch(path, placed_scratch_record)
    if reaped is not None and "orchestrator" not in reaped and _finished(reaped):
        _release_parent_stream_if_settled(reaped)


def retire_unspawned_run(observed: dict) -> None:
    """Free a task id whose finished run never spawned a worker, so dispatch can reuse it (#2252).

    The run's reserved tree is settled by the scheduled cleanup's own retry (``_settle_left``), which removes a
    clean tree and its branch. Then, under the record lock, the same run must still be the id's record, and its
    tree must be gone. The record is then moved aside as the id's superseded history (``store.archive_superseded``).
    A tree that settlement keeps refuses with its disposition: removing it is a person's decision.
    """
    from lu_machinery.orchestration.dispatch_admission import is_unspawned_terminal_record

    task_id = observed["task_id"]
    path = store.record_path(task_id)
    with contextlib.suppress(FileNotFoundError):  # a concurrent relaunch moved it aside: reserve() picks one winner
        _settle_left(observed, salvage=False)
    with store.task_state_lock(path):
        current = store.read(task_id, missing_ok=True)
        if current is None:
            return
        if current.get("run_nonce") != observed.get("run_nonce") or not is_unspawned_terminal_record(current):
            raise ValueError("task id already exists; choose a new task id")
        if (refusal := _unspawned_tree_refusal(current) or _unspawned_branch_refusal(current)) is not None:
            raise ValueError(refusal)
        try:
            store.archive_superseded(path)
        except FileNotFoundError:  # only the long-term archive holds it: that id stays spent
            raise ValueError("task id already exists; choose a new task id") from None
        except OSError as exc:
            raise ValueError(f"task_id_relaunch_refused: could not move the never-spawned run's record aside: "
                             f"{type(exc).__name__}") from None


def check_unspawned_run(observed: dict) -> None:
    """Refuse, writing nothing, a dry run whose start ``retire_unspawned_run`` would refuse."""
    if not store.record_path(observed["task_id"]).exists():  # only the long-term archive holds it: that id stays spent
        raise ValueError("task id already exists; choose a new task id")
    record = dict(observed)
    goes = {}
    if _tree_needs_retry(record):
        goes = git.settle_worktree(record, borrowed=partial(_borrowed, record), preview=True)
        record.update(goes)
    if goes.get("worktree_disposition") != "removed":
        refusal = _unspawned_tree_refusal(record) or _unspawned_branch_refusal(record)
    elif goes["worktree_disposition_reason"] != "clean":  # the tree goes, but only its branch holds its commit
        refusal = _unspawned_branch_refusal(record)
    else:
        return
    if refusal is not None:
        raise ValueError(refusal)


def _unspawned_tree_refusal(record: dict) -> str | None:
    """Why the never-spawned run's worktree blocks reusing its id, or None once it is gone."""
    tree = record.get("worktree_path")
    if tree is None or (isinstance(tree, str) and tree and not store.worktree_may_exist(tree)):
        return None
    return (f"task_id_relaunch_refused: the never-spawned run {record['run_nonce']} still has its worktree "
            f"{tree} (worktree_disposition={record.get('worktree_disposition')!r}, "
            f"reason={record.get('worktree_disposition_reason')!r}); choose a new task id, or have a person "
            f"who checked that it holds no work remove it with the guarded worktree_claims remove {tree} "
            f"--owner-task-id {record['task_id']} (its branch then refuses reuse the same way)")


def _unspawned_branch_refusal(record: dict) -> str | None:
    """Why the never-spawned run's task branch blocks reusing its id, or None once no such branch exists.

    The hold names ``<agent>/<id>`` before ``git worktree add -b`` creates it, so a branch of that name proves no
    ownership by this run and is never deleted here: settlement deletes the branch of a tree it removes, and a
    branch left by a hand removal (or by anything else) is a person's to delete. Only a proven absence passes.
    """
    branch = record.get("worktree_branch")
    if branch is None:
        return None
    refusal = f"task_id_relaunch_refused: the never-spawned run's branch {branch!r}"
    if not (isinstance(branch, str) and branch):
        return f"{refusal} is malformed"
    ref = f"refs/heads/{branch}"
    try:
        repo = git.resolve_repo(record.get("repo"))[0]
        listed = git._git(repo, "for-each-ref", "--format=%(refname)", ref, isolate=True)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return f"{refusal} could not be checked: {type(exc).__name__}"
    if ref in listed.splitlines():
        # Its name was recorded before git created it, so it may hold someone else's work: no deletion is advised.
        return (f"{refusal} still exists and is not proven to be this run's; choose a new task id, or have a person "
                f"who checked that it holds no work of its own delete it")
    return None


def _mark_running(record: dict, **fields: object) -> None:
    """Switch the record to ``running``; ``running_at`` keeps the first switch, so a relaunch never moves it."""
    record.update(status="running", **fields)
    if record.get("running_at") is None:
        record["running_at"] = store.now()


def _record_stopped_command(record: dict, path: Path, note: StoppedCommand) -> None:
    from lu_machinery.telemetry.emit import emit_event

    record["last_stopped_command"] = {**note, "at": store.now()}
    store.replace(record, path, require_existing=True)
    emit_event(note["kind"], {"task_id": record["task_id"], "run_nonce": record["run_nonce"], **note})


def _record_provider_findings(record: dict, parsed: ParsedResult) -> None:
    """Keep the provider's Codex process rejection reasons, model switches and MCP client failures on the record.

    Each distinct MCP failure is also one telemetry event naming the server, phase and task (#2466).
    """
    from lu_machinery.telemetry.emit import emit_event

    if reasons := getattr(parsed, "exec_rejection_reasons", ()):
        record["codex_exec_rejection_reasons"] = list(reasons)
    if parsed.switched_models:
        record["switched_models"] = list(parsed.switched_models)
    if failures := parsed.mcp_failures:
        record["mcp_failures"] = [dict(failure) for failure in failures]
        for failure in failures:
            emit_event("mcp_client_failure", {"task_id": record["task_id"], "run_nonce": record.get("run_nonce"),
                                              "agent": record.get("agent"), **failure})


def _end_lingering(child: subprocess.Popen, spec: TaskSpec) -> None:
    """End a provider that outlived its terminal result, keeping what its launcher still has to write.

    A read-only launcher (AGY's or the write boundary's) records its receipt once the sandbox exits, so only
    the sandbox's tree is killed and the launcher is given time to finish; a write provider gets the same
    grace. Anything still alive after that is killed whole.
    """
    if spec.mode == "workspace-write" or spec.mode == "read-only":
        with contextlib.suppress(psutil.Error):
            for process in psutil.Process(child.pid).children():
                process.kill()
        with contextlib.suppress(subprocess.TimeoutExpired):
            child.wait(timeout=TERMINAL_EXIT_GRACE_S)
    if child.returncode is None:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(child.pid, signal.SIGKILL)
        child.wait()


def _verdict_failure(record: dict, text: str | None) -> str | None:
    """Check a Ukrainian verdict or diagnose an unstructured code-review reply."""
    try:
        from lu_machinery.review.verdict_parser import recognized_verdicts

        verdicts = set(recognized_verdicts(text or ""))
    except Exception:
        return "review_gate_error"
    if not verdicts:
        return None if _item_judgments_verdict(record, text) else "review_missing_verdict_line"
    return "review_ambiguous_verdict" if len(verdicts) > 1 else None


def _item_judgments_verdict(record: dict, text: str | None) -> str | None:
    """The verdict a valid ``ukrainian-item-judgments`` block carries, or None.

    The Ukrainian contract with an item denominator has the reviewer return only that
    block (``review-loop/references/ukrainian.md``). The recorder's own parser judges it
    against the brief's frozen packet, as the recorder does.
    """
    if record.get("review_profile") != "ukrainian" or not text:
        return None
    from lu_machinery.review.review_contract import ContractError, item_judgments_verdict, load_frozen_item_packet

    try:
        packet = load_frozen_item_packet(record)
        return item_judgments_verdict(packet, text) if packet is not None else None
    except ContractError:
        return None


def _correction_stdin(prior: str) -> bytes:
    """One format repair. The verdict, findings, and their meaning stay as they were."""
    return (
        "The previous reply is not a recordable review.\n"
        "Return only one JSON object matching code-review-findings.v1.\n"
        "Keep the same verdict, the same findings, and the same meaning.\n"
        "Include confidence and verbatim where the schema requires them.\n"
        "Copy overall.review_complete exactly as the previous reply's findings object gave it; "
        "omit it when that reply had none. A correction never attests completion.\n"
        "Preserve any security verdict. Do not add or upgrade a security sign-off.\n\n"
        "Previous reply:\n"
        f"{prior}\n"
    ).encode()


def _format_correction(record: dict, text: str | None, launches: int) -> tuple[bytes, dict] | None:
    """A second launch after the receipt gate refuses a schemaless code review.

    Schema-capable providers fail closed on their own schema check. An ambiguous
    reply is not rewritten into one verdict. One launch is the limit. A monthly credit review gets none:
    the second launch's receipt and usage would replace the review's own model proof and cost (#3162, #4308).
    """
    from lu_machinery.dispatcher.providers.opencode import is_gemini_endpoint, is_openai_endpoint

    if (launches >= 1 or record.get("require_review_verdict") is not True
            or is_gemini_endpoint(record.get("provider")) or is_openai_endpoint(record.get("provider"))):
        return None
    if not text or not text.strip():
        return None
    from lu_machinery.review.review_contract import decision_lock, schema_path

    if schema_path(profile=record.get("review_profile"), task=record) is None:
        return None
    lock = decision_lock(text)
    # A correction is accepted only when this reply already states one decision.
    # With nothing to lock, a second reply would be a new verdict.
    if lock["ambiguous"] or (lock.get("payload") is None and len(lock.get("verdicts") or []) != 1):
        return None
    lock["original_reply"] = text
    return _correction_stdin(text), lock


def _receipt_failure(record: dict, text: str | None, *, lock: dict | None = None) -> str | None:
    """A code review settles only when the reply is a canonical receipt.

    A verdict line alone is not a receipt. Ukrainian reviews do not use this
    object, so they keep the verdict gate.
    """
    if record.get("schema_version") != 2 or record.get("require_review_verdict") is not True:
        return None
    from lu_machinery.review.review_contract import (
        ContractError,
        _effective_verdict,
        canonical_receipt_payload,
        correction_refusal,
        parse_reviewer_json,
        schema_path,
    )

    reply = text or ""
    try:
        if schema_path(profile=record.get("review_profile"), task=record) is None:
            return _verdict_failure(record, text)
        payload = canonical_receipt_payload(reply)
        if lock is not None:
            if refusal := correction_refusal(lock, payload):
                return refusal
            from lu_machinery.review.record_cf_verdict import _security_signals, _signed_off

            original = lock["original_reply"]
            original_security = _security_signals(original)
            corrected_security = _security_signals(reply)
            if (
                (_signed_off(reply, corrected_security) and not _signed_off(original, original_security))
                or (_effective_verdict(payload) == "APPROVED" and original_security.open and not corrected_security.open)
            ):
                return "review_security_attestation_refused"
    except ContractError as exc:
        if str(exc).startswith("review_completion_not_attested:"):
            # The receipt already passed parsing and schema validation.
            # A correction that changed the verdict still reports that conflict.
            if lock is not None and (refusal := correction_refusal(lock, parse_reviewer_json(reply))):
                return refusal
            return "review_completion_not_attested"
        # A present but invalid findings object is a contract failure. The
        # Markdown scanner is only needed to diagnose replies without one.
        if str(exc).startswith((
            "empty_review_input", "non_json_or_chatter:", "legacy_FINDING_text_removed:",
            "review_envelope_invalid_headers", "review_envelope_duplicate_",
        )):
            return _verdict_failure(record, text) or "review_gate_error"
        return "review_gate_error"
    except Exception:
        return "review_gate_error"
    return None


_CHILD_OOM_SCORE_ADJ_DELTA = 300
_SUPERVISOR_OOM_SCORE_ADJ = 200  # what the user manager gives a unit


def _reset_own_oom_score_adj(path: Path = Path("/proc/self/oom_score_adj")) -> None:
    """Drop the raised score a supervisor inherits when a worker's command dispatched it (``worker_shell.bash``).

    Without this its provider and the provider's commands would both sit at the maximum, and the kernel could
    pick the provider. Best-effort: lowering to the user manager's own value needs no privilege.
    """
    with contextlib.suppress(OSError, ValueError):
        if int(path.read_text(encoding="ascii")) > _SUPERVISOR_OOM_SCORE_ADJ:
            path.write_text(f"{_SUPERVISOR_OOM_SCORE_ADJ}\n", encoding="ascii")


def _raise_child_oom_score_adj(pid: int | None) -> None:
    """Raise the provider child's ``oom_score_adj`` so the supervisor survives an OOM in the scope.

    Best-effort and non-fatal: increasing ``oom_score_adj`` is unprivileged on Linux, while a child
    that already exited or a restricted ``/proc`` simply leaves the score unchanged.
    """
    if type(pid) is not int or pid <= 0:
        return
    adj_path = Path(f"/proc/{pid}/oom_score_adj")
    try:
        current = int(adj_path.read_text(encoding="ascii").strip())
        target = min(1000, max(current, 0) + _CHILD_OOM_SCORE_ADJ_DELTA)
        if target > current:
            adj_path.write_text(f"{target}\n", encoding="ascii")
    except (OSError, ValueError):
        return


def _worker_cap_mode(record: Mapping[str, object], mode: object) -> str | None:
    """Resolve the memory-cap mode for ``record`` (orchestrator turns carry ``record['orchestrator']``)."""
    if record.get("orchestrator") is not None:
        return "orchestrator"
    return mode if isinstance(mode, str) else None


def _verify_worker_memory_cap(record: Mapping[str, object], mode: str) -> str | None:
    """Verify the supervisor's own cgroup ``memory.max`` and ``memory.swap.max`` before starting any provider.

    Returns ``None`` when verified (or on standalone/CI fallback without a cap), or a typed
    ``worker_memory_cap_unverified: ...`` refusal string.
    """
    from lu_machinery.orchestration import dispatch_isolation

    managed = admission.is_managed_host()
    if record.get("launch_mode") != "scope":
        if managed:
            return "worker_memory_cap_unverified: worker launched without a capped cgroup scope on a managed host"
        return None
    own_cg = dispatch_isolation.own_cgroup_path()
    launch_unit = record.get("launch_unit")
    if (
        not managed
        and isinstance(launch_unit, str)
        and launch_unit
        and (own_cg is None or (own_cg.name != launch_unit and own_cg.name != f"{launch_unit}.scope"))
    ):
        # Unmanaged host/CI test double (e.g. a plain process claiming a scope unit without systemd).
        return None
    cap_mode = _worker_cap_mode(record, mode) or mode
    expected_max = record.get("worker_memory_cap_bytes")
    expected_swap = record.get("worker_memory_swap_max_bytes", 0)
    if expected_max is None:
        if not managed:
            return None
        try:
            expected_max = admission.worker_memory_cap_bytes(cap_mode)
        except (OSError, ValueError) as exc:
            return f"worker_memory_cap_unverified: {exc}"
    if type(expected_max) is not int or expected_max <= 0:
        return "worker_memory_cap_unverified: invalid expected memory.max"
    if type(expected_swap) is not int or expected_swap < 0:
        return "worker_memory_cap_unverified: invalid expected memory.swap.max"
    mismatch = dispatch_isolation.verify_cgroup_memory_cap(
        own_cg,
        expected_max_bytes=expected_max,
        expected_swap_max_bytes=expected_swap,
    )
    if mismatch is not None:
        return f"worker_memory_cap_unverified: {mismatch}"
    return None


def _read_own_cgroup_memory_stats() -> dict[str, int | None] | None:
    from lu_machinery.orchestration import dispatch_isolation

    cg_dir = dispatch_isolation.own_cgroup_path()
    if cg_dir is None:
        return None
    return dispatch_isolation.read_cgroup_memory_stats(cg_dir)


_PLACED_RUNAWAY_EXIT = 125


class _WorkerRunaway(Exception):
    def __init__(self, kills: int, tasks: int | None, limit: int):
        self.kills, self.tasks, self.limit = kills, tasks, limit

    def record_stop(self, record: dict) -> str:
        record.update(kill_reason="worker_runaway", provider_terminal_failure=False,
                      worker_runaway=dict(oom_kill_count=self.kills, tasks_current=self.tasks, limit=self.limit))
        count = self.tasks if self.tasks is not None else "unknown"
        return (f"worker_runaway: Stopped the worker after {self.kills} out-of-memory kills "
                f"(limit {self.limit}, processes and threads at stop {count}).")


def _runaway_check(baseline: int | None) -> Callable[[], None]:
    """One baseline and limit per worker, including provider continuations. Only for a dedicated cgroup."""
    from lu_machinery.orchestration import dispatch_admission, dispatch_isolation

    limit = dispatch_admission.limits_section(os.environ)["worker_oom_kill_limit"]
    next_read = 0.0

    def check() -> None:
        nonlocal next_read
        now = time.monotonic()
        if now < next_read:
            return
        next_read = now + 1
        group = dispatch_isolation.own_cgroup_path()
        if group is None:
            return
        kills = dispatch_isolation.read_cgroup_memory_stats(group)["oom_kill"]
        if kills is not None and (delta := kills - (baseline or 0)) >= limit:
            raise _WorkerRunaway(delta, dispatch_isolation.read_cgroup_current_tasks(group), limit)

    return check


def _read_own_cgroup_task_stats() -> dict[str, int | None] | None:
    from lu_machinery.orchestration import dispatch_isolation

    cg_dir = dispatch_isolation.own_cgroup_path()
    return None if cg_dir is None else dispatch_isolation.read_cgroup_task_stats(cg_dir)


def _record_tasks(record: dict, tasks: Mapping[str, int | None] | None) -> None:
    """Record how many tasks (processes and threads) the worker's cgroup held at most, and name the limit it reached.

    A worker at ``admission.worker_tasks_max`` got an error in its own command and went on, so its status stays.
    """
    if tasks is None:
        return
    record["worker_tasks"] = dict(tasks)
    if tasks["refused"]:
        record["worker_tasks_warning"] = (
            f"worker_tasks_max: the worker reached its limit of {tasks['limit']} processes and threads; "
            f"the kernel refused {tasks['refused']} new one(s)")


def _apply_oom_attribution(
    record: dict,
    status: str,
    error: str | None,
    *,
    oom_kill_delta: int,
    cap_bytes: int | None,
    peak_bytes: int | None,
    provider_failed: bool = True,
) -> tuple[str, str | None]:
    """Record cgroup memory peak and typed OOM attribution at settlement (#2960).

    If ``oom_kill`` increased and the provider itself failed, record typed ``worker_memory_cap_oom``
    with cap and peak bytes (without disturbing ``provider_terminal_failure``); if ``oom_kill``
    increased while the provider succeeded or a non-provider gate refused the run, preserve the
    existing status and error and record a warning.
    """
    if peak_bytes is not None:
        record["worker_memory_peak_bytes"] = peak_bytes
    if oom_kill_delta <= 0:
        return status, error
    cap_str = str(cap_bytes) if cap_bytes is not None else "unknown"
    peak_str = str(peak_bytes) if peak_bytes is not None else "unknown"
    record["worker_memory_oom"] = {
        "oom_kill_count": oom_kill_delta,
        "cap_bytes": cap_bytes,
        "peak_bytes": peak_bytes,
    }
    if record.get("kill_reason") == "worker_runaway":
        return status, error
    if provider_failed and status in {"failed", "crashed", "no_deliverable"}:
        record["kill_reason"] = "worker_memory_cap_oom"
        return (
            "failed",
            f"worker_memory_cap_oom: cgroup oom_kill={oom_kill_delta} cap_bytes={cap_str} peak_bytes={peak_str}",
        )
    detail = "provider succeeded" if status == "done" else f"task status {status}"
    record["worker_memory_warning"] = (
        f"worker_memory_cap_oom: cgroup oom_kill={oom_kill_delta} "
        f"cap_bytes={cap_str} peak_bytes={peak_str} ({detail})"
    )
    return status, error


def _adopt_orphans() -> bool:
    """Make this supervisor the parent of every orphaned descendant (``PR_SET_CHILD_SUBREAPER``).

    A Popen-fallback launch has no cgroup. A double-forked descendant would otherwise reparent to init or the
    user manager, out of the supervisor's process tree, and settlement could not tell it from an unrelated process.
    False when the kernel or a confinement policy refuses.
    """
    try:
        return ctypes.CDLL(None, use_errno=True).prctl(36, 1, 0, 0, 0) == 0
    except (AttributeError, OSError):
        return False


def _in_boundary(spec: TaskSpec) -> bool:
    """Whether the supervisor runs this provider inside ``write_boundary``: native read-only routes and Savant.

    Read-only AGY and Muse keep their own sandboxes. A workspace-write worker runs as the dispatching user, in
    its dispatch worktree, with its own provider login, network, ``git`` and ``gh`` (operator order
    NO-WORKER-SANDBOX-1115); the worktree, owned-path hooks, push scan, review and merge queue still apply.
    Savant runs inside in every mode: its write run edits a private copy of the published view, and the
    boundary's patch of those edits is its deliverable (#898, ``_savant_draft``).
    """
    if spec.agent == "opencode" and spec.provider == SAVANT_PROVIDER:
        return True
    return spec.mode == "read-only" and spec.agent not in {"agy", "muse"}


def _silence_watch(spec: TaskSpec, nonce: str) -> dispatch_settle.SilenceWatch:
    from lu_machinery.agent_runtime.agy_accounts import DEFAULT_AGY_ACCOUNT

    # providers.agy.build projects bound write accounts inside a separate mount namespace.
    bound_write = spec.agent == "agy" and spec.agy_account not in (None, DEFAULT_AGY_ACCOUNT)
    wrapped = spec.mode == "read-only" or _in_boundary(spec) or bound_write
    return dispatch_settle.SilenceWatch(spec.task_id, nonce, spec.agent, wrapped=wrapped)


# A typed setup refusal code is a single ASCII token (never a path, secret, or multiline message).
_SETUP_REFUSAL_CODE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}\Z")
# A provider refusal raised as a plain ValueError leads its message with its code, ``<code>: <detail>`` or the bare
# code (``providers.*.build``); admission's codes are uppercase (``UKRAINIAN_REVIEW_SEAT_REFUSED``). Only that
# snake_case token is kept: the detail can carry paths or values.
_MESSAGE_REFUSAL_CODE = re.compile(r"([a-z][a-z0-9_]{1,63}|[A-Z][A-Z0-9_]{1,63})(?:: |\Z)")


def _provider_setup_refused(exc: BaseException) -> str:
    """Format a launch or relaunch provider setup refusal, keeping a safe typed code alongside the class name."""
    name = type(exc).__name__
    code = getattr(exc, "code", None)
    if isinstance(code, str):
        token = str.__str__(code)
        if _SETUP_REFUSAL_CODE.fullmatch(token) and ".." not in token:
            return f"provider_setup_refused: {token} ({name})"
    elif code is None and isinstance(exc, ValueError) and len(exc.args) == 1 and type(exc.args[0]) is str:
        # The exact str argument, never a __str__ an exception or its argument could override.
        match = _MESSAGE_REFUSAL_CODE.match(exc.args[0])
        if match is not None and "_" in match.group(1):  # a code, never one bare word
            return f"provider_setup_refused: {match.group(1)} ({name})"
    return f"provider_setup_refused: {name}"


def _supervisor_trace_env(record: dict) -> dict[str, str]:
    """The dispatcher's environment for the supervisor, whose ``TRACEPARENT`` names this task's span.

    An inherited ``TRACEPARENT`` never passes through: the dispatcher validated it when it joined that trace, and the
    supervisor's own is this task's (TRACETEL-1128 Slice 3). A record with no trace identity gets none.
    Neither do ``PYTHONPATH``, which a dispatching write worker has for its own pytest runs (#3227), and
    ``BASH_ENV`` with its marker, which it has for its own commands (#3162).
    On a bound host the root settings are validated and canonicalized (``environment.canonical_host_roots``,
    #2067): the supervisor imports product hooks, and a genuine conflict refuses this launch.
    A placed worker's launch variables name its own run and private task view. A task it dispatches here is not that
    run, and with the new task's ID the host binding refuses the view (#3193), so on a bound host they end at this
    boundary. Without a binding the view is this process's task store too, so the supervisor keeps it.
    """
    from lu_machinery.agent_runtime.env_sanitize import without_parent_claude_login
    from lu_machinery.telemetry import emit

    env = canonical_host_roots({name: value for name, value in without_parent_claude_login(os.environ).items()
                                if name not in (emit.TRACEPARENT_ENV, "PYTHONPATH", "BASH_ENV", "LU_COMMAND_SHELL")})
    if env.get("LU_PLACED_LAUNCH") and configured_host_state_root(env) is not None:
        for name in ("LU_PLACED_LAUNCH", ownership.PLACED_WORKTREE_ENV, "LU_TASKS_DIR"):
            env.pop(name, None)
    if emit.trace_of(record) is not None:
        env[emit.TRACEPARENT_ENV] = emit.traceparent(record)
    return env


def _trace_refusal(record: dict, spec: TaskSpec) -> str | None:
    """One trace check before either launch path: the record's identity, its options copy and this supervisor's
    ``TRACEPARENT`` agree, or the task has none at all (TRACETEL-1128 Slice 3)."""
    from lu_machinery.telemetry import emit

    return emit.task_trace_refusal(record, spec.options, os.environ)


def _provider_env(spec: TaskSpec) -> dict[str, str]:
    """Mark the trusted Claude launch before build; supervise always wraps it before Popen."""
    env = child_env(spec)
    if spec.mode == "read-only" and spec.agent == "claude":
        env[write_boundary.BROKER_ENV] = write_boundary._BROKER_INSIDE
    return env


def _build_invocation(spec: TaskSpec, *, placed_boundary_key: str | None = None, **options) -> Invocation:
    env = _provider_env(spec)
    if placed_boundary_key is not None:
        env = {**env, PLACED_BOUNDARY_KEY_ENV: placed_boundary_key}
    invocation: Invocation = runtime_context.build(spec, env, **options)
    if spec.options.get("no_admin") == "True":
        # AGY's shared server and a default tmux socket can predate this process tree.
        if spec.agent == "agy":
            invocation.argv.append("--no-server")
        for name in ("DBUS_SESSION_BUS_ADDRESS", "XDG_RUNTIME_DIR", "SSH_AUTH_SOCK", "TMUX", "TMUX_PANE"):
            invocation.env.pop(name, None)
        if spec.mode == "workspace-write":
            invocation.env["TMUX_TMPDIR"] = invocation.env["TMPDIR"]
    return invocation


def _boundary_invocation(spec: TaskSpec, invocation: Invocation, task_file: Path, **options) -> Invocation:
    return replace(invocation, argv=write_boundary.launcher(spec, invocation, task_file, **options))


def _prepare_codex_scratch(spec: TaskSpec, record: dict, path: Path) -> None:
    if spec.agent == "codex" and spec.mode == "read-only":
        record["read_only_scratch"] = str(dispatch_lease(spec.task_id))
        store.replace(record, path, require_existing=True)
        create_dispatch_lease(spec.task_id, spec.worktree)


def _prepare_native_session(spec: TaskSpec) -> None:
    if spec.mode == "workspace-write" and (raw := spec.options.get("continuation")):
        from lu_machinery.dispatcher.session_continue import prepare

        prepare(raw, spec.worktree, None)


def _admit_invocation(spec: TaskSpec, invocation: Invocation, record: dict) -> Invocation:
    admitted: Invocation
    if spec.agent == "claude" and spec.mode == "workspace-write" and spec.claude_account not in CLAUDE_API_KEY_ACCOUNT_LABELS:
        admitted = admission.claude_launch(spec, invocation, writer=True)
    else:
        admitted = admission.claude_launch(spec, invocation)
    if spec.agent == "claude" and spec.claude_account not in (None, DEFAULT_CLAUDE_ACCOUNT):
        from lu_machinery.agent_runtime.attempt_boundary import claude_account_auth_receipt

        record["claude_account_auth"] = claude_account_auth_receipt(
            spec.claude_account, source=record.get("claude_account_source")
        )
    return admitted


NOT_COLLECTED = "not-collected.json"


def _files_below(folder: Path) -> set[tuple[str, int, int]]:
    """The files in ``folder``, each with what changes when somebody writes it. A file that goes meanwhile is no file."""
    found: set[tuple[str, int, int]] = set()
    for path in folder.rglob("*"):
        with contextlib.suppress(OSError):
            if not path.is_dir():
                found.add((str(path.relative_to(folder)), path.lstat().st_ino, path.lstat().st_mtime_ns))
    return found


def _list_left_files(task_fd: int, folder: str, left: list[str]) -> None:
    """Write the list into the launch's artifact folder, whatever the worker made of it. No link is followed."""
    with contextlib.suppress(FileExistsError):
        os.mkdir(folder, 0o700, dir_fd=task_fd)
    fd = open_directory_component(task_fd, folder)
    try:
        os.fchmod(fd, 0o700)  # owner only. nosemgrep: python.lang.security.audit.insecure-file-permissions
        with contextlib.suppress(FileNotFoundError):  # the worker's own entry of that name stays, under another one
            os.rename(NOT_COLLECTED, f"{NOT_COLLECTED}.{uuid.uuid4().hex}", src_dir_fd=fd, dst_dir_fd=fd)
        with os.fdopen(safe_open_below(fd, NOT_COLLECTED, os.O_WRONLY | os.O_CREAT | os.O_EXCL), "w") as stream:
            json.dump({"count": len(left), "files": left[:200]}, stream)
    finally:
        os.close(fd)


@contextlib.contextmanager
def _collected_artifacts(record: dict, own: Path, peer_state: Path) -> Iterator[None]:
    """While a placed writer runs, the host store's artifact folder of this task is a link to ``own``, which main collects.

    Under a host binding ``tasks_dir()`` names the host's store also inside a launch, so a worker can write there. A real
    folder or a foreign link of that name stays: the record says so, and ``own`` gets a list of the files left there."""
    # The ID is one plain name, or ``record_path`` refuses it.
    shared = store.record_path(record["task_id"]).with_suffix(".artifacts")
    launch_link = rf"{re.escape(str(peer_state))}/runs/[0-9a-f]{{24}}/launches/[1-9][0-9]*/out/\.task/{re.escape(own.name)}"
    before: set[tuple[str, int, int]] = set()
    task_fd = os.open(own.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)  # before the worker can move it
    try:
        try:
            own.mkdir(mode=0o700, exist_ok=True)
            shared.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            if shared.is_symlink() and re.fullmatch(launch_link, os.readlink(shared)):
                shared.unlink()  # a launch that crashed left it
            shared.symlink_to(own)
        except OSError as exc:
            record["artifacts_not_linked"] = type(exc).__name__
            before = _files_below(shared)
        yield
    finally:
        try:
            if shared.is_symlink() and os.readlink(shared) == str(own):
                shared.unlink()
            elif left := sorted({name for name, *_ in _files_below(shared) - before}):
                _list_left_files(task_fd, own.name, left)
        except (OSError, ComponentOpenError) as exc:  # never at the cost of a finished answer
            print(f"placement: artifact_link_unsettled: {type(exc).__name__}", file=sys.stderr)
        finally:
            os.close(task_fd)


def run_placed_provider(*, task_id: str, run_nonce: str, launch_number: int, worktree: Path, run_dir: Path,
                        peer_state: Path, blobs: Mapping[str, bytes],
                        no_admin: bool = False,
                        put_quota_bytes: int = placement.PlacementSettings.upload_budget_bytes) -> int:
    """Peer unit entry point. Build the provider launch from the verified upload."""
    from lu_machinery.dispatcher import checks, hands_serve, output_schema

    request = placement.validate_request(blobs, task_id, run_nonce, put_quota_bytes=put_quota_bytes)
    if request.get("no_admin") and not no_admin:
        raise dispatch_isolation.NoAdminRefused("Cannot start the worker without the required sudo protection.")
    needs_sources = agy_sandbox.placed_sources_required(request["agent"], request["options"], prompt=blobs["prompt"])
    # A queued launch can outlive its hello. Never start the provider on a stale capability.
    if needs_sources and not hands_serve.sources_available():
        raise placement.PlacementError("placement_sources_unavailable")
    if (not run_dir.is_absolute() or run_dir.is_symlink() or not run_dir.is_dir()
            or not run_dir.is_relative_to(peer_state) or run_dir.is_relative_to(worktree)):
        raise placement.PlacementError("placement_run_directory_invalid")
    os.umask(0o077)
    os.environ[ownership.TASK_ID_ENV] = task_id
    # The peer's host binding and task store still belong to that host. Keep launch data out of both the
    # host's task records and the public result seal.
    state_dir = run_dir / ".task"
    state_dir.mkdir(mode=0o700)
    os.environ["LU_RUNTIME_TMP_BASE_ROOT"] = str(state_dir)
    if staged := request.pop("staged_inputs", []):
        root = state_dir / f"{task_id}.inputs"
        root.mkdir(mode=0o700)
        for entry in staged:
            destination = root / entry["path"]
            destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            agy_sandbox._write_private(destination, blobs[f"staged-input-{entry['index']}"], mode=0o400)
    options = request.pop("options")
    if no_admin:
        options["no_admin"] = "True"
    if needs_sources and request["mode"] == "read-only":
        _placed_sources_product()
    github_networks = tuple(options.pop("placement_github_networks").split())
    if request["agent"] == "agy":
        from lu_machinery.agent_runtime import agy_accounts

        if any(os.environ.get(key) for key in agy_accounts.AMBIENT_AUTH_ENV):
            raise placement.PlacementError("agy_account_ambient_conflict")
        if request["agy_account"] == agy_accounts.DEFAULT_AGY_ACCOUNT and agy_accounts.default_state_projected():
            raise placement.PlacementError("agy_account_projected_state")
        # Reconstruct the ordinary AGY input records using only launch-private peer paths.
        inputs = []
        for index, item in enumerate(request.pop("agy_inputs")):
            name = f"agy-input-{index}"
            agy_sandbox._write_private(state_dir / name, blobs[name])
            inputs.append({**item, "path": str(state_dir / name), "index": index})
        if inputs:
            options["inputs"] = json.dumps(inputs)
    if "output-schema" in blobs:
        schema = blobs["output-schema"]
        if options.get("require_review_verdict") == "True":
            binding = output_schema.bind_review_schema(None, worktree)
            if store.digest(schema) != binding["output_schema_sha256"]:
                raise placement.PlacementError("placement_output_schema_changed")
            options.update(binding)
        else:
            schema_path = state_dir / "output-schema.json"
            schema_path.write_bytes(schema)
            options.update(output_schema_path=str(schema_path), output_schema_sha256=store.digest(schema))
        output_schema.load(options)
    prompt = blobs["prompt"]
    checks.check_model_admission(request["agent"], request["model"], request["mode"], {
        **options, "effort": request["effort"], "provider": request["provider"],
    }, prompt)
    path = state_dir / "task.json"
    record = {**request, "options": options, "schema_version": 2, "status": "running",
              "parent_task_id": request["recipient"], "prompt_file": str(path.with_suffix(".prompt")),
              "result_file": str(state_dir / "final"), "worktree_path": str(worktree), "started_at": store.now()}
    # Version 1 carries deadlines only at the top level. Providers read string options, as on main.
    spec = _spec(record, {name: str(record[name]) for name in placement.PLACED_DEADLINES})
    for name in placement.PLACED_DEADLINES:
        if spec.options.get(name) != str(record[name]):
            raise placement.PlacementError(f"placement_provider_{name}_mismatch")
    hard_timeout, silence_timeout, initial_response_timeout = deadlines(spec.options)
    placement._write_json(path, record, root=run_dir, exclusive=True)
    with spec.prompt_file.open("xb") as stream:
        stream.write(prompt)
    # A write run is launched as main launches a write worker (no boundary, NO-WORKER-SANDBOX-1115), in the run's
    # checkout of the start head, and publishes its own branch and pull request; its commits on that head also leave
    # as a bundle, which main lands only when the worker did not publish them (``_land_placed_commits``).
    start = _placed_write_start(worktree, requires_sources=needs_sources) if spec.mode != "read-only" else None
    if refusal := _push_gate_refusal(spec):
        raise placement.PlacementError(refusal)
    if needs_sources:
        _require_placed_sources(spec)
    launch_env: Mapping[str, str] | None = None
    placed_key = f"{placement.run_hash(task_id, run_nonce)}-{launch_number}"
    boundary_launched = False
    try:
        if start is not None:
            prior_scratch: dict | None = None
            if launch_number > 1:
                prior_task = run_dir.parent.parent / str(launch_number - 1) / "out" / ".task" / "task.json"
                with contextlib.suppress(OSError, ValueError, placement.PlacementError):
                    prior_doc = placement._read_json(prior_task)
                    cand = prior_doc.get("task_scratch")
                    if (
                        isinstance(cand, dict)
                        and cand.get("path") == str(scratch.environment.task_scratch_path(spec.task_id))
                        and type(cand.get("dev")) is int
                        and type(cand.get("ino")) is int
                    ):
                        info = os.lstat(cand["path"])
                        if (
                            stat.S_ISDIR(info.st_mode)
                            and (info.st_dev, info.st_ino) == (cand["dev"], cand["ino"])
                            and info.st_uid == os.geteuid()
                            and stat.S_IMODE(info.st_mode) == 0o700  # not-a-parameter: private owner-only mode set by scratch.create
                        ):
                            prior_scratch = cand
            if prior_scratch is not None:
                record["task_scratch"] = prior_scratch
            else:
                scratch.start(record, spec.task_id)  # the provider's TMPDIR, before any provider CLI runs with it
            # Persist task_scratch before launching the provider so even SIGKILL/OOM leaves its identity for settlement.
            placement._write_json(path, record, root=run_dir)
        if launch_number == 1:  # A Claude login retry keeps this checkout and its already seeded transcript.
            _prepare_native_session(spec)
        invocation = _admit_invocation(
            spec,
            _build_invocation(spec, placed_tasks=state_dir, placed_boundary_key=placed_key if start is None else None),
            record,
        )
        launch_env = dict(invocation.env)
        if start is None:
            if refusal := providers.read_only_refusal(spec.agent, invocation.env):
                raise placement.PlacementError("placement_provider_boundary_refused", refusal)
            if spec.agent == "codex":
                record["read_only_scratch"] = str(create_dispatch_lease(spec.task_id, spec.worktree))
            invocation = _boundary_invocation(spec, invocation, path, placement_launch=launch_number,
                                              placement_networks=github_networks, placement_state=peer_state,
                                              placed_key=placed_key)
        else:
            invocation = _placed_write_invocation(invocation, worktree)
        invocation.env.update(LU_TASKS_DIR=str(state_dir),
                              LU_PLACED_LAUNCH=f"{task_id}:{placement.run_hash(task_id, run_nonce)}:{launch_number}")
        stdout_path = run_dir / "stdout"
        initial = _read_own_cgroup_memory_stats()
        runaway_check = _runaway_check(initial["oom_kill"] if initial else None)
        with (tempfile.TemporaryFile(dir=ensure_scratch_root()) as stdin, stdout_path.open("xb") as out,
              (run_dir / "stderr").open("xb") as err,
              _collected_artifacts(record, state_dir / f"{task_id}.artifacts", peer_state)
              if start is not None and configured_host_state_root() is not None else contextlib.nullcontext()):
            stdin.write(invocation.stdin or b"")
            stdin.seek(0)
            child = subprocess.Popen(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                invocation.argv, stdin=stdin, stdout=out, stderr=err, cwd=worktree, env=invocation.env,
                start_new_session=True,
            )
            boundary_launched = start is None
            _raise_child_oom_score_adj(getattr(child, "pid", None))
            observer = getattr(providers.load(spec.agent), "terminal_result_observer", None)
            silence = _silence_watch(spec, run_nonce)

            def output(at: str) -> None:
                record["last_output_at"] = at
                record.pop("silent_checked_at", None)

            def save(_at: str) -> None:
                with contextlib.suppress(OSError, ValueError):
                    store.replace(record, path, require_existing=True)

            report = store.output_reporter(save)

            def checkpoint() -> None:
                runaway_check()
                report(record.get("last_output_at"))

            def sample() -> None:
                now = datetime.now(UTC)
                if silence.due(child.pid, record.get("last_output_at"), now):
                    record["silent_checked_at"] = now.isoformat()
                elif not record.pop("silent_checked_at", None):
                    return
                save(record["last_output_at"])

            try:
                lingered = communicate(child, invocation, stdout_path, hard_timeout, silence_timeout, initial_response_timeout,
                                       activity=activity_observer(spec, invocation), checkpoint=checkpoint,
                                       on_output=output, on_context_check=sample,
                                       terminal_result=observer(stdout_path) if observer else None,
                                       on_stopped_command=partial(_record_stopped_command, record, path))
                if lingered:
                    _end_lingering(child, spec)
                assert child.returncode is not None  # communicate or _end_lingering collected the exit status
                _mark_provider_ended(record, path)
                status = 0 if lingered else child.returncode
                if status == _PLACED_RUNAWAY_EXIT:
                    # Preserve a provider's own exit code but never accept its last line as our stop report.
                    err.write(b"\n\n")
                if start is None and status == 0:
                    try:
                        placement.export_artifacts(state_dir / f"{task_id}.artifacts", run_dir)
                    except placement.PlacementError:
                        # Never throw away a finished read-only answer because its artifact tree is invalid (#3494):
                        # leave out/ clean so main settles the answer, then collect_artifacts records the refusal
                        # and keeps trash/<run> on the peer.
                        for blob in run_dir.glob("artifact-*"):
                            blob.unlink(missing_ok=True)
                return status
            except _WorkerRunaway as exc:
                # Stop the sandbox, leaving its launcher alive to finish the boundary receipt.
                _end_lingering(child, spec)
                # The peer owns the limit. Send the trip sample through the existing sealed launch.
                err.write(f"\nworker_runaway {exc.kills} {exc.tasks} {exc.limit}\n".encode("ascii"))
                return _PLACED_RUNAWAY_EXIT
            except DeadlineExpired:
                child.terminate()
                return 124
            finally:
                if child.returncode is None:
                    _end_lingering(child, spec)
    finally:
        _mark_provider_ended(record, path)
        retain_sources = spec.mode == "read-only" and providers.is_ukrainian_content_task(spec.options)
        if retain_sources and spec.agent == "agy":
            # Retain matching Sources bodies in the provider stream before the peer seals it.
            agy_sandbox.apply_tool_results(run_dir / "stdout", spec.final_file, task_id, placed=True)
        if retain_sources and spec.agent == "claude":
            capture = write_boundary.sources_capture_path(state_dir, task_id, run_nonce)
            if capture.is_file():
                os.replace(capture, run_dir / placement.SOURCES_BLOB)
        for source, name in ((write_boundary.receipt_file(path), placement.RECEIPT_BLOB),
                             (state_dir / placement.DELIVERY_BLOB, placement.DELIVERY_BLOB),
                             (spec.final_file, "final")):
            if source.is_file():
                os.replace(source, run_dir / name)
        if start is not None and spec.agent in session_retention.SUPPORTED_PROVIDERS:
            with contextlib.suppress(OSError, ValueError):
                placed_session = session_retention.inspect_native_session(
                    spec.agent,
                    account=_session_account(record),
                    env=launch_env,
                    stdout_path=run_dir / "stdout",
                    log_file=spec.final_file.with_suffix(".log") if spec.agent == "agy" else None,
                    worktree=worktree,
                    server=str(record.get("server") or "peer"),
                )
                if placed_session.get("status") == "available":
                    agy_sandbox._write_private(
                        run_dir / placement.SESSION_BLOB,
                        json.dumps(placed_session, sort_keys=True).encode("utf-8"),
                    )
        if record.get("read_only_scratch"):
            _discard_read_only_scratch(record)
        if start is None and boundary_launched:
            write_boundary.discard_placed(placed_key)
        if start is not None:
            _finish_placed_write(record, worktree, start, run_dir)


def _mark_provider_ended(record: dict, path: Path) -> None:
    """Mark the peer's own record as settling: as on main, no input reaches a run whose provider has ended."""
    if "settling_at" not in record:
        record["settling_at"] = store.now()
        try:
            store.replace(record, path, require_existing=True)
        except (OSError, ValueError):  # the old record still says running: without one, no input is accepted either
            with contextlib.suppress(OSError):
                path.unlink()


def _require_placed_sources(spec: TaskSpec) -> None:
    """Only prove the fixed relay origin. A different writer transport cannot inherit its proof."""
    from lu_machinery.agent_runtime.sources_read_only import sources_tool_sets
    from lu_machinery.ops import verify_run

    try:
        readers, _ = sources_tool_sets()
        if spec.mode == "workspace-write":
            url = verify_run.DEFAULT_SOURCES + "/mcp"
            if spec.agent == "agy":
                # AGY reads its own ambient file, unlike the product-bound Claude and Codex writers.
                home = Path(_provider_env(spec).get("HOME", str(Path.home())))
                config = home / ".gemini/config/mcp_config.json"
                if config.stat().st_size > providers._SOURCES_CONFIG_MAX_BYTES:
                    raise ValueError
                entry = json_depth.loads(config.read_bytes(), max_depth=512)["mcpServers"]["sources"]
                if (not isinstance(entry, dict) or entry.get("disabled") or entry.get("headers")
                        or "command" in entry or [entry[k] for k in ("serverUrl", "url") if k in entry] != [url]):
                    raise ValueError
            else:
                server = providers.load_product_sources_server(spec.agent)
                if server is None or server.url != url or server.headers:
                    raise ValueError
    except (OSError, KeyError, TypeError, SyntaxError, ValueError, RecursionError, StopIteration):
        raise placement.PlacementError("placement_sources_binding_invalid") from None
    if failure := agy_sandbox.placed_sources_probe(frozenset(readers)):
        raise placement.PlacementError(f"placement_sources_{failure}")


def _placed_sources_product() -> None:
    """Take audited tool declarations from the bound product, keeping the state-only sandbox binding."""
    binding_path = os.environ.get(write_boundary.PLACEMENT_HOST_CONTEXT_ENV)
    if not binding_path:
        raise placement.PlacementError("placement_sources_binding_invalid")
    env = {**os.environ, host_context.CONTEXT_ENV: binding_path}
    env.pop(PRODUCT_ROOT_ENV, None)  # hands_serve selected the task's clone, which cannot set relay policy
    try:
        context = host_context.load_host_context(role="state", env=env)
    except host_context.HostContextError:
        raise placement.PlacementError("placement_sources_binding_invalid") from None
    if not isinstance(context, host_context.HostContext):
        raise placement.PlacementError("placement_sources_binding_invalid")
    os.environ[PRODUCT_ROOT_ENV] = host_context.hook_environment(context)[PRODUCT_ROOT_ENV]


def _placed_write_invocation(invocation: Invocation, worktree: Path) -> Invocation:
    """A placed write worker's environment for publishing from the peer, or a refusal before its provider starts.

    Its pushes must pass the pre-push privacy scan: the first ``git`` on its ``PATH`` is the agent git shim, which
    pins that scan (``lu_machinery/agent_runtime/shims/git``). Its Fleet Comms commands and its owned-path hook
    reach main through the relay named by the unit's ``LU_FLEET_COMMS_RELAY``; ``LU_PLACED_WORKTREE`` binds the
    hook to this checkout.
    """
    from lu_machinery.fleet_comms import peer_relay

    found = shutil.which("git", path=invocation.env.get("PATH", os.defpath))
    shim = Path(found).resolve() if found else None
    if shim is None or shim.parts[-3:] != ("agent_runtime", "shims", "git"):
        raise placement.PlacementError("placement_write_push_guard_missing")
    alias = os.environ.get(peer_relay.RELAY_ENV, "").strip()
    if not alias:
        raise placement.PlacementError("placement_write_relay_missing")
    return replace(invocation, env={**invocation.env, peer_relay.RELAY_ENV: alias,
                                    ownership.PLACED_WORKTREE_ENV: str(worktree)})


def _push_gate_refusal(spec: TaskSpec) -> str | None:
    """What the run's own checkout lacks of the push gate its dispatch was admitted with (#2883).

    Admission chose the server before this checkout existed. Only here is the hook that Git will run known for certain.
    """
    declared = spec.options.get("push_gate")
    return git.push_gate_refusal(spec.worktree, json_depth.loads(declared, max_depth=1)) if declared else None


def _placed_write_start(worktree: Path, *, requires_sources: bool = False) -> str:
    """A placed write run's start head. Its checkout gets the product's agent extensions (hooks, settings, rules)
    as main's write worktree does (``git.create_worktree``), so the worker never runs without the product's guards.

    A write worker runs, as on main, under the host's full binding: ``hands_serve.exec`` projects the read-only
    boundary's state-only binding and names the task's clone as the product, and both are undone here. The full
    binding's own product stays the product, as on main: the hook interpreter and the agent deployment need that
    binding, and the provider takes its Sources configuration from that product.
    """
    try:
        source = os.environ.get(write_boundary.PLACEMENT_HOST_CONTEXT_ENV)
        if source and os.path.lexists(source):
            os.environ[host_context.CONTEXT_ENV] = source
            os.environ.pop(PRODUCT_ROOT_ENV, None)  # the task clone would disagree with the binding's product
            context = host_context.load_host_context(role="state")
            if not isinstance(context, host_context.HostContext):
                raise ValueError("placement_write_binding_partial: the host binding names no product")
            # The installed runtime has no implicit product: name the binding's own, as the host's environment does.
            os.environ[PRODUCT_ROOT_ENV] = host_context.hook_environment(context)[PRODUCT_ROOT_ENV]
        elif requires_sources:
            raise ValueError("placement_sources_binding_invalid: a task clone cannot supply trusted Sources policy")
        else:  # the host has no binding, so hands_serve projected none: its product stays the task clone
            os.environ.pop(host_context.CONTEXT_ENV, None)
        start = git._verification_git(worktree, "rev-parse", "--verify", "HEAD^{commit}")
        git.deploy_agent_extensions(worktree, start)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        # Only a typed reason token (``agent_deploy_failed``) is kept: the message can carry paths.
        match = _MESSAGE_REFUSAL_CODE.match(exc.args[0]) if isinstance(exc, ValueError) and exc.args and type(
            exc.args[0]) is str else None
        reason = match.group(1) if match is not None and "_" in match.group(1) else type(exc).__name__
        raise placement.PlacementError(f"placement_write_checkout_refused:{reason}") from None
    return start


def _finish_placed_write(record: dict, worktree: Path, start: str, run_dir: Path) -> None:
    """After the provider's process group has ended (``communicate``, ``_end_lingering``): seal its commits for main.

    The task scratch stays until the peer unit is proven quiet and main has taken over declared artifacts (#3198).
    """
    if "orchestrator" in record:
        # Main checks its own tree separately. Never let a peer turn export a product change.
        if (git._verification_git(worktree, "rev-parse", "--verify", "HEAD^{commit}") != start
                or git._verification_git(worktree, "status", "--porcelain", "--untracked-files=all")):
            raise placement.PlacementError("orchestrator_product_write")
    else:
        _bundle_placed_commits(worktree, start, run_dir / placement.COMMITS_BLOB)


def _bundle_placed_commits(worktree: Path, start: str, bundle: Path) -> None:
    """Bundle a placed write run's commits on its start head, the deliverable main lands. No commit, no bundle.

    Uncommitted files are never bundled into the landing ``commits`` blob (so leftover/oversized/unreadable files
    can never jeopardize a successful run's deliverable); non-done runs recover uncommitted files on demand through
    ``hands_serve._exported_recovery`` before peer release (#3492).
    """
    try:
        if git._verification_git(worktree, "status", "--porcelain", "--untracked-files=all"):
            print("placement: the write run left uncommitted changes; only its commits are delivered", file=sys.stderr)
        if git._verification_git(worktree, "rev-parse", "--verify", "HEAD^{commit}") != start:
            git._verification_git(worktree, "bundle", "create", "--quiet", str(bundle), "HEAD", f"^{start}",
                                  timeout=git.VERIFICATION_FETCH_TIMEOUT)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        bundle.unlink(missing_ok=True)
        print(f"placement: commits_bundle_failed: {type(exc).__name__}", file=sys.stderr)


def _merged_without_commits(record: dict) -> bool:
    """Whether merged pull requests carry the work of a placed run that has no commit of its own left to land."""
    return git.merged_delivery(dict(record, head_sha=record["worktree_start_sha"], commits_ahead=0)) is not None


def _open_scoped_without_commits(record: dict) -> bool:
    """Whether explicit open ``--pr-scope`` pull requests carry a placed run's published commits (#3167)."""
    return git.open_scoped_pr_delivery(
        dict(record, head_sha=record["worktree_start_sha"], commits_ahead=0, worktree_dirty_on_exit=False)
    ) is not None


def _bundle_head(tree: Path, bundle: Path) -> str | None:
    """Return the exact ``HEAD`` commit SHA advertised by a placed bundle, or None."""
    try:
        listing = git._verification_git(tree, "bundle", "list-heads", str(bundle))
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    for raw_line in listing.splitlines():
        parts = raw_line.split()
        if len(parts) == 2 and parts[1] == "HEAD":
            return parts[0]
    return None


def _tip_on_upstream(record: dict, tree: Path, tip: str) -> bool:
    """Whether ``tip`` is already an ancestor of the remote default branch."""
    remote = record["worktree_remote_url"]
    try:
        _, upstream = git.remote_default(record)
        git._verification_git(tree, "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--", remote, upstream,
                              credential_remote=remote, timeout=git.VERIFICATION_FETCH_TIMEOUT)
        git._verification_git(tree, "merge-base", "--is-ancestor", tip, upstream)
    except (OSError, ValueError, IndexError, TaskScratchError, subprocess.SubprocessError):
        return False
    return True


def _merged_and_moved_on(record: dict, tree: Path, bundle: Path) -> bool:
    """Whether a placed run's tip is already on the default branch and merged pull requests carry its work.

    A worker that merged its pull requests and moved to new main has nothing left to land, and no pull request has
    that tip as its head. Settlement then reads the merged delivery itself, owned paths included.
    """
    tip = _bundle_head(tree, bundle)
    if not tip or not _tip_on_upstream(record, tree, tip):
        return False  # own commits, or no proof that there are none: the refusal stands
    return _merged_without_commits(record)


def _tip_merged(record: dict, tree: Path, bundle: Path) -> tuple[bool, str | None]:
    """Return ``(merged, tip_for_settlement)`` when a merged pull request of the run covers the bundle's ``HEAD``.

    When the tip is already on the remote default branch (e.g. a ``--branch`` takeover that moved to its squash
    commit or a later main commit), decide with ``_merged_without_commits`` so settlement resolves the merged PR
    directly without setting ``placement_merged_tip`` (#3505 F8). Otherwise pass ``commits_ahead=1`` so
    commit-PR association finds squash-merged PRs on renamed or follow-up branches while ``merged_delivery``
    still enforces task attribution and exact coverage.
    """
    tip = _bundle_head(tree, bundle)
    if not tip or tip == record.get("worktree_start_sha"):
        return False, None
    if _tip_on_upstream(record, tree, tip):
        return _merged_without_commits(record), None
    if git.merged_delivery(dict(record, head_sha=tip, commits_ahead=1), covered=True) is not None:
        return True, tip
    return False, None


def _land_placed_commits(run: placement.PlacementRun, n: int, spec: TaskSpec, record: dict, *,
                         allow_push: bool = True) -> str | None:
    """Land a successful placed write run's commits on the task branch; a refusal code, or None.

    Main fetches the sealed bundle into the task's own worktree. It pushes the branch only when the worker did not
    publish the tip itself (``git.land_placed_commits``). Settlement then checks the branch, or the merged pull
    request, as it checks every write worker's.
    """
    bundle = run.imported_output(n, placement.COMMITS_BLOB)
    if bundle is None:
        return "placement_commits_missing"
    try:
        # Closes grant admission and reads the exact run's grants under the task lock, so a path granted while the
        # run worked is owned here as settlement will own it.
        store.begin_settlement(record)
    except store.TaskRecordError as exc:
        return exc.code

    def outside(paths: list[str]) -> str | None:
        record["audit_committed"] = [path for path in paths if path]
        try:
            owned = ownership.effective_scope(record)
        except (ValueError, TypeError):
            cause: str | None = "owned_paths_unreadable"
        else:
            cause = _outside_cause(paths, owned) if owned else None
        if cause is not None:
            record["placement_landing_refusal"] = cause
        return cause

    with tempfile.NamedTemporaryFile(dir=ensure_scratch_root(), suffix=".bundle") as stream:
        stream.write(bundle)
        stream.flush()
        try:
            record["placement_landed_commit"] = git.land_placed_commits(record, spec.worktree, Path(stream.name),
                                                                         outside, allow_push=allow_push)
            if record.get("placement_followup") or record.get("placement_open_stack"):
                # Recovery needs the branch or stack proof even if we die as the sidecar commits.
                store.replace(record, require_existing=True)
        except git.PlacedLandingRefused as exc:
            if exc.code in (
                "placement_landing_refused:publication_unverifiable",
                "placement_landing_refused:paths_unverifiable",
                "placement_landing_refused:not_descendant",
            ):
                if (
                    exc.code != "placement_landing_refused:not_descendant"
                    and _merged_and_moved_on(record, spec.worktree, Path(stream.name))
                ):
                    return None
                merged_ok, merged_tip = _tip_merged(record, spec.worktree, Path(stream.name))
                if merged_ok:
                    if merged_tip is not None:
                        record["placement_merged_tip"] = merged_tip
                    return None  # settlement reads the merged delivery itself, owned paths included
            if exc.pushed is not None:
                record["placement_landing_unconfirmed"] = exc.pushed  # the ref and tip a push may have published
            return exc.code
    return None


def _placed_server(record: Mapping) -> str | None:
    value = record.get("placement")
    server = value.get("server") if isinstance(value, dict) else None
    return server if isinstance(server, str) and server != placement.MAIN else None


def _peer_only_reader(record: Mapping) -> bool:
    """Older placed readers name a real tree. Its presence in the record decides settlement, even if lost."""
    return (record.get("mode") == "read-only" and _placed_server(record) is not None
            and "worktree_path" not in record and "cwd" not in record)


def _reader_head_matches(record: dict, evidence: object) -> bool:
    """Bind the prepare request and the durable peer receipt to the admitted review, including on recovery."""
    from lu_machinery.common.commit_id import is_commit_id

    request = record.get("placement_prepare")
    head = record.get("worktree_start_sha")
    return (is_commit_id(head) and record.get("worktree_base_sha") == record.get("pinned_head", head) == head
            and isinstance(request, dict) and isinstance(evidence, dict)
            and request.get("head") == evidence.get("head") == head
            and is_commit_id(request.get("base")) and request["base"] == evidence.get("base"))


def _open_placed_run(path: Path, record: Mapping) -> placement.PlacementRun:
    state_path = placement.PlacementRun.record_path(placement.state_directory(path.parent),
                                                    record["task_id"], record["run_nonce"])
    if not state_path.exists():
        raise FileNotFoundError(state_path)
    config = placement.PlacementConfiguration.load(record.get("placement_settings_file"))
    return placement.PlacementRun(state_path, config.hands(record["placement"]["server"]), config.settings,
                                  result_root=path.parent)


def _verified_sources_count(boundary: dict) -> int | None:
    evidence = boundary.get("sources")
    count = evidence.get("completed") if isinstance(evidence, dict) else None
    return count if type(count) is int and count >= 0 else None


def _session_account(record: Mapping) -> str | None:
    agent = record.get("agent")
    if agent == "agy":
        return str(record.get("agy_account") or "a")
    if agent == "codex":
        return str(record.get("codex_account") or "sub")
    if agent == "claude":
        return str(record.get("claude_account") or "a")
    return None


def _read_receipt_session(receipt_path: Path) -> dict | None:
    with contextlib.suppress(OSError, ValueError):
        loaded = json_depth.loads(receipt_path.read_text(encoding="utf-8"), max_depth=json_depth.MAX_DEPTH_CEILING)
        if isinstance(loaded, dict):
            return session_retention.validate_session_record(loaded.get("session"))
    return None


def _finalize_local_session(
    record: dict,
    spec: object,
    path: Path,
    *,
    stdout_path: Path,
    invocation_env: Mapping[str, str] | None,
    start_refusal: StartRefusal | None,
    review_attempt_session_id: str | None = None,
) -> dict | None:
    """Record session metadata for every ended local AGY, Codex or Claude task (available or missing)."""
    raw_agent = getattr(spec, "agent", None)
    agent = raw_agent if isinstance(raw_agent, str) else record.get("agent")
    if not isinstance(agent, str) or agent not in session_retention.SUPPORTED_PROVIDERS:
        return None
    raw_mode = getattr(spec, "mode", None)
    mode = raw_mode if isinstance(raw_mode, str) else record.get("mode")
    raw_task_id = getattr(spec, "task_id", None)
    task_id = raw_task_id if isinstance(raw_task_id, str) else record.get("task_id")
    raw_final = getattr(spec, "final_file", None)
    if isinstance(raw_final, Path):
        final_file: Path | None = raw_final
    elif isinstance(record.get("result_file"), str):
        final_file = Path(record["result_file"])
    else:
        final_file = None
    worktree = getattr(spec, "worktree", None)
    if not isinstance(worktree, Path):
        worktree = Path(record["worktree_path"]) if isinstance(record.get("worktree_path"), str) else None
    account = _session_account(record)
    run_nonce = record.get("run_nonce") if isinstance(record.get("run_nonce"), str) else None
    if start_refusal is not None:
        return session_retention.missing_session(
            agent, server="main", account=account, reason=f"never_started:{start_refusal}",
        )
    if record.get("review_attempt"):
        validated = session_retention.validate_session_record(record.get("session"))
        if validated is not None:
            return {**validated, "server": "main", "account": account}
        return session_retention.missing_session(
            agent, server="main", account=account, session_id=review_attempt_session_id,
            reason="bound_review_attempt_no_session",
        )
    if agent == "agy" and mode == "read-only":
        agy_receipt_fn = getattr(agy_sandbox, "receipt_file", None)
        exported = (
            _read_receipt_session(agy_receipt_fn(final_file))
            if callable(agy_receipt_fn) and final_file is not None else None
        )
        if exported is None and isinstance(task_id, str):
            # Launcher may have been killed before cleanup exported the session; export before discard.
            agy_scratch_fn = getattr(agy_sandbox, "scratch", None)
            base = agy_scratch_fn(task_id) if callable(agy_scratch_fn) else None
            if isinstance(base, Path) and base.is_dir() and not base.is_symlink():
                app = base / "runtime" / "home" / ".gemini" / "antigravity-cli"
                exported = session_retention.export_agy_session(
                    app, task_id=task_id, run_nonce=run_nonce, account=account,
                    server="main", log_file=base / "runtime" / "logs" / "agy.log",
                    stdout_path=stdout_path, trusted_root=base,
                )
        if exported is not None:
            return {**exported, "server": "main", "account": account}
        return session_retention.missing_session(
            "agy", server="main", account=account,
            session_id=session_retention.extract_agy_session_id(stdout_path=stdout_path),
            reason="sandbox_session_not_exported",
        )
    in_boundary = (
        _in_boundary(spec) if isinstance(spec, TaskSpec)
        else (mode == "read-only" and agent not in {"agy", "muse"})
    )
    if in_boundary:
        wb_receipt_fn = getattr(write_boundary, "receipt_file", None)
        exported = _read_receipt_session(wb_receipt_fn(path)) if callable(wb_receipt_fn) else None
        if exported is None and isinstance(task_id, str):
            wb_scratch_fn = getattr(write_boundary, "scratch", None)
            base = wb_scratch_fn(task_id) if callable(wb_scratch_fn) else None
            if isinstance(base, Path) and base.is_dir() and not base.is_symlink():
                if agent == "codex":
                    codex_home_dir = getattr(write_boundary, "_CODEX_HOME", "codex-home")
                    exported = session_retention.export_codex_session(
                        base / codex_home_dir, task_id=task_id, run_nonce=run_nonce,
                        account=account, server="main", stdout_path=stdout_path, trusted_root=base,
                    )
                elif agent == "claude":
                    exported = session_retention.export_claude_session(
                        base / "claude-login", task_id=task_id, run_nonce=run_nonce,
                        account=account, server="main", stdout_path=stdout_path, trusted_root=base,
                    )
        if exported is not None:
            return {**exported, "server": "main", "account": account}
        extracted = (session_retention.extract_codex_session_id(stdout_path) if agent == "codex"
                     else session_retention.extract_claude_session_id(stdout_path))
        return session_retention.missing_session(
            agent, server="main", account=account, session_id=extracted,
            reason="sandbox_session_not_exported",
        )
    return session_retention.inspect_native_session(
        agent,
        account=account,
        env=invocation_env,
        stdout_path=stdout_path,
        log_file=final_file.with_suffix(".log") if agent == "agy" and final_file is not None else None,
        worktree=worktree,
        server="main",
    )


def _project_placement(record: dict, outcome: dict) -> None:
    record.update(status=outcome["status"], error=outcome["error"])
    if outcome["status"] == "timeout" and outcome["error"] == "print_timeout":
        record["kill_reason"] = "print_timeout"
    if _peer_only_reader(record):
        # PlacementRun persists this only after check_prepare verifies the actual linked checkout.
        prepared = outcome.get("prepared")
        record.update(push_state="not_applicable", push_state_reason="read_only")
        if _reader_head_matches(record, prepared):
            record.update(head_sha=record["worktree_start_sha"], commits_ahead=0)
        elif record["status"] == "done":
            record.update(status="failed", error="placement_prepare_mismatch:head", head_sha=None, commits_ahead=None)
    if outcome["status"] == "no_deliverable":
        from lu_machinery.telemetry import emit as telemetry_emit  # lazy-ok: keeps worker import-light

        raw_reason = outcome.get("no_deliverable_reason")
        raw_error = outcome.get("error")
        if isinstance(raw_reason, str) and telemetry_emit._SETTLE_CAUSE.fullmatch(raw_reason.partition(":")[0]):
            record["no_deliverable_reason"] = raw_reason
        elif isinstance(raw_error, str) and raw_error == "provider returned no successful final response":
            record["no_deliverable_reason"] = "missing_final_message"
        elif isinstance(raw_error, str) and telemetry_emit._SETTLE_CAUSE.fullmatch(raw_error.partition(":")[0]):
            record["no_deliverable_reason"] = raw_error
        else:
            record["no_deliverable_reason"] = "placement_no_deliverable"
    else:
        record.pop("no_deliverable_reason", None)
    record["placement"]["final_delivery"] = outcome.get("final_delivery")
    if artifacts := outcome.get("artifacts"):
        record["placement"]["artifacts"] = artifacts
        if "test_artifacts" in artifacts:
            record["test_artifacts"] = artifacts["test_artifacts"]
    if bundle := outcome.get("recovery_bundle"):
        record["placement"]["recovery_bundle"] = bundle
    if (result := outcome.get("result")) and result.get("state") == "promoted":
        record["result_sha256"] = result.get("sha256")
        if (outcome.get("commit") or {}).get("no_changes") is True:
            record["placement"]["no_changes"] = True
    agent = record.get("agent")
    if launch := outcome.get("launches", {}).get(str(outcome.get("current_launch"))):
        record["returncode"] = launch.get("exit_status")
        if isinstance(agent, str) and agent in session_retention.SUPPORTED_PROVIDERS:
            server = str((record.get("placement") or {}).get("server") or record.get("server") or "peer")
            account = _session_account(record)
            raw_session = (launch.get("boundary") or {}).get("session") if isinstance(launch.get("boundary"), dict) else None
            if raw_session is None:
                raw_session = launch.get("session")
            validated = session_retention.validate_session_record(raw_session)
            if validated is not None:
                record["session"] = {**validated, "server": server, "account": account}
            else:
                record["session"] = session_retention.missing_session(
                    agent, server=server, account=account, reason="placed_session_not_reported",
                )
        if "memory" in launch:
            mem = launch["memory"]
            record["placement"]["memory"] = mem
            if isinstance(mem, dict):
                if type(mem.get("memory_peak_bytes")) is int:
                    record["worker_memory_peak_bytes"] = mem["memory_peak_bytes"]
                if type(mem.get("memory_max_bytes")) is int:
                    record.setdefault("worker_memory_cap_bytes", mem["memory_max_bytes"])
        _record_tasks(record, launch.get("tasks"))
        if "change_capture" in launch:
            record["audit_peer"] = launch["change_capture"]
        if boundary := launch.get("boundary"):
            record["write_boundary"] = boundary
            if (count := _verified_sources_count(boundary)) is not None:
                record["sources_mcp_call_count"] = count
    elif isinstance(agent, str) and agent in session_retention.SUPPORTED_PROVIDERS and "session" not in record:
        server = str((record.get("placement") or {}).get("server") or record.get("server") or "peer")
        record["session"] = session_retention.missing_session(
            agent, server=server, account=_session_account(record),
            reason="placed_launch_not_imported",
        )


def reconcile_placement(tasks: Path, hands: placement.Hands, settings: placement.PlacementSettings, *,
                        settled_run: tuple[str, str] | None = None) -> None:
    from lu_machinery.orchestration.dead_worker_state import worker_liveness

    def owner_alive(record: Mapping) -> bool:
        return bool(record.get("pid")) and worker_liveness(dict(record)) is not False

    def damaged(task_id: str, nonce: str, reason: str) -> None:
        # A later, ordinary copy failure has a different body and must still be deliverable.
        key = store.digest(f"placed-artifacts-unreadable:{task_id}:{nonce}".encode())
        try:
            change_audit._alert(key, f"The artifact files of task {task_id} could not be copied from "
                                     f"{hands.server} ({reason}). The run remains charged on that server. "
                                     "See docs/runbooks/placement.md.")
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:  # an unavailable mailbox must not block other copies
            logging.getLogger(__name__).warning("placed artifact alert for %s: %s", task_id, type(exc).__name__)

    def current(task_id: str, nonce: str) -> Mapping | None:
        try:
            record = store.read(task_id, missing_ok=True, tasks_root=tasks)
        except (OSError, ValueError) as exc:
            raise placement.PlacementError("task_record_invalid") from exc
        if record is None:
            return None
        if (record.get("task_id") != task_id or not isinstance(record.get("run_nonce"), str)
                or not isinstance(record.get("status"), str) or record["status"] not in store.ACTIVE | store.TERMINAL):
            raise placement.PlacementError("task_record_invalid")
        if record["run_nonce"] != nonce:
            return None
        location = record.get("placement_settings_file")
        if location is not None and hands.server not in placement.PlacementConfiguration.load(location).servers:
            raise placement.PlacementError("placement_settings_invalid")
        if settled_run is not None and record["status"] in store.ACTIVE and record.get("pid") and not owner_alive(record):
            # _observe recovers and mirrors the sidecar before ordinary terminal cleanup.
            record = _observe(record, placement_reconcile=False)
        if settled_run and (task_id, nonce) != settled_run and record.get(verdict_record.KEY) == {"state": verdict_record.PENDING}:
            raise placement.CopyPending  # leave GitHub and then the copy to that review's supervisor or observer
        return record

    def creator_alive(charge: placement.Charge) -> bool:
        if (charge.task_id, charge.nonce) == settled_run:
            return False  # this supervisor published the exact terminal record
        return owner_alive({"schema_version": 2, "pid": charge.creator_pid, "process_start": charge.creator_start})

    longest_wait = 0.0

    def collect(charge: placement.Charge) -> bool:
        nonlocal longest_wait
        path = placement.PlacementRun.record_path(placement.state_directory(tasks), charge.task_id, charge.nonce)
        if not path.exists():
            return True  # PlacementRun.create precedes prepare and start: nothing ran
        try:
            run = placement.PlacementRun(path, hands, settings, result_root=tasks)
            run.wait_for_copy = (charge.task_id, charge.nonce) == settled_run
            if settled_run is None:
                started = time.monotonic()
                try:
                    return run.copied()
                finally:
                    longest_wait = max(longest_wait, time.monotonic() - started)
            return _collect_placed_artifacts(run)
        except (placement.HandsReplyLost, placement.HandsUnreachable, placement.HandsRefused):
            raise
        except Exception as exc:  # local: an unsent alert or an unreadable record. The charge stays; ask again.
            if settled_run is None and isinstance(exc, (placement.CopyPending, BlockingIOError)):
                return False
            if isinstance(exc, placement.CopyPending):
                raise
            logging.getLogger(__name__).warning("placed artifacts of %s: %s", charge.task_id, type(exc).__name__)
            raise placement.HandsReplyLost("collect") from exc

    placement.reconcile(placement.ChargeIndex(placement.state_directory(tasks)), {hands.server: hands},
                        read_record=current, creator_alive=creator_alive,
                        supervisor_alive=owner_alive if settled_run is not None else lambda r: bool(r.get("pid")),
                        collect=collect, start=settled_run is None, on_damage=damaged if settled_run else None)
    if settled_run is None:
        from lu_machinery.telemetry.emit import emit_event

        emit_event("placement_start", {"collect_wait_s": longest_wait})


def _mirror_copy(run: placement.PlacementRun) -> None:
    """Update only the exact terminal run, preserving verdict and concurrent cleanup receipts."""
    path = run.result_root / f"{run.read()['task_id']}.json"
    if not path.exists():
        return
    with store.task_state_lock(path):
        outcome = run.read()
        current = store.read(outcome["task_id"], missing_ok=True, tasks_root=run.result_root)
        if (not current or current.get("run_nonce") != outcome["nonce"] or not _finished(current)
                or _placed_server(current) != outcome["server"]):
            return
        for key in ("artifacts", "recovery_bundle"):
            if key in outcome:
                current["placement"][key] = outcome[key]
        if tests := outcome.get("artifacts", {}).get("test_artifacts"):
            current["test_artifacts"] = tests
        if "recovery_tree" in outcome:
            _apply_placed_tree_state(current, outcome)
            if current.get("worktree_disposition_reason") in ("unknown", "placed_dirty", "placed_dirty_kept"):
                current["worktree_disposition_reason"] = "clean"
            _apply_placed_worktree_disposition(current)
        store.replace(current, path, require_existing=True, settlement_retry=True)


def restore_placed_retry(task: str, nonce: str) -> None:
    """Recreate a lost journal only for the exact terminal run still retained by the peer."""
    record = store.read(task, nonce)
    if not record or record.get("task_id") != task or not _finished(record) or not (server := _placed_server(record)):
        raise ValueError("expected a settled placed run")
    config = placement.PlacementConfiguration.load(record.get("placement_settings_file"))
    index = placement.ChargeIndex(placement.state_directory(store.record_path(task).parent))
    charge = placement.Charge(server, task, nonce, placement.run_hash(task, nonce), 0, "")
    path = index._path(server, task, nonce).with_suffix(".kept")
    sidecar = placement.PlacementRun.record_path(index.durable_root, task, nonce)
    launch = placement._read_placement_record(sidecar)["current_launch"]
    placement._kept_record(index, charge, launch)
    answer = config.hands(server).get(charge.h, launch, "kept-launch", 0, 32, timeout=config.settings.import_seconds)
    if answer != str(launch).encode():
        raise ValueError("placement identity mismatch")
    with store.task_state_lock(path):
        state = placement._kept_record(index, charge, launch)
        if (index.lookup(server, task, nonce) or not _finished(state)
                or state["artifacts"]["state"] != "kept"):
            raise ValueError("expected an uncharged retained copy")
        placement._journal_kept(index, path, charge, state, config, restored=True)


def fetch_placed_artifacts(task: str, nonce: str) -> dict:
    """Explicitly collect a deferred tree within the original hard safety limits."""
    record = store.read(task, nonce)
    if not record or not _finished(record) or not _placed_server(record):
        raise ValueError("expected a settled placed run")
    run = _open_placed_run(store.record_path(task), record)
    state = run.read()
    if (state["task_id"], state["nonce"], state["server"], state["h"]) != (
            task, nonce, _placed_server(record), placement.run_hash(task, nonce)):
        raise ValueError("placement identity mismatch")
    result = run.collect_artifacts(on_demand=True)
    _mirror_copy(run)
    return result


def _collect_placed_artifacts(run: placement.PlacementRun) -> bool:
    """Copy a placed run's artifact files and write-recovery bundle to main; False when the peer must keep them.

    Each distinct refusal sends one message whose key names the run and reason. A message that cannot be sent raises, and the run
    stays charged until a later pass sends it.
    """
    keep = False
    outcome = run.collect_artifacts()
    if outcome["state"] == "kept":
        keep = True
        record = run.read()
        key = store.digest(f"placed-artifacts:{record['task_id']}:{record['nonce']}:{outcome['error']}".encode())
        change_audit._alert(key, f"The artifact files of task {record['task_id']} could not be copied from "
                                 f"{outcome['server']} ({outcome['error']}). That server keeps the run directory as "
                                 f"trash/{outcome['run']} in its state root. See docs/runbooks/placement.md.")
    if outcome.get("path") and (run.result_root / outcome["path"] / NOT_COLLECTED).is_file():
        record = run.read()
        key = store.digest(f"placed-artifacts-elsewhere:{record['task_id']}:{record['nonce']}".encode())
        change_audit._alert(key, f"Task {record['task_id']} left files in the task store of {record['server']} that main does "
                                 f"not collect. {outcome['path']}/{NOT_COLLECTED} names them. See docs/runbooks/placement.md.")
    recovery = run.collect_recovery()
    if recovery["state"] == "kept":
        keep = True
        record = run.read()
        key = store.digest(f"placed-recovery:{record['task_id']}:{record['nonce']}:{recovery['error']}".encode())
        change_audit._alert(key, f"The unfinished work of task {record['task_id']} could not be copied from "
                                 f"{recovery['server']} ({recovery['error']}). That server keeps the run directory as "
                                 f"trash/{recovery['run']} in its state root. See docs/runbooks/placement.md.")
    _mirror_copy(run)
    return not keep


_PEER_TREE_GAPS = frozenset({"checkout_status", "checkout_inventory_incomplete", "peer_capture_too_large"})


def _apply_placed_tree_state(record: dict, outcome: Mapping | None) -> None:
    """Record the peer checkout's dirty/clean/unknown state on a placed task record (#3492 AC-02)."""
    recovery_tree = outcome.get("recovery_tree") if isinstance(outcome, Mapping) else None
    recovery_bundle = outcome.get("recovery_bundle") if isinstance(outcome, Mapping) else None
    audit_peer = record.get("audit_peer")

    audit_dirty = (
        bool(audit_peer.get("dirty"))
        if isinstance(audit_peer, Mapping) and isinstance(audit_peer.get("dirty"), list)
        else None
    )
    audit_gaps = set(audit_peer.get("gaps") or ()) if isinstance(audit_peer, Mapping) else set()
    audit_clean = (
        audit_dirty is False
        and isinstance(audit_peer, Mapping)
        and not (audit_gaps & _PEER_TREE_GAPS)
    )
    tree_dirty = recovery_tree.get("dirty") if isinstance(recovery_tree, Mapping) else None
    bundle_unfinished = bool(recovery_bundle.get("has_unfinished")) if isinstance(recovery_bundle, Mapping) else False

    if audit_dirty is True or tree_dirty is True or bundle_unfinished:
        record["worktree_dirty_on_exit"] = True
        record["worktree_untracked_only_on_exit"] = (
            bool(recovery_tree.get("untracked_only")) if isinstance(recovery_tree, Mapping) else None
        )
    elif tree_dirty is False or audit_clean:
        record["worktree_dirty_on_exit"] = False
        record["worktree_untracked_only_on_exit"] = False
    else:
        record["worktree_dirty_on_exit"] = None
        record["worktree_untracked_only_on_exit"] = None


def _apply_placed_worktree_disposition(record: dict) -> None:
    """Never label a placed run's worktree disposition ``clean`` when the peer tree was dirty or unknown (#3492)."""
    if record.get("worktree_disposition_reason") != "clean":
        return
    dirty = record.get("worktree_dirty_on_exit")
    if dirty is True:
        rb = (record.get("placement") or {}).get("recovery_bundle")
        if isinstance(rb, Mapping) and (rb.get("state") == "kept" or rb.get("error")):
            record["worktree_disposition_reason"] = "placed_dirty_kept"
        elif isinstance(rb, Mapping) and rb.get("path"):
            record["worktree_disposition_reason"] = "placed_dirty_recovered"
        else:
            record["worktree_disposition_reason"] = "placed_dirty"
    elif dirty is None:
        record["worktree_disposition_reason"] = "unknown"


def _claude_retry(spec: TaskSpec, parsed: ParsedResult, code: int, stdout: str, stderr: str) -> bool:
    """Only before the first work, on the same subscription. A guard refusal never ran Claude."""
    if spec.agent != "claude" or spec.claude_account not in (None, *claude_subscription_labels()):
        return False
    return (getattr(parsed, "retry_login", False) is True or (
        code == CLAUDE_LAUNCH_GUARD_EXIT and not stdout and spec.claude_account not in (None, DEFAULT_CLAUDE_ACCOUNT)
        and stderr.splitlines()[-1:] == ["CLAUDE_ACCOUNT_REFUSED: claude_account_settings_changed"]
    ))


def _settle_placed_provider(run: placement.PlacementRun, spec: TaskSpec, record: dict,
                            child: placement.RemoteChild, stdout: Path, stderr: Path, schema) -> None:
    n = child.n
    output = run.imported_output(n, "stdout") or b""
    errors = run.imported_output(n, "stderr") or b""
    final = run.imported_output(n, "final")
    stdout.write_bytes(output)
    code = child.returncode
    assert code is not None
    if code == _PLACED_RUNAWAY_EXIT:
        # A provider exit alone is not a watchdog stop. Require the seal to corroborate the kill count.
        match = re.search(rb"\nworker_runaway ([0-9]{1,20}) (None|[0-9]{1,20}) ([0-9]{1,20})\n\Z", errors)
        if match:
            memory = run.read()["launches"][str(n)].get("memory") or {}
            kills, tasks, limit = match.groups()
            if 0 < int(limit) <= int(kills) <= (memory.get("oom_kill") or 0):
                stop = _WorkerRunaway(int(kills), None if tasks == b"None" else int(tasks), int(limit))
                stderr.write_bytes(match[0])
                run.abandon("failed", stop.record_stop(record))
                return
    # Keep the original stream for the provider parser. Only a bounded, redacted diagnostic leaves
    # staging on a failed launch, even when the provider never opened stdout.
    output_text = output.decode(errors="replace")
    if code == 0 and (source := record.get("continued_from")):
        from lu_machinery.dispatcher.session_continue import reported

        if not reported(spec.agent, output_text, source["id"]):
            run.abandon("failed", "continue_session_mismatch")
            return
    error_text = errors.decode(errors="replace")
    provider = providers.load(spec.agent)
    parse_options = {"output_schema": change_report.transport(schema, reply=True)} if spec.agent in {"agy", "claude", "codex"} and schema is not None else {}
    parsed = provider.parse(output_text, error_text, code,
                            final.decode(errors="replace") if final is not None else None, **parse_options)
    if code >= 0 and parsed.error and parsed.safety_refusal is None:
        recorded_policy = getattr(provider, "recorded_policy_code", None)
        if recorded_policy is not None:
            run_read_fn = getattr(run, "read", None)
            run_doc_initial = run_read_fn() if callable(run_read_fn) else None
            launches_initial = run_doc_initial.get("launches") if isinstance(run_doc_initial, Mapping) else None
            launch_initial = launches_initial.get(str(n)) if isinstance(launches_initial, Mapping) else None
            boundary_initial = launch_initial.get("boundary") if isinstance(launch_initial, Mapping) else None
            if isinstance(boundary_initial, Mapping):
                policy_code = recorded_policy(output_text, boundary_initial.get("codex_policy"))
                if policy_code:
                    parsed = replace(
                        parsed,
                        text=None,
                        error=f"codex: {task_record_causes.SUBJECT_POLICY_REFUSAL_CAUSE} ({policy_code})",
                        rate_limited=False,
                        safety_refusal=SafetyFilterRefusal(
                            cause=task_record_causes.SUBJECT_POLICY_REFUSAL_CAUSE,
                            provider="openai",  # not-a-parameter: closed provider family label
                        ),
                    )
    tail = ""
    if code:
        # Never put a command or a deliberately withheld excerpt back into a Codex error,
        # and never append raw or withheld stderr onto a provider safety-filter refusal.
        if (
            getattr(parsed, "exec_rejection_reasons", ())
            or parsed.safety_refusal is not None
            or "[stderr excerpt withheld:" in (parsed.error or "")
        ):
            tail = parsed.error or ""
        else:
            tail = placement.stderr_tail(error_text)
    stderr.write_bytes(tail.encode() if code else errors)
    _record_provider_findings(record, parsed)
    if source := getattr(provider, "MODEL_SOURCE", None):
        record.update(_stream_attestation(source, parsed.resolved_model))
    record["usage"] = parsed.usage
    if parsed.step_usage is not None:
        record["step_usage"] = list(parsed.step_usage)

    def failure(message: str | None) -> str | None:
        if not tail or (message and tail in message) or hasattr(parsed, "retry_login"):
            return message
        # These exact diagnostics drive timeout telemetry. Stderr remains available in the log.
        if message == f"grok: {PROVIDER_RETRY_DEADLINE_TIMEOUT}":
            return message
        combined = f"{message}: {tail}" if message else tail
        # The task error feeds credit admission. Only the original parser can supply a billing signal.
        if pool_selector.pool_exhausted(combined):
            return f"{message}: see stderr log" if message else "see stderr log"
        return combined

    launch_memory: object = None
    run_read = getattr(run, "read", None)
    if callable(run_read):
        run_doc = run_read()
        if isinstance(run_doc, Mapping):
            launches = run_doc.get("launches")
            if isinstance(launches, Mapping):
                launch_doc = launches.get(str(n))
                if isinstance(launch_doc, Mapping):
                    launch_memory = launch_doc.get("memory")
    placed_oom_kill = (
        launch_memory["oom_kill"]
        if isinstance(launch_memory, dict) and type(launch_memory.get("oom_kill")) is int
        else 0
    )
    placed_cap_bytes = (
        launch_memory.get("memory_max_bytes")
        if isinstance(launch_memory, dict) and type(launch_memory.get("memory_max_bytes")) is int
        else None
    )
    placed_peak_bytes = (
        launch_memory.get("memory_peak_bytes")
        if isinstance(launch_memory, dict) and type(launch_memory.get("memory_peak_bytes")) is int
        else None
    )
    if placed_peak_bytes is not None:
        record["worker_memory_peak_bytes"] = placed_peak_bytes

    if (spec.agent == "claude" and n == 1 and not placed_oom_kill and not final
            and _claude_retry(spec, parsed, code, output.decode(errors="replace"), error_text)):
        record["claude_login_retry"] = True
        return
    if spec.mode == "read-only" and spec.agent == "claude" and providers.is_ukrainian_content_task(spec.options):
        # The recorder replays the relay capture, including results too large for Claude's own stream.
        capture = run.imported_output(n, placement.SOURCES_BLOB)
        sources = run.read()["launches"][str(n)]["boundary"].get("sources")
        if capture is None or not isinstance(sources, dict) or store.digest(capture) != sources.get("capture_sha256"):
            raise placement.PlacementImportRefused("sources_capture_mismatch")
        destination = write_boundary.sources_capture_path(spec.final_file.parent, spec.task_id, record["run_nonce"])
        agy_sandbox._write_private(destination, capture)
    if code == 124 or (spec.agent == "agy" and parsed.error == "print_timeout"):
        reason = "placed provider deadline exceeded" if code == 124 else "print_timeout"
        if placed_oom_kill > 0:
            _apply_oom_attribution(
                record, "timeout", reason,
                oom_kill_delta=placed_oom_kill, cap_bytes=placed_cap_bytes, peak_bytes=placed_peak_bytes,
                provider_failed=False,
            )
        run.abandon("timeout", reason)
        return
    if parsed.rate_limited and code >= 0:
        if placed_oom_kill > 0:
            _apply_oom_attribution(
                record, "rate_limited", failure(parsed.error),
                oom_kill_delta=placed_oom_kill, cap_bytes=placed_cap_bytes, peak_bytes=placed_peak_bytes,
                provider_failed=False,
            )
        run.abandon("rate_limited", failure(parsed.error))
        return
    text = change_report.extract(record, parsed.text, structured=schema is not None)
    if code != 0 or parsed.error:
        if (spec.agent == "agy" and record.get("require_review_verdict") is True
                and (rejection := getattr(parsed, "schema_rejection", None))):
            if placed_oom_kill > 0:
                _apply_oom_attribution(
                    record, "failed", "review_structured_reply_invalid",
                    oom_kill_delta=placed_oom_kill, cap_bytes=placed_cap_bytes, peak_bytes=placed_peak_bytes,
                    provider_failed=False,
                )
            record["schema_rejection_detail"] = rejection
            run.fail("review_structured_reply_invalid")
            return
        if placed_oom_kill > 0:
            oom_status, oom_error = _apply_oom_attribution(
                record, "crashed" if code < 0 else "failed", failure(parsed.error or "provider exited unsuccessfully"),
                oom_kill_delta=placed_oom_kill, cap_bytes=placed_cap_bytes, peak_bytes=placed_peak_bytes,
                provider_failed=True,
            )
            run.abandon(oom_status, oom_error)
            return
        if code >= 0 and not parsed.incomplete:
            if parsed.provider_terminal_error_code is not None:
                record["provider_terminal_error_code"] = parsed.provider_terminal_error_code
            if parsed.safety_refusal is not None:
                record["provider_safety_refusal"] = parsed.safety_refusal.to_record()
        run.abandon("crashed" if code < 0 else "failed", failure(parsed.error or "provider exited unsuccessfully"))
        return
    if not text or not text.strip():
        cause = "missing_final_message: provider returned no successful final response"
        if placed_oom_kill > 0:
            oom_status, oom_error = _apply_oom_attribution(
                record, "no_deliverable", cause,
                oom_kill_delta=placed_oom_kill, cap_bytes=placed_cap_bytes, peak_bytes=placed_peak_bytes,
                provider_failed=True,
            )
            run.abandon(oom_status, oom_error)
            return
        run.abandon("no_deliverable", cause)
        return
    if placed_oom_kill > 0:
        # The provider exited 0 with non-empty text; any subsequent refusal is a gate refusal, not a provider OOM.
        _apply_oom_attribution(
            record, "done", None,
            oom_kill_delta=placed_oom_kill, cap_bytes=placed_cap_bytes, peak_bytes=placed_peak_bytes,
            provider_failed=False,
        )
    # Read-only counts come only from the verified boundary. Writers have no boundary, and
    # their completed calls are observable even when no dictionary evidence is mandatory.
    count = parsed.sources_mcp_call_count
    if spec.mode == "workspace-write" and type(count) is int and count >= 0:
        record["sources_mcp_call_count"] = count
    if providers.is_ukrainian_content_task(spec.options):
        # A probe is never evidence for a result. The actual provider may have failed to initialize
        # later, or returned plausible text without any Sources read. Keep deferred delivery fenced.
        if spec.mode == "read-only":
            boundary = run.read()["launches"][str(n)]["boundary"]
            evidence = boundary.get("sources")
            initialized = evidence.get("initialized") if isinstance(evidence, dict) else None
            if type(initialized) is not int or initialized <= 0 or "failure" in evidence:
                run.fail("placement_sources_protocol_unproven")
                return
            count = _verified_sources_count(boundary)
        if any(f["server"] == "sources" for f in parsed.mcp_failures):
            run.fail("placement_sources_client_failed")
            return
        if type(count) is not int or count <= 0:
            run.fail("placement_sources_read_unproven")
            return
    if schema is not None:
        from lu_machinery.agent_runtime.adapters._output_schema import (
            has_submitted_payload,
            json_value,
            structured_result,
        )

        value = json_value(text)
        result = structured_result(value, schema, returncode=code, terminal_ok=True)
        if not result.ok:
            error = f"{result.failure_code}: {result.stderr_excerpt}"
            if record.get("require_review_verdict") is True and has_submitted_payload(value):
                # The review budget charges a submitted reply even when schema validation rejects it.
                error = "review_structured_reply_invalid"
                record["schema_rejection_detail"] = result.stderr_excerpt
            run.fail(error)
            return
        text = result.response
    refusal = provider.identity_failure(spec.model, parsed.resolved_model) if spec.agent in {"agy", "claude"} else None
    if refusal := refusal or _receipt_failure(record, text):
        if schema is not None and record.get("require_review_verdict") is True:
            record["schema_rejection_detail"] = refusal
            refusal = "review_structured_reply_invalid"
        run.fail(refusal)
        return
    # The verified handoff on main is the deliverable. A bundle is a protocol violation.
    if "orchestrator" in record and run.imported_output(n, placement.COMMITS_BLOB) is not None:
        run.fail("orchestrator_product_write")
        return
    store.replace(record, store.record_path(spec.task_id), require_existing=True)
    if "orchestrator" not in record and spec.mode == "workspace-write":
        report_only = brief_gate.is_report_delivery_file(spec.prompt_file, expected_sha256=record.get("prompt_sha256"))
        commits_blob = run.imported_output(n, placement.COMMITS_BLOB)
        if commits_blob is None or not git.bundle_has_head(spec.worktree, commits_blob):
            # Only a peer still at its start head has nothing unpublished: a bundle can also be missing by failure,
            # or carry only refs/placed/unfinished (which never lands and stays in the recovery bundle).
            peer = run.read()["launches"][str(n)].get("change_capture")
            head = peer.get("head") if isinstance(peer, dict) else None
            if head and head == record.get("worktree_start_sha"):
                if _merged_without_commits(record) or _open_scoped_without_commits(record):
                    run.commit(spec.final_file, response=text.encode())
                    return
                if commits_blob is None and task_record_causes.is_peer_tree_clean(peer):
                    run.commit(spec.final_file, response=text.encode(), no_changes=not report_only)
                    return
            run.abandon("no_deliverable", "placement_commits_missing")
            return
        # The landing runs inside the run's durable commit claim: a cancel accepted before it settles the run with
        # nothing pushed, and one after it is too late, so no cancelled run publishes a branch.
        run.commit(spec.final_file, response=text.encode(),
                   land=lambda: _land_placed_commits(run, n, spec, record, allow_push=not report_only))
        return
    run.commit(spec.final_file, response=text.encode())


def _turn_context_check(task_id: str, run_nonce: str, argv: list[str], last_output_at: str | None) -> None:
    """Main enforces handoff deadlines for both local and relayed turns."""
    from lu_machinery.orchestration import coordinator_handoff

    try:
        decision = coordinator_handoff.enforce_running_turn(task_id, run_nonce)
    except (OSError, ValueError) as exc:
        logging.getLogger(__name__).warning(
            "coordinator context check skipped for %s: %s", task_id, type(exc).__name__
        )
        return
    if decision.get("action") == "terminate":
        reason = str(decision.get("terminate_reason") or "coordinator_handoff_grace_timeout")
        seconds = float(decision.get("elapsed_seconds") or decision.get("grace_seconds") or 0.0)
        raise DeadlineExpired(
            argv,
            reason,
            seconds,
            last_output_at=last_output_at,
            diagnostic=str(decision.get("diagnostic") or reason),
        )


def _supervise_placed_provider(run: placement.PlacementRun, spec: TaskSpec, record: dict, path: Path,
                               stdout: Path, stderr: Path, hard_timeout: float, schema,
                               cancelled: Callable[[], bool]) -> None:
    remote = None
    try:
        if cancelled():
            run.cancel(record["run_nonce"])
            return
        if _peer_only_reader(record) and not _reader_head_matches(record, record.get("placement_prepare")):
            run.fail("placement_prepare_mismatch:head")
            return
        if not run.prepare(record["placement_prepare"]):
            return
        blobs = placement.launch_blobs(spec, record, budget=run.settings.upload_budget_bytes)
        placement.upload(run.hands, run.read()["h"], blobs, run.settings, cancelled=lambda: cancelled() or run.cancel_marked())
        if cancelled():
            run.cancel(record["run_nonce"])
            return
        remote = run.start(1, placement.inputs_digest(blobs))
        if remote is None:
            return
        _mark_running(record, provider_started_at=store.now(), provider_pgid=None,
                      runtime_input_sha256=store.digest(blobs["prompt"]))
        store.replace(record, path, require_existing=True)

        def checkpoint():
            if cancelled():
                raise _Cancelled()

        silence = dispatch_settle.SilenceWatch(spec.task_id, record["run_nonce"], spec.agent)

        def observe(n: int, output: str, idle_at: str | None) -> None:
            now = datetime.now(UTC)
            at = store.parse_utc_timestamp(output)
            previous = store.parse_utc_timestamp(record.get("last_output_at"))
            if not at or at > now or (previous and previous > at):
                return
            if at != previous:
                record["last_output_at"] = output
                with contextlib.suppress(OSError, ValueError):
                    store.replace(record, path, require_existing=True)
            idle = store.parse_utc_timestamp(idle_at)
            freshness = timedelta(seconds=30)  # not-a-parameter: two 15s peer watchdog samples, including transit
            if idle and timedelta(0) <= now - idle <= freshness and not cancelled():
                silence.notify(output, now, peer_launch=n)

        started, remaining = time.monotonic(), hard_timeout
        while remote is not None:
            remote.on_output_sample = observe
            unit = placement.unit_name(run.read()["h"], remote.n)
            # The peer observes its own initial response and silence. Only timestamps cross check before the seal barrier.
            context_check = None
            context_interval = 15.0
            if "orchestrator" in record:
                from lu_machinery.orchestration import coordinator_handoff

                context_check = partial(_turn_context_check, spec.task_id, record["run_nonce"], [unit], None)
                context_interval = coordinator_handoff.WATCHDOG_CONTEXT_CHECK_INTERVAL_S
            communicate(remote, Invocation([unit], None, {}, None), stdout, remaining, 0, 0, checkpoint=checkpoint,
                        on_context_check=context_check, context_check_interval_s=context_interval)
            if cancelled() or run.cancel_marked():
                if not run.cancel_marked():
                    run.cancel(record["run_nonce"])
                return
            _settle_placed_provider(run, spec, record, remote, stdout, stderr, schema)
            if remote.n != 1 or not record.get("claude_login_retry"):
                return
            # Import verified the first launch's seal and boundary. Start a distinct numbered launch
            # on this peer so it rebuilds admission and gets a new projection of the current login.
            if hard_timeout > 0:
                remaining = hard_timeout - (time.monotonic() - started)
                if remaining <= 0:
                    run.abandon("timeout", "placed provider deadline exceeded")
                    return
            checkpoint()
            store.replace(record, path, require_existing=True)
            remote = run.start(2, placement.inputs_digest(blobs))
    except (placement.HandsUnreachable, placement.HandsReplyLost):
        placement.quarantine(path.parent, run.hands.server)
        run.fail("placement_unreachable")
    except placement.PlacementError as exc:
        if isinstance(exc, placement.PlacementImportRefused) and exc.stderr_tail:
            stderr.write_text(exc.stderr_tail, encoding="utf-8")
        if cancelled() and not run.cancel_marked():
            run.cancel(record["run_nonce"])
        run.fail(exc.code)
    except (_Cancelled, DeadlineExpired) as exc:
        if isinstance(exc, _Cancelled):
            run.cancel(record["run_nonce"])
        elif remote is not None:
            remote.terminate()
        if remote is not None:
            with contextlib.suppress(placement.PlacementError, subprocess.TimeoutExpired):
                remote.wait(timeout=run.settings.unreachable_grace_s + run.settings.retry_interval_s)
        if isinstance(exc, DeadlineExpired):
            run.abandon("timeout", exc.diagnostic)
    finally:
        if run.read()["status"] in store.ACTIVE:
            # Exceptions in parsing or in local record I/O do not leave a publishable active run behind.
            if remote is not None and remote.returncode is None:
                remote.terminate()
            run.fail("placement_supervisor_failed")


# Weekly plan meters the Monitor routing-budget publishes per pool (model_pause.weekly_used_pct_reading, #581).
_CODEX_ALLOWANCE_POOLS = {"sub": "codex:a", "b-sub": "codex:b"}


def _allowance_pool(record: dict) -> tuple[str, str, claude_account_lane.ClaudeAccount | None] | None:
    """(pool, meter lane, Claude account) for the task's seat, or None when no plan meter funds it.

    An API-key Claude account and an API Codex account are billed per token: they have no allowance.
    """
    agent = record.get("agent")
    if agent == "claude":
        account = claude_account_lane.account_from_record(record, agent="claude")
        if account.refusal is not None or account.label is None or account.api_key:
            return None
        return f"claude:{account.label}", "claude", account
    if agent == "codex":
        try:
            lane = _CODEX_ALLOWANCE_POOLS.get(resolve_codex_account_label(record.get("codex_account")))
        except CodexAccountRefused:
            return None
        return (lane, lane, None) if lane else None
    if agent == "agy":
        model = record.get("model")
        if record.get("agy_account") == "b":  # account b's own meters: Claude/GPT models on its Claude/GPT windows
            from lu_machinery.agent_runtime.agy_accounts import is_claude_gpt_model

            lane = model_pause.AGY_B_CLAUDE_WINDOW_LANE if is_claude_gpt_model(model) else model_pause.AGY_B_GEMINI_LANE
            return lane, lane, None
        lane = model_pause.AGY_CLAUDE_WINDOW_LANE if isinstance(model, str) and model.startswith("claude-") else "gemini"
        return lane, lane, None
    if agent == "cursor":
        return "cursor", "cursor", None
    if agent == "grok":
        # Its own series: the Grok lane's meter is not the Cursor lane's, so one key would mix two probes (#2133).
        return "grok", "grok", None
    return None


def _allowance_reading(pool: tuple[str, str, claude_account_lane.ClaudeAccount | None] | None) -> dict | str:
    """The pool's remaining weekly allowance now, or ``"unknown"``; a missing reading is never 0. Never raises."""
    if pool is None:
        return "unknown"
    try:
        # One bounded telemetry read: never the admission reader's readiness wait or its down memo.
        used = model_pause.weekly_used_pct_reading(pool[1], account=pool[2])
    except Exception:  # the Monitor or its snapshot is unavailable: no reading
        return "unknown"
    if used is None or not math.isfinite(used):
        return "unknown"
    return {"remaining_pct": round(100.0 - min(100.0, max(0.0, used)), 2), "at": store.now()}


def _allowance(record: dict, side: str) -> dict:
    """The record's allowance block with ``side`` ("start" or "finish") read now."""
    previous: dict = record["allowance"] if isinstance(record.get("allowance"), dict) else {}
    try:
        pool = _allowance_pool(record)
    except Exception:  # an unreadable account binding funds no known pool
        pool = None
    block = {"pool": pool[0] if pool else None, "meter": "weekly_remaining_pct",
             "start": previous.get("start", "unknown"), "finish": previous.get("finish", "unknown")}
    block[side] = _allowance_reading(pool)
    return block


def supervise(path: Path, options: dict | None = None, hard_timeout: float | None = None) -> None:
    os.umask(0o077)
    record = json_depth.loads(path.read_text(), max_depth=512)
    try:
        _supervise(path, record, options, hard_timeout)
    except Exception as exc:
        # Leave terminalization and cleanup to the observer once it can prove this process is dead.
        try:
            store.note_supervisor_error(path, record, exc)
        except Exception as write_error:
            logging.getLogger(__name__).warning("supervisor error not recorded: %s", type(write_error).__name__)
        raise


def _supervise(path: Path, record: dict, options: dict | None, hard_timeout: float | None) -> None:
    load_post_start_code(bool(record.get("review_attempt")))
    if record.get("require_review_verdict") is True:
        # The code this supervisor loaded; settlement records it again (#12399).
        record["dispatcher_code_start"] = _dispatcher_code()
    spec = _spec(record, options or {})
    options = spec.options
    # prctl affects the calling thread. Set it before creating any supervisor threads.
    protection_error = None
    try:
        if dispatch_isolation.restrict_worker(record):
            options["no_admin"] = "True"
    except dispatch_isolation.NoAdminRefused as exc:
        protection_error = str(exc)
    # Start allowance telemetry concurrently with pre-launch checks; collected before first persist/launch.
    allowance_pool = ThreadPoolExecutor(max_workers=1)
    allowance_fut = allowance_pool.submit(_allowance, dict(record), "start")
    allowance_collected = False

    def _collect_allowance() -> None:
        nonlocal allowance_collected
        if not allowance_collected:
            allowance_collected = True
            try:
                record["allowance"] = allowance_fut.result()
            except Exception:
                record.setdefault("allowance", _allowance(record, "start"))
            finally:
                allowance_pool.shutdown(wait=False)

    record.setdefault("last_output_at", None)
    hard_timeout, silence_timeout, initial_response_timeout = deadlines({
        **options, **{key: record[key] for key in ("hard_timeout", "silence_timeout", "initial_response_timeout")
                     if key in record},
        **({"hard_timeout": hard_timeout} if hard_timeout is not None else {}),
    })
    child, status, returncode, error, usage, text = None, "crashed", None, None, None, None
    start_refusal = None
    refusal_reason = None
    draft_fd: int | None = None  # a Savant write run's unnamed patch file (``_keep_savant_patch``)
    resolved_model = sources_calls = source = transport_warning = step_usage = None
    schema_rejection: str | None = None
    started = time.monotonic()
    placed_server = _placed_server(record)
    placed_run = None
    invocation_env: Mapping[str, str] | None = None
    review_attempt_session_id: str | None = None
    cancel_requested = interruptible = False
    cancel_signal: int | None = None
    scope_runtime_timeout: bool | None = None
    initial_oom_kill: int | None = None
    provider_failed = False
    record_damaged = False  # a TaskRecordError was seen: a later cancel status never erases that for the release

    def _client_cancel_marked() -> bool:
        own_nonce = record.get("run_nonce")
        if not isinstance(own_nonce, str) or not own_nonce:
            return False
        if record.get(store.CLIENT_CANCEL_NONCE_KEY) == own_nonce:
            return True
        try:
            disk = store.read(spec.task_id, own_nonce, missing_ok=True)
        except (OSError, ValueError, store.TaskRecordError):
            return False
        if isinstance(disk, dict) and disk.get(store.CLIENT_CANCEL_NONCE_KEY) == own_nonce:
            record[store.CLIENT_CANCEL_NONCE_KEY] = own_nonce
            return True
        return False

    def _check_scope_runtime_timeout() -> bool:
        nonlocal scope_runtime_timeout
        if _client_cancel_marked():
            scope_runtime_timeout = False
            return False
        if scope_runtime_timeout is not None:
            return scope_runtime_timeout
        scope_max = record.get("scope_runtime_max_s")
        if (cancel_signal != signal.SIGTERM or record.get("launch_mode") != "scope"
                or type(scope_max) is not int or scope_max <= 0):
            scope_runtime_timeout = False
            return False
        unit = record.get("launch_unit")
        if isinstance(unit, str) and unit:
            from lu_machinery.orchestration import dispatch_isolation

            if dispatch_isolation.scope_runtime_max_expired(unit, runtime_max_s=scope_max):
                scope_runtime_timeout = True
                return True
        scope_runtime_timeout = False
        return False

    def cancelled(signum, _frame):
        # A handler's exception lands at an arbitrary bytecode, where Python can drop it (a weakref
        # callback) or a caller can convert it (#11994). Record the request; checkpoint() raises it,
        # settlement honours it, and only a wait marked interruptible, built to unwind there, is
        # stopped in place.
        nonlocal cancel_requested, cancel_signal, interruptible
        cancel_requested = True
        if cancel_signal is None:
            cancel_signal = signum
        if interruptible:
            interruptible = False  # one raise per run: a later signal cannot interrupt cleanup
            raise _Cancelled()

    runaway_check = None

    def checkpoint():
        if cancel_requested:
            raise _Cancelled()
        if runaway_check is not None:
            runaway_check()

    def terminate(grace_s: float = TERMINAL_EXIT_GRACE_S):
        # Only an unreaped leader still pins its group id; a reaped one's id may name another group.
        if child and child.returncode is None and (
            spec.mode == "workspace-write" or spec.mode == "read-only"
        ):
            # A read-only launcher ends its sandbox and records its receipt; a write provider may exit cleanly.
            with contextlib.suppress(ProcessLookupError):
                child.send_signal(signal.SIGTERM)
            with contextlib.suppress(subprocess.TimeoutExpired):
                child.wait(timeout=grace_s)
        if child and child.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(child.pid, signal.SIGKILL)
            child.wait()

    previous_term = signal.signal(signal.SIGTERM, cancelled)
    previous_int = signal.signal(signal.SIGINT, cancelled)
    # Derive destinations here too, so a record from an older launcher still names its logs.
    stdout_path, stderr_path = store.name_stream_logs(record, path)
    try:
        signal.pthread_sigmask(signal.SIG_UNBLOCK, {signal.SIGTERM, signal.SIGINT})
        if queue.cancelled(spec.task_id, str(record.get("run_nonce"))) or _client_cancel_marked():
            cancel_requested = True  # only ever set: a signal may set it during the look
        checkpoint()
        if protection_error:
            status, error, start_refusal = "failed", protection_error, StartRefusal.BOUNDARY
            return
        try:
            git.pin_settlement_registry()
        except (OSError, ValueError) as exc:
            status, error = "failed", f"settlement_registry_unavailable: {type(exc).__name__}"
            start_refusal = StartRefusal.SETUP
            return
        if record.get("launch_mode") == "popen-fallback" and not _adopt_orphans():
            # Without it a double-forked descendant would escape settlement's sweep unseen.
            status, error = "failed", "fallback_adoption_unavailable: PR_SET_CHILD_SUBREAPER was refused"
            start_refusal = StartRefusal.PLACEMENT
            return
        if (cap_refusal := _verify_worker_memory_cap(record, spec.mode)) is not None:
            status, error = "failed", cap_refusal
            start_refusal = StartRefusal.PLACEMENT
            return
        _reset_own_oom_score_adj()
        if placed_server is None and (initial_mem := _read_own_cgroup_memory_stats()) is not None:
            initial_oom_kill = initial_mem["oom_kill"]
        try:
            headroom.check_plan(spec.agent, spec.model, record, review=admission.review_typed(record))
            headroom.check_runtime(spec.agent, spec.model, codex_account=record.get("codex_account"),
                                   agy_account=record.get("agy_account"))
        except ValueError as exc:
            status, error = "failed", str(exc)
            start_refusal = StartRefusal.ACCOUNT if error.startswith("CLAUDE_ACCOUNT_REFUSED:") else StartRefusal.HEADROOM
            return
        except headroom.RateLimitedError as exc:
            status, error = "rate_limited", str(exc)
            start_refusal = StartRefusal.HEADROOM
            return
        if (refusal := _trace_refusal(record, spec)) is not None:
            status, error = "failed", refusal
            start_refusal = StartRefusal.SETUP
            return
        if placed_server is None:
            if (refusal := _push_gate_refusal(spec)) is not None:
                status, error, start_refusal = "failed", refusal, StartRefusal.BOUNDARY
                refusal_reason = store.RefusalReason.PUSH_GATE
                return
            record["audit_before"] = change_capture.snapshot(spec.worktree)
        if record.get("review_attempt"):
            # A bound formal attempt runs only inside the agent runtime's attempt boundary, with the rendered
            # prompt's exact bytes: no dispatch context, no task-store grant, no ordinary launch (#12114).
            from lu_machinery.dispatcher import review_attempt

            _collect_allowance()
            prompt = spec.prompt_file.read_bytes()
            _mark_running(record, runtime_input_sha256=hashlib.sha256(prompt).hexdigest())
            store.replace(record, path, require_existing=True)
            interruptible = True  # cancel unwinds the runtime, which kills the seat and tears the boundary down
            try:
                checkpoint()
                outcome = review_attempt.run(spec, record, prompt.decode("utf-8"),
                                             (hard_timeout, silence_timeout, initial_response_timeout))
            finally:
                interruptible = False
                record["provider_exited_at"] = store.now()  # the runtime has stopped the seat, however it ended
            status, error, text, sources_calls = outcome.status, outcome.error, outcome.text, outcome.sources_calls
            start_refusal, refusal_reason = outcome.start_refusal, outcome.refusal_reason
            review_attempt_session_id = outcome.session_id
            record.update(outcome.identity)
            if outcome.trace:
                # The runtime keeps the seat's stream to itself; its redacted tool-call trace takes the stream's
                # place in the task's private stdout log.
                with stdout_path.open("w", encoding="utf-8") as trace:
                    trace.writelines(json.dumps(call, ensure_ascii=False) + "\n" for call in outcome.trace)
            if status == "done" and (refusal := _receipt_failure(record, text)):
                status, error = "failed", refusal
            return
        schema = None
        if options.get("output_schema_path") is not None:
            from lu_machinery.dispatcher.output_schema import load

            try:
                schema = load(options)
            except (OSError, ValueError):
                status, error = "failed", "output schema binding invalid"
                start_refusal = StartRefusal.SETUP
                return
        if placed_server is not None:
            _collect_allowance()
            config = placement.PlacementConfiguration.load(record.get("placement_settings_file"))
            placed_run = placement.PlacementRun.create(
                placement.state_directory(path.parent), task_record=record, task_id=spec.task_id,
                nonce=record["run_nonce"], server=placed_server, mode=spec.mode,
                hard_deadline=time.time() + hard_timeout if hard_timeout else None,
                hands=config.hands(placed_server), settings=config.settings, publisher=placement.FleetPublisher(),
                result_root=path.parent,
            )
            _supervise_placed_provider(placed_run, spec, record, path, stdout_path, stderr_path, hard_timeout, schema,
                                       lambda: cancel_requested or _client_cancel_marked())
            return
        runaway_check = _runaway_check(initial_oom_kill) if record.get("launch_mode") == "scope" else None
        provider = providers.load(spec.agent)
        if spec.mode == "workspace-write":
            try:
                _collect_allowance()
                # The provider's TMPDIR (environment.child_env), made before any launch check runs a provider CLI
                # with it, and persisted so settlement removes only this directory.
                scratch.start(record, spec.task_id)
                store.replace(record, path, require_existing=True)
            except (OSError, ValueError) as exc:
                if isinstance(exc, store.TaskRecordError):
                    record_damaged = True
                status, error = "failed", f"task_scratch_unavailable: {exc}"
                start_refusal = StartRefusal.SETUP
                return
        try:
            _prepare_native_session(spec)
            invocation = _build_invocation(spec)
        except CodexAccountRefused as exc:
            status, error, start_refusal = "failed", str(exc), StartRefusal.ACCOUNT
            return
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            status, error = "failed", _provider_setup_refused(exc)
            start_refusal = StartRefusal.SETUP
            return
        record["runtime_input_sha256"] = hashlib.sha256(invocation.stdin or b"").hexdigest()
        pending_conversation = None
        pending_correction = None
        login_retry = False
        correction_launches = 0
        locked = None
        continuations = 0
        parsed = None
        if spec.agent == "claude" and spec.mode == "read-only" and spec.claude_account not in (None, DEFAULT_CLAUDE_ACCOUNT):
            # Overlap ``claude auth status`` and ``claude doctor`` while preserving exact refusal precedence.
            pre_env = dict(invocation.env)
            with ThreadPoolExecutor(max_workers=1) as check_pool:
                policy_fut = check_pool.submit(providers.read_only_refusal, spec.agent, pre_env)
                try:
                    invocation = _admit_invocation(spec, invocation, record)
                except ValueError as exc:
                    status, error, start_refusal = "failed", str(exc), StartRefusal.ACCOUNT
                    return
                invocation_env = dict(invocation.env)
                if invocation.env == pre_env:
                    refusal = policy_fut.result()
                else:
                    refusal = providers.read_only_refusal(spec.agent, invocation.env)
            if refusal:
                status, error, start_refusal = "failed", refusal, StartRefusal.BOUNDARY
                refusal_reason = store.RefusalReason.WORKER_READ_ONLY_BOUNDARY
                return
        else:
            try:
                invocation = _admit_invocation(spec, invocation, record)
            except ValueError as exc:
                status, error, start_refusal = "failed", str(exc), StartRefusal.ACCOUNT
                return
            invocation_env = dict(invocation.env)
            # The launch's own environment can contain a managed policy that appeared after dispatch.
            if spec.mode == "read-only" and (refusal := providers.read_only_refusal(spec.agent, invocation.env)):
                status, error, start_refusal = "failed", refusal, StartRefusal.BOUNDARY
                refusal_reason = store.RefusalReason.WORKER_READ_ONLY_BOUNDARY
                return
        if spec.agent == "codex" and spec.mode == "read-only":
            try:
                _collect_allowance()
                # Persisted before the lease exists, so crash recovery under another scratch root still finds it.
                _prepare_codex_scratch(spec, record, path)
            except (OSError, ValueError) as exc:
                status, error = "failed", f"read_only_scratch_unavailable: {exc}"
                start_refusal = StartRefusal.SETUP
                return
        def persist_output(at: str) -> None:
            record["last_output_at"] = at
            store.replace(record, path, require_existing=True)

        report_output = store.output_reporter(persist_output)

        def persist_first_output(at: str) -> None:
            record["first_output_at"] = at
            store.replace(record, path, require_existing=True)

        while True:
            correcting = pending_correction is not None
            if login_retry:
                try:
                    invocation = _admit_invocation(spec, _build_invocation(spec), record)
                    if spec.mode == "read-only" and (refusal := providers.read_only_refusal(spec.agent, invocation.env)):
                        status, error = "failed", refusal
                        return
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    status, error = "failed", str(exc) if isinstance(exc, ValueError) and str(exc).startswith(
                        "CLAUDE_ACCOUNT_REFUSED:") else _provider_setup_refused(exc)
                    return
            elif pending_conversation or correcting:
                try:
                    if pending_conversation:
                        invocation = _build_invocation(spec, conversation=pending_conversation)
                    else:
                        invocation = _build_invocation(spec, launch_prompt=pending_correction)
                        if spec.agent == "claude":
                            invocation = _admit_invocation(spec, invocation, record)
                            if spec.mode == "read-only" and (refusal := providers.read_only_refusal(spec.agent, invocation.env)):
                                status, error = "failed", refusal
                                return
                        pending_correction = None
                except CodexAccountRefused as exc:
                    status, error = "failed", str(exc)
                    return
                except (OSError, ValueError, subprocess.SubprocessError) as exc:
                    status, error = "failed", _provider_setup_refused(exc)
                    return
            # The first launch keeps the timeout the caller passed. Only a continuation
            # spends what remains of that same deadline, and a spent deadline does not
            # become the unlimited timeout a zero means.
            launch_hard = hard_timeout
            if (pending_conversation or correcting or login_retry) and hard_timeout > 0:
                launch_hard = max(0.0, hard_timeout - (time.monotonic() - started))
                if launch_hard <= 0 and parsed is not None:
                    if login_retry:
                        status, error = "timeout", parsed.error or "Claude login retry deadline exceeded"
                        return
                    if pending_conversation:
                        parsed = _agy_unfinished(parsed)
                    text = parsed.text
                    break
            if (pending_conversation or correcting or login_retry) and (record.get("admission") or {}).get("pacing"):
                from lu_machinery.dispatcher.host_admission import pace_decision

                retry = pace_decision(spec, record, review=admission.review_typed(record), retry=True)
                record.setdefault("pacing_retries", []).append(retry)
                if retry["tracked"]:
                    record["admission"]["pacing"]["tracked"] = True
                store.replace(record, path, require_existing=True)
                if retry["mode"] == "enforce" and not retry["admit"]:
                    status, error = "failed", f"allowance pacing: retry held ({retry['reason']})"
                    return
            rollout_home = None
            rollout_policy = getattr(provider, "terminal_rollout_policy_code", None)
            if rollout_policy is not None and spec.mode == "workspace-write":
                with contextlib.suppress(OSError, ValueError, RuntimeError):
                    home = invocation.env.get("CODEX_HOME") or default_codex_home(invocation.env)
                    rollout_home = (spec.worktree / home).resolve()
            with tempfile.TemporaryFile(dir=ensure_scratch_root()) as stdin, stdout_path.open("wb") as out, stderr_path.open(
                "wb" if pending_conversation or login_retry else "ab"
            ) as err:
                stdin.write(invocation.stdin or b"")
                stdin.seek(0)
                stdout_offset = out.tell()
                checkpoint()  # the last one before the provider starts: a cancelled run launches nothing
                if _in_boundary(spec):
                    # Native reviewers run inside the OS boundary (#423, #100); there is no unsandboxed fallback.
                    # The launcher refuses with its receipt when the boundary cannot start. A relaunch always
                    # rebuilds the invocation first, so it is wrapped exactly once.
                    try:
                        if _savant_write(record):
                            # Unnamed until a done settlement links it; a fresh one per launch.
                            if draft_fd is not None:
                                os.close(draft_fd)
                                draft_fd = None
                            try:
                                draft_fd = os.open(path.parent, os.O_TMPFILE | os.O_RDWR | os.O_CLOEXEC, 0o600)
                            except OSError as exc:
                                raise ValueError(f"savant_draft_file_unavailable: {type(exc).__name__}") from None
                        # Only a Savant write run takes the patch descriptor; every other route keeps the
                        # launcher's three-argument call.
                        draft = {} if draft_fd is None else {"draft_fd": draft_fd}
                        invocation = _boundary_invocation(spec, invocation, path, **draft)
                        boundary_path = str(write_boundary_scratch_path(spec.task_id))
                        if record.get("write_boundary_scratch") != boundary_path:
                            record["write_boundary_scratch"] = boundary_path
                            store.replace(record, path, require_existing=True)
                    except ValueError as exc:
                        status, error = "failed", str(exc)
                        if child is None:
                            start_refusal = StartRefusal.BOUNDARY
                            refusal_reason = store.RefusalReason.WORKER_FILESYSTEM_BOUNDARY
                        return
                elif spec.agent == "agy" and spec.mode == "read-only":
                    agy_path = str(agy_sandbox.scratch(spec.task_id))
                    if record.get("read_only_boundary_scratch") != agy_path:
                        record["read_only_boundary_scratch"] = agy_path
                        store.replace(record, path, require_existing=True)
                provider_log = None
                observe_agy_model_request = None
                if spec.agent == "agy":
                    from lu_machinery.dispatcher.providers.agy import invocation_log_path, model_request_observer

                    provider_log = invocation_log_path(invocation.argv)
                    # Capture the previous log size before the child can write this invocation's request.
                    observe_agy_model_request = model_request_observer(invocation.argv, structured=True)
                # A fixed argv list from the provider's builder (and the boundary launcher), no shell.
                child = subprocess.Popen(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
                    invocation.argv,
                    stdin=stdin,
                    stdout=out,
                    stderr=err,
                    cwd=spec.worktree,
                    env=invocation.env,
                    start_new_session=True,
                    pass_fds=() if draft_fd is None else (draft_fd,),
                )
                _raise_child_oom_score_adj(getattr(child, "pid", None))
                if record.get("provider_started_at") is None:
                    record["provider_started_at"] = store.now()
                if spec.agent == "agy":
                    record["log_paths"]["provider"] = (
                        str((spec.worktree / provider_log).absolute()) if provider_log is not None else None
                    )
                _collect_allowance()
                record.pop("provider_exited_at", None)  # absent while a provider runs: a relaunch reopens it
                _mark_running(record, provider_pgid=child.pid)
                store.replace(record, path, require_existing=True)
                terminal_observer = getattr(provider, "terminal_result_observer", None)
                source = getattr(provider, "MODEL_SOURCE", None)
                observer = getattr(provider, "model_observer", None)
                observe_model = observer(stdout_path) if source and observer else None

                silence = _silence_watch(spec, record["run_nonce"])

                def watch(observe_model=observe_model, source=source, sample=silence):
                    # A running author's commits are reviewable only once its record attests the model (#12014).
                    nonlocal resolved_model
                    checkpoint()
                    report_output(sample.latest)
                    if observe_model is None or source is None:
                        return
                    resolved_model = observe_model()
                    fields = _stream_attestation(source, resolved_model)
                    if any(record.get(key) != value for key, value in fields.items()):
                        record.update(fields)
                        store.replace(record, path, require_existing=True)

                context_check_interval = 15.0
                if "orchestrator" in record:
                    from lu_machinery.orchestration import coordinator_handoff

                    context_check_interval = coordinator_handoff.WATCHDOG_CONTEXT_CHECK_INTERVAL_S

                def context_check(argv: list[str] = invocation.argv, pid=child.pid, sample=silence) -> None:
                    if "orchestrator" in record:
                        _turn_context_check(spec.task_id, record["run_nonce"], argv, sample.latest)
                    sample.check(pid, sample.latest, datetime.now(UTC))

                try:
                    lingered = communicate(
                        child, invocation, stdout_path, launch_hard, silence_timeout, initial_response_timeout,
                        activity_observer(spec, invocation), stdout_offset,
                        terminal_observer(stdout_path) if terminal_observer else None, watch,
                        on_output=silence.observe,
                        on_first_output=persist_first_output if record.get("first_output_at") is None else None,
                        on_stopped_command=partial(_record_stopped_command, record, path),
                        on_context_check=context_check,
                        context_check_interval_s=context_check_interval,
                        initial_last_output_at=record.get("last_output_at"),
                    )
                finally:
                    if silence.latest is not None:
                        record["last_output_at"] = silence.latest
            if lingered:
                _end_lingering(child, spec)
            record["provider_exited_at"] = store.now()
            returncode = child.returncode
            # A provider ended after its terminal result is judged by that result, not by how it was ended.
            exit_code = 0 if lingered else returncode
            final = invocation.final_file
            final_text = final.read_text(errors="replace") if final and final.exists() else None
            stdout = stdout_path.read_text(errors="replace")
            stderr = stderr_path.read_text(errors="replace")
            if exit_code == 0 and (continued := record.get("continued_from")):
                from lu_machinery.dispatcher.session_continue import reported

                if not reported(spec.agent, stdout, continued["id"]):
                    status, error, text = "failed", "continue_session_mismatch", None
                    return
            change_capture.record_tools(record, stdout, spec.worktree)
            parse_options: dict[str, object] = (
                {"output_schema": change_report.transport(schema, reply=True)} if spec.agent in {"agy", "claude", "codex"} and schema is not None else {}
            )
            if observe_agy_model_request is not None:
                parse_options["observe_model_request"] = observe_agy_model_request
            parsed = provider.parse(stdout, stderr, exit_code, final_text, **parse_options)
            if (not record.get("claude_login_retry") and not correction_launches and not lingered and not final_text
                    and _claude_retry(spec, parsed, exit_code, stdout, stderr)):
                if _in_boundary(spec):
                    _, refusal = write_boundary.verify(path, spec.task_id, spec.mode)
                    if refusal:
                        status, error = "failed", refusal
                        return
                record["claude_login_retry"] = login_retry = True
                continue
            login_retry = False
            _record_provider_findings(record, parsed)
            text, usage, step_usage, sources_calls = (
                parsed.text, parsed.usage, parsed.step_usage, parsed.sources_mcp_call_count,
            )
            # Once parsed, the whole stream decides the model, whatever settlement follows (not the running value).
            resolved_model = parsed.resolved_model
            claude_identity_refusal = None
            if spec.agent == "claude":
                claude_identity_refusal = provider.identity_failure(spec.model, resolved_model)
            conversation, parsed = _agy_follow_up(
                spec, record, parsed, started, hard_timeout, continuations, checkpoint, exit_code=exit_code)
            if conversation is not None:
                pending_conversation = conversation
                continuations += 1
                continue
            text = change_report.extract(record, parsed.text, structured=schema is not None)
            receipt_checked = parsed.error is None and schema is None
            review_refusal = _receipt_failure(record, text, lock=locked) if receipt_checked else None
            if review_refusal and not claude_identity_refusal and (
                correction := _format_correction(record, text, correction_launches)
            ):
                pending_correction, locked = correction
                if spec.agent in {"cursor", "grok"}:
                    pending_correction = spec.prompt_file.read_bytes() + b"\n\n" + pending_correction
                correction_launches += 1
                continue
            break
        if spec.agent == "agy":
            # These logs live under the task store even when there is no final reply or the record is archived.
            record["retained_stream"] = {
                "stdout": stdout_path.relative_to(path.parent).as_posix(),
                "stderr": stderr_path.relative_to(path.parent).as_posix(),
            }
        store.begin_settlement(record)
        if _in_boundary(spec):
            # Only the receipt the launcher writes outside the sandbox proves the run was contained (#423).
            boundary, refusal = write_boundary.verify(path, spec.task_id, spec.mode)
            record["write_boundary"] = boundary
            sources_calls = None
            if refusal:
                status, error = "failed", refusal
                if (returncode == write_boundary.REFUSED and boundary.get("status") == "refused"
                        and not (text or usage or final_text or resolved_model)
                        and refusal.startswith("write_boundary_refused:") and not (continuations or correction_launches)):
                    start_refusal = StartRefusal.BOUNDARY
                    refusal_reason = store.RefusalReason.WORKER_FILESYSTEM_BOUNDARY
                return
            sources_calls = _verified_sources_count(boundary)
        if rollout_policy is not None and exit_code >= 0 and parsed.error and parsed.safety_refusal is None:
            # A typed policy refusal is only in the fresh thread's rollout. A contained run's task-local home goes
            # with the boundary's scratch, so its launcher records the code before removing it (#1083).
            if _in_boundary(spec):
                code = provider.recorded_policy_code(stdout, record["write_boundary"].get("codex_policy"))
            else:
                code = rollout_policy(stdout, rollout_home) if rollout_home is not None else None
            if code:
                parsed = replace(
                    parsed,
                    text=None,
                    error=f"codex: {task_record_causes.SUBJECT_POLICY_REFUSAL_CAUSE} ({code})",
                    rate_limited=False,
                    safety_refusal=SafetyFilterRefusal(
                        cause=task_record_causes.SUBJECT_POLICY_REFUSAL_CAUSE,
                        provider="openai",  # not-a-parameter: closed provider family label
                    ),
                )
                text = None
        if spec.agent == "agy" and spec.mode == "read-only":
            # Only the boundary's receipt, written outside the sandbox, proves the run read-only and
            # supplies its Sources count (C-3027); without a verified one the run fails.
            boundary, sources_calls, refusal = agy_sandbox.verify(spec.final_file, spec.task_id, record)
            record["read_only_boundary"] = boundary
            if refusal:
                status, error = "failed", refusal
                if (returncode == agy_sandbox.REFUSED and boundary.get("status") == "refused"
                        and not (text or usage or final_text or resolved_model)
                        and not (continuations or correction_launches)):
                    start_refusal = StartRefusal.BOUNDARY
                    refusal_reason = store.RefusalReason.WORKER_AGY_BOUNDARY
                return
        if not (continuations or correction_launches):
            guard_refusal = "CLAUDE_ACCOUNT_REFUSED: claude_account_settings_changed"
            if (spec.agent == "claude" and record.get("claude_account_auth") and returncode == CLAUDE_LAUNCH_GUARD_EXIT
                    and not (stdout or final_text)
                    and stderr.splitlines()[-1:] == [guard_refusal]):
                status, error, start_refusal = "failed", guard_refusal, StartRefusal.ACCOUNT
                return
            if parsed.start_refusal is not None:
                status, error, start_refusal = "failed", parsed.error, parsed.start_refusal
                return
        if spec.agent == "agy" and parsed.error == "print_timeout":
            status, error = "timeout", parsed.error
            record["kill_reason"] = error
            return
        if parsed.rate_limited and exit_code >= 0:
            # Before the schema check, which would record the same terminal failure as invalid output.
            status, error = "rate_limited", parsed.error
            return
        formal_schema_review = (
            schema is not None and spec.mode == "read-only" and record.get("require_review_verdict") is True
        )
        if spec.agent == "agy" and spec.mode == "read-only" and exit_code == 0:
            from lu_machinery.dispatcher.providers.agy import AgyParsedResult

            if isinstance(parsed, AgyParsedResult):
                if formal_schema_review:
                    schema_rejection = parsed.schema_rejection
                if returncode == 0 and not lingered and text and parsed.terminal_warning:
                    from lu_machinery.review.review_contract import ContractError, canonical_receipt_payload

                    try:
                        canonical_receipt_payload(text)
                    except (ContractError, ValueError, RecursionError):
                        pass
                    else:
                        transport_warning = parsed.terminal_warning
        status = "done" if exit_code == 0 and (not parsed.error or transport_warning) and text and text.strip() else "failed"
        if exit_code < 0:
            status = "crashed"
        if spec.mode == "read-only" and exit_code == 0 and not (text and text.strip()) and parsed.error in {
            None, "codex: missing completion or final text", "claude: missing final text", "cursor: missing result",
            "grok: missing final text", "agy: missing final text", "muse missing final response", "opencode missing final response",
        }:
            status = "no_deliverable"
            record["no_deliverable_reason"] = "missing_final_message"
        # A provider failure can be answered by merged delivery only after the same integrity
        # gates as success. Read-only failures cannot be rescued by merged delivery. A run that ended
        # with its work still open (a child task or background command) did not finish, so merged work
        # is not its result (#12156).
        provider_failed = status in {"failed", "crashed", "no_deliverable"} and schema_rejection is None
        record["provider_terminal_failure"] = status == "failed" and not parsed.incomplete
        if status != "done":
            error = parsed.error or (
                "provider exited unsuccessfully" if exit_code else "provider returned no successful final response"
            )
        if record["provider_terminal_failure"]:
            record.update(provider_terminal_status="failed", provider_terminal_error=error)
            # Usage and attestation describe the final attempt only. A refusal on
            # a correction cannot prove the original review never ran.
            if parsed.provider_terminal_error_code is not None and not (continuations or correction_launches):
                record["provider_terminal_error_code"] = parsed.provider_terminal_error_code
            if parsed.safety_refusal is not None and not (continuations or correction_launches):
                record["provider_safety_refusal"] = parsed.safety_refusal.to_record()
        validate = status == "done" or (spec.mode == "workspace-write" and record["provider_terminal_failure"])
        if validate and schema is not None:
            from lu_machinery.agent_runtime.adapters._output_schema import (
                has_submitted_payload,
                json_value,
                structured_result,
            )

            # A provider failure is already recorded in provider_terminal_error; for its merged-delivery
            # rescue this gate checks only the reply's content, so the exit code alone cannot refuse it.
            # The provider's own exit code stays recorded (returncode) for lane health.
            value = json_value(text or "")
            result = structured_result(
                value, schema,
                returncode=0 if record["provider_terminal_failure"] else exit_code, terminal_ok=True,
            )
            if not result.ok:
                refusal = f"{result.failure_code}: {result.stderr_excerpt}"
                if record["provider_terminal_failure"]:
                    record["provider_failure_rescue_refusal"] = refusal
                else:
                    status, error = "failed", refusal
                    if formal_schema_review and has_submitted_payload(value):
                        schema_rejection = result.stderr_excerpt
                record["provider_terminal_failure"] = False
                return
            text = result.response
        if validate:
            refusal = claude_identity_refusal
            if source == "agy-stream-json":
                from lu_machinery.dispatcher.providers.agy import identity_failure

                refusal = identity_failure(spec.model, resolved_model)
            if not refusal:
                refusal = review_refusal if receipt_checked else _receipt_failure(record, text, lock=locked)
            if refusal:
                if record["provider_terminal_failure"]:
                    record["provider_failure_rescue_refusal"] = refusal
                else:
                    status, error = "failed", refusal
                record["provider_terminal_failure"] = False
    except _WorkerRunaway as exc:
        status, error = "failed", exc.record_stop(record)
        # A detached command can outlive its provider. Sweep the scope before any Git or network work.
        terminate(grace_s=0)
        returncode = child.returncode if child is not None else None
        deadline = time.monotonic() + 60
        stopped = _end_own_scope(record)
        # A detached command may fork between the process snapshot and the signals.
        while stopped and stopped.survivors and not stopped.unsignalled and time.monotonic() < deadline:
            stopped = _end_own_scope(record)
        if not stopped or not stopped.ok:
            record["worker_runaway"]["stop_unconfirmed"] = True
            error = error.replace("Stopped the worker", "Worker stop unconfirmed")
    except _Cancelled:
        if _check_scope_runtime_timeout():
            status, error = "timeout", "scope RuntimeMaxSec exceeded"
            record["kill_reason"] = "scope_runtime_max_timeout"
        else:
            if record.get("kill_reason") == "scope_runtime_max_timeout":
                record.pop("kill_reason", None)
            status, error = "cancelled", "cancelled by client"
    except DeadlineExpired as exc:
        status, error = "timeout", exc.diagnostic
        record.update(kill_reason=exc.kind, stderr_excerpt=exc.diagnostic)
        if exc.last_output_at is not None:
            record["last_output_at"] = exc.last_output_at
    except subprocess.TimeoutExpired:
        status, error = "timeout", "process deadline exceeded"
    except placement.PlacementError as exc:
        status, error = "failed", exc.code
    except store.TaskRecordError as exc:
        status, error, record_damaged = "crashed", exc.code, True
    except OSError as exc:
        if child is None and not record.get("review_attempt"):
            status, error, start_refusal = "failed", _provider_setup_refused(exc), StartRefusal.SETUP
        else:
            status, error = "crashed", f"supervisor or provider processing failed ({type(exc).__name__})"
    except Exception as exc:
        # The type says why; the message can carry paths or provider text, so it is not recorded.
        status, error = "crashed", f"supervisor or provider processing failed ({type(exc).__name__})"
    finally:
        _collect_allowance()
        if cancel_requested and placed_run is None:
            # A cancel or scope RuntimeMaxSec stop requested before settlement decides the run.
            if _check_scope_runtime_timeout():
                status, error = "timeout", "scope RuntimeMaxSec exceeded"
                record["kill_reason"] = "scope_runtime_max_timeout"
            else:
                if record.get("kill_reason") == "scope_runtime_max_timeout":
                    record.pop("kill_reason", None)
                status, error = "cancelled", "cancelled by client"
        try:
            if placed_run is not None:
                placed_outcome = placed_run.read()
                if placed_outcome["committed"] and placed_outcome["status"] in store.ACTIVE:
                    # The commit owner unwound before the public record was written. It cannot publish again.
                    placed_run.recover_after_supervisor_death()
                    placed_outcome = placed_run.read()
                _project_placement(record, placed_outcome)
                status, error, returncode, usage = record["status"], record["error"], record.get("returncode"), record.get("usage")
                if record.get("provider_started_at") is not None:
                    record["provider_exited_at"] = store.now()
            if child and (child.returncode is None or status in {"cancelled", "timeout", "crashed"}):
                terminate(grace_s=min(TERMINAL_EXIT_GRACE_S, 5) if scope_runtime_timeout else TERMINAL_EXIT_GRACE_S)
                returncode = child.returncode
            if child is not None and "provider_exited_at" not in record:
                record["provider_exited_at"] = store.now()  # a launch that ended by deadline, cancel or a crash
            if not record.get("settling_at"):
                try:
                    store.begin_settlement(record)
                except store.TaskRecordError as exc:
                    status, error, record_damaged = "crashed", exc.code, True
                    start_refusal = None
            # Export/record the ended session BEFORE discarding any sandbox scratch (fallback if SIGKILLed).
            if placed_server is None:
                with contextlib.suppress(Exception):
                    settled_session = _finalize_local_session(
                        record, spec, path, stdout_path=stdout_path, invocation_env=invocation_env,
                        start_refusal=start_refusal, review_attempt_session_id=review_attempt_session_id,
                    )
                    if settled_session is not None:
                        record["session"] = settled_session
            elif spec.agent in session_retention.SUPPORTED_PROVIDERS and "session" not in record:
                record["session"] = session_retention.missing_session(
                    spec.agent, server=placed_server, account=_session_account(record),
                    reason=f"never_started:{start_refusal}" if start_refusal is not None else "placed_session_unavailable",
                )
            # A killed launcher leaves its scratch; residue is recorded, never raised.
            if placed_server is None and _in_boundary(spec) and (residue := write_boundary.discard(spec.task_id)):
                record["write_boundary_cleanup"] = residue
            if placed_server is None and spec.agent == "agy" and spec.mode == "read-only":
                # A bound attempt already counted its Sources bodies and replaced the stream with
                # that trace. The stream merger only understands step updates, so running it here
                # would replace the attempt's counts with zeros.
                if not record.get("review_attempt"):
                    # The launcher exports saved tool bodies before it deletes the scratch. Fold them
                    # into the retained stream first; discard then removes whatever scratch remains.
                    try:
                        retained, missing = agy_sandbox.apply_tool_results(stdout_path, spec.final_file, spec.task_id)
                        record["sources_bodies_retained"] = retained
                        record["sources_bodies_missing"] = missing
                    except (OSError, ValueError):
                        record["sources_bodies_missing"] = None
                if residue := agy_sandbox.discard(spec.task_id):
                    record["read_only_boundary_cleanup"] = residue
            _discard_read_only_scratch(record)
            if start_refusal is None and text is not None:
                spec.final_file.write_text(text)
                spec.final_file.chmod(0o600)
                if record.get("advisory_role") is not None:
                    _seal_advisory_result(record, spec.final_file)
            if placed_run is None and record.get("launch_mode") == "scope":
                _record_tasks(record, _read_own_cgroup_task_stats())
            if placed_run is None and start_refusal is None and not cancel_requested:
                final_mem = _read_own_cgroup_memory_stats()
                if final_mem is not None:
                    final_oom = final_mem["oom_kill"]
                    baseline_oom = initial_oom_kill if initial_oom_kill is not None else 0
                    oom_delta = max(0, final_oom - baseline_oom) if final_oom is not None else 0
                    cap_val = record.get("worker_memory_cap_bytes")
                    cap_bytes = cap_val if type(cap_val) is int else final_mem["memory_max_bytes"]
                    status, error = _apply_oom_attribution(
                        record,
                        status,
                        error,
                        oom_kill_delta=oom_delta,
                        cap_bytes=cap_bytes,
                        peak_bytes=final_mem["memory_peak_bytes"],
                        provider_failed=provider_failed and not record_damaged,
                    )
            record["allowance"] = _allowance(record, "finish")
            record.update(
                status=status,
                returncode=returncode,
                error=error,
                usage=None if start_refusal is not None else usage,
                finished_at=store.now(),
                duration_s=round(time.monotonic() - started, 3),
                result_sha256=store.digest(spec.final_file.read_bytes()) if spec.final_file.exists() else None,
            )
            if start_refusal is None and step_usage is not None:
                record["step_usage"] = list(step_usage)
            if sources_calls is not None:
                record["sources_mcp_call_count"] = sources_calls
            if record.get("require_review_verdict") is True:
                record["dispatcher_code"] = _dispatcher_code()
            tree_unproven = "orchestrator" in record and _turn_tree_unproven(record)
            record_lost = False
            if not _peer_only_reader(record):
                record.update(git.snapshot_delivery(spec, record))
            if error and error.startswith("TASK_RECORD_"):
                record.update(worktree_disposition="retained", worktree_disposition_reason="task_record_damaged")
            else:
                _enforce_delivery(record)
                if tree_unproven and record["status"] == "done":
                    cause = ("orchestrator_tree_unproven: the turn's processes were not proven gone before its tree "
                             "was checked")
                    record.update(status="no_deliverable", error=cause, no_deliverable_reason=cause)
            if placed_run is not None:
                _apply_placed_tree_state(record, placed_outcome)
            change_audit.settle(record, spec.worktree, placed=placed_server is not None, drafts=_savant_draft(record))
            if "orchestrator" not in record and (running_children := _running_children(record)):
                # A run that ends while a task it dispatched still runs left that result unconsumed (#12156).
                record["orphaned_child_tasks"] = running_children
            if source:
                record.update(_stream_attestation(source, resolved_model))
            record["provider_pgid"] = child.pid if child else None
            # The removal chokepoint releases a tree only to a finished owner record, so publish it, then
            # settle; wait() reads a terminal record under this lock and never sees the tree mid-removal.
            with store.task_state_lock(path):
                # A cancel arriving during cleanup still decides the run until publication, never after: a
                # published terminal record is never rewritten, and cancel() returns one unchanged. Signals
                # held across the check and the write make publication that exact cutoff (the mask is this
                # thread's; the supervisor runs no other).
                mask = signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM, signal.SIGINT})
                try:
                    if cancel_requested and placed_run is None:
                        # A cancelled or timed-out run's status is not a delivery refusal merged proof answers.
                        record.pop("merged_delivery_recheck_until", None)
                        if _check_scope_runtime_timeout():
                            record.pop("no_deliverable_reason", None)
                            record.update(status="timeout", error="scope RuntimeMaxSec exceeded",
                                          kill_reason="scope_runtime_max_timeout")
                        else:
                            if record.get("kill_reason") == "scope_runtime_max_timeout":
                                record.pop("kill_reason", None)
                            if record["status"] != "cancelled":
                                record.pop("no_deliverable_reason", None)
                                record.update(status="cancelled", error="cancelled by client")
                    # The status is final here: a Savant write run's patch is named only when it settles done.
                    _settle_savant_patch(record, path, draft_fd)
                    if start_refusal is not None and record["status"] in {"failed", "rate_limited"}:
                        record["never_started_reason"] = start_refusal
                        if refusal_reason is not None:
                            record["refusal_reason"] = str(refusal_reason)
                    if (spec.agent == "claude" and record["usage"] is None
                            and record["status"] in {"cancelled", "timeout", "crashed"}):
                        record["usage"] = {"claude_usage_unknown_reason": "interrupted_before_usage_collection"}
                    if transport_warning and record["status"] == "done":
                        record["transport_warning"] = transport_warning
                    if ((children := record.get("orphaned_child_tasks")) and record["status"] != "done"
                            and record.get("kill_reason") not in ("scope_runtime_max_timeout", "worker_runaway")
                            and not str(record.get("error") or "").startswith("orchestrator_orphaned_children:")):
                        record["error"] = f"orphaned_child_tasks: {', '.join(children)}; {record['error']}"
                    if schema_rejection is not None and record["status"] == "failed" and record["error"] == error:
                        record.update(error="review_structured_reply_invalid", schema_rejection_detail=schema_rejection)
                    verdict_record.mark(record)
                    if record.get("worktree_disposition_reason") != "task_record_damaged":
                        record["log_compression"] = {"stdout": "deferred", "stderr": "deferred"}
                    try:
                        store.replace(record, path, require_existing=True)
                    except store.TaskRecordError:
                        store.publish_failed_record(record, path)
                        record_lost = True
                finally:
                    signal.pthread_sigmask(signal.SIG_SETMASK, mask)
                if record.get("worktree_disposition_reason") != "task_record_damaged":
                    _reap_settled(record, patience=SETTLE_PATIENCE)
                try:
                    store.replace(record, path, require_existing=True)
                except store.TaskRecordError:
                    store.publish_failed_record(record, path)
                    record_lost = True
                item_owner.hand_over([record])  # still under the lock, so wait() reads the new owner
            if placed_run is not None:
                if not record_lost:
                    verdict_record.settle(record)
                reconcile_placement(path.parent, placed_run.hands, placed_run.settings,
                                    settled_run=(record["task_id"], record["run_nonce"]))
                if scratch.pending(record):
                    _settle_placed_task_scratch(path, record, placed_run)
            elif not record_lost and not record_damaged and placed_server is None:
                # Outside task_state_lock, before the final stream release.
                from lu_machinery.dispatcher import host_admission

                host_admission.refresh_after_settlement(record["task_id"], record["run_nonce"])
            # A child of a settled turn re-runs that turn's release. The turn's own release stays last.
            if "orchestrator" not in record:
                _release_parent_stream_if_settled(record)
            if not record_lost and placed_run is None:
                verdict_record.settle(record)  # the run is over: no lock, slot or stream waits for GitHub
            if "orchestrator" in record:
                # Last, outside the task-state lock (admission's lock order): nothing may follow the release.
                _release_stream(record, evidence_lost=record_lost or record_damaged
                                or record.get("worktree_disposition_reason") == "task_record_damaged")
        finally:
            if draft_fd is not None:
                os.close(draft_fd)
            signal.signal(signal.SIGTERM, previous_term)
            signal.signal(signal.SIGINT, previous_int)


def _read_only(record: dict | None) -> dict:
    """A record as read, with no settling: what a waiter inside a write boundary sees."""
    if record is None:  # store.read raises for a missing record unless asked not to
        raise ValueError("task record is missing")
    return record


def _read_status_record(task_id: str) -> dict | None:
    """Read a task record with a string status; None when missing, unreadable, or malformed."""
    try:
        loaded = store.read(task_id)
    except (OSError, ValueError):
        return None
    if not isinstance(loaded, dict) or not isinstance(loaded.get("status"), str):
        return None
    return loaded


def _record_repo_id(record: dict) -> str | None:
    """The record's normalized ``repository_id`` slug, unless it conflicts with ``repository``."""
    repo_id = ascii_repo_slug(record.get("repository_id"), strip=False)
    if repo_id is None:
        return None
    repo = record.get("repository")
    if repo is not None and not same_repository(ascii_repo_slug(repo, strip=False), repo_id):
        return None
    return repo_id


def _worktree_head(tree: object) -> str | None:
    """Resolve ``HEAD^{commit}`` of an absolute worktree root; None when unreadable or resolved elsewhere."""
    # Git walks up from a directory that lost its own repository, so the top level it names must be the tree.
    try:
        if not isinstance(tree, str) or not Path(tree).is_absolute():
            raise ValueError("worktree path is not absolute")
        top, head = git._git(
            Path(tree), "rev-parse", "--path-format=absolute", "--show-toplevel", "--verify", "HEAD^{commit}",
            isolate=True,
        ).split("\n")
        if Path(top).resolve(strict=True) != Path(tree).resolve(strict=True):
            raise ValueError("Git resolved another worktree")
        return head
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError):
        return None


def _review_pr_ownership_refusal(record: dict, repo_id: str, caller: str, *, not_owner: str) -> str | None:
    """Require recorded task acceptance of the review's exact repository and PR."""
    repo = ascii_repo_slug(repo_id, strip=False)
    if repo is None:
        return not_owner
    pr_number = record.get("pr")
    if type(pr_number) is not int or pr_number <= 0:
        return not_owner
    from lu_machinery.orchestration import pr_ownership

    try:
        data = pr_ownership.load(pr_ownership.state_path())
        handoff = data["handoffs"].get(pr_ownership.pr_key(repo, pr_number))
        owner = (
            handoff["successor"]
            if isinstance(handoff, dict)
            and not (pr_ownership.decision_custody(handoff) or pr_ownership.keeper_custody(handoff))
            else None
        )
    except (pr_ownership.OwnershipError, OSError, ValueError, KeyError, TypeError, RecursionError):
        return "ownership_state_unavailable"
    return None if owner == caller else not_owner


def _review_head_refusal(record: dict, repo_id: str, seat: str) -> str | None:
    """Confirm on the PR itself that it still has the branch and exact commit this review was admitted for."""
    from lu_machinery.orchestration import pr_ownership

    number, head = record.get("pr"), _text(record.get("pinned_head"))
    if type(number) is not int or number <= 0:
        return f"review_not_of_{seat}_branch"
    try:
        pr = pr_ownership._gh_pr(repo_id, number, fields="number,headRefName,headRefOid,isCrossRepository")
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
        return f"{seat}_head_unavailable"
    if (pr.get("number") != number or pr.get("headRefName") != record.get("review_branch")
            or pr.get("isCrossRepository") is not False):
        return f"review_not_of_{seat}_branch"
    return None if head and pr["headRefOid"] == head else "head_moved"


def _own_child_reply(record: dict, nonce: str | None) -> dict:
    """Return a sealed reply to its authorized caller (#1075, #3414).

    Write workers run outside the write boundary (#619), whose broker no longer hands an author its review's reply,
    and their launch context forbids reading another task's records. So ``wait --reply`` returns the reply (its
    digest checked by the recorder) to a running task in the review's repository, at the reviewed head:
    - the task that ordered the review, whatever the PR's branch is called, or
    - the task that main's ownership ledger names as the PR's owner, whoever ordered the review.
    A T3 Code seat has no task. It, and a turn that holds the stream after it, read through ``_stream_reply``.
    A review of the task's recorded branch is compared with its own worktree, any other with the PR's live head.
    ``--run-nonce`` is required. Bound attempts (#1812) and ordinary read-only children (#3035) use
    ``_direct_child_reply``. Anyone else gets a typed reason, no reply. Opt-in, so plain ``wait`` output stays an
    exact copy of the record (task_record_store.is_identical_copy).
    """
    caller = _text(os.environ.get(ownership.TASK_ID_ENV))
    try:
        t3_seat = seat_parent.caller(os.environ)
    except seat_parent.SeatRefused:
        return {"result_unavailable": "seat_not_proved"}
    if t3_seat is not None or (caller and seat_parent.KEY in record):
        return _stream_reply(record, nonce, t3_seat)
    review_branch = _text(record.get("review_branch"))
    bound = not review_branch and _is_bound_attempt(record)
    ordinary = (record.get("schema_version") == 2 and record.get("mode") == "read-only"
                and not admission.review_typed(record)
                and not any(key in record for key in ("review_branch", "review_attempt", "review_mode", "review_access")))
    if record.get("status") != "done" or not (review_branch or bound or ordinary):
        return {"result_unavailable": "not_a_done_review"}
    parent_id = _text(record.get("parent_task_id"))
    if not caller or not parent_id:
        return {"result_unavailable": "caller_not_parent"}
    if bound or ordinary:
        return _direct_child_reply(record, caller, parent_id, nonce, ordinary=ordinary)
    repo_id = _record_repo_id(record)
    seat, not_owner = ("parent", "review_not_of_parent_branch") if caller == parent_id else ("successor", "caller_not_parent")
    if repo_id is None:
        return {"result_unavailable": not_owner}
    if seat == "successor" and (refusal := _review_pr_ownership_refusal(record, repo_id, caller, not_owner=not_owner)):
        return {"result_unavailable": refusal}
    if nonce is None:
        return {"result_unavailable": "run_nonce_required"}
    holder = _read_status_record(caller)
    if holder is None:
        return {"result_unavailable": f"{seat}_record_unavailable"}
    if holder["status"] not in store.ACTIVE or holder.get("settling_at"):
        return {"result_unavailable": f"{seat}_not_running"}
    if not same_repository(_record_repo_id(holder), repo_id):
        return {"result_unavailable": f"review_not_of_{seat}_branch"}
    recorded = seat == "parent" and review_branch in (holder.get("publish_branch"), holder.get("worktree_branch"))
    if recorded:
        head, pinned_head = _worktree_head(holder.get("worktree_path")), _text(record.get("pinned_head"))
        refusal = "parent_head_unavailable" if head is None else None if head == pinned_head else "head_moved"
    else:
        # A task ID can be used again: only the run that ordered the review, or the PR's owner, may read it.
        ordered = seat == "parent" and _text(holder.get("run_nonce")) and record.get("parent_run_nonce") == holder["run_nonce"]
        refusal = None if ordered or seat == "successor" else _review_pr_ownership_refusal(
            record, repo_id, caller, not_owner=not_owner)
        refusal = refusal or _review_head_refusal(record, repo_id, seat)
    if refusal:
        return {"result_unavailable": refusal}
    from lu_machinery.review import record_cf_verdict as recorder

    try:
        sealed, reply = recorder._task(record["task_id"], store.tasks_dir())
        if not recorded:
            digest = sealed.get("result_sha256")
            if not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                return {"result_unavailable": "result_unreadable: no sealed result digest"}
            if sealed.get("run_nonce") != nonce or digest != record.get("result_sha256"):
                return {"result_unavailable": "result_unreadable: review record changed"}
        return {"result": reply}
    except (recorder.RecordError, OSError, ValueError) as exc:
        return {"result_unavailable": f"result_unreadable: {exc}"[:200]}


def _stream_reply(record: dict, nonce: str | None, seat: seat_parent.Seat | None) -> dict:
    """The sealed reply of any finished run of a stream, for the seat or turn that holds the stream now.

    ``stage-result`` proves the caller and checks the result in the same way. A review of a branch must still name
    the pull request's present commit.
    """
    from lu_machinery.dispatcher import task_inputs

    if nonce is None:
        return {"result_unavailable": "run_nonce_required"}
    try:
        caller = task_inputs.authorize_caller(os.environ, seat=seat)
        reply = task_inputs.verify_source(record["task_id"], nonce, caller=caller, allow_no_changes=True).data
        if record.get("review_branch"):
            repo_id = _record_repo_id(record)
            refusal = "review_not_of_parent_branch" if repo_id is None else _review_head_refusal(record, repo_id, "parent")
            if refusal:
                return {"result_unavailable": refusal}
        return {"result": reply.decode("utf-8")}
    except (OSError, UnicodeDecodeError) as exc:
        return {"result_unavailable": f"result_unreadable: {type(exc).__name__}"}
    except ValueError as exc:
        code = task_inputs.refusal_code(exc)
        return {"result_unavailable": "caller_not_parent" if code == "caller_not_source_starter" else code}


def _is_bound_attempt(record: dict) -> bool:
    """A v2 read-only record that carries the review and attempt ids its dispatch admitted (store.review_binding)."""
    binding = record.get("review_attempt")
    return (record.get("schema_version") == 2 and record.get("mode") == "read-only" and isinstance(binding, dict)
            and all(_text(binding.get(key)) for key in ("review_id", "attempt_id")))


def _direct_child_reply(record: dict, caller: str, parent_id: str, nonce: str | None, *, ordinary: bool) -> dict:
    """A branchless child's sealed reply, for its running parent in the same repository only.

    Admission refuses ``--branch`` and ``--pr`` on a bound attempt, so it has no branch or PR head to match; its
    identity is its admitted review and attempt ids, whose manifest pins every input to the dispatch commit
    (``review_attempt.admit``). Only an ordinary child has a successor path: the running turn whose record lists
    this exact run as adopted. The reply is the exact result bytes, which must hash to the record's
    ``result_sha256``: a missing digest refuses.
    """
    try:
        holder = ownership.placed_parent(caller) or _read_status_record(caller)
    except ValueError:
        holder = None  # a placed caller's run is main's to confirm
    adopted = ordinary and holder is not None and {
        "task_id": record.get("task_id"), "run_nonce": record.get("run_nonce"),
    } in (holder.get(lineage.ADOPTED_CHILDREN_KEY) or [])
    if caller != parent_id and not adopted:
        return {"result_unavailable": "caller_not_parent"}
    if nonce is None:
        return {"result_unavailable": "run_nonce_required"}
    if holder is None:
        return {"result_unavailable": "parent_record_unavailable"}
    if holder["status"] not in store.ACTIVE:
        return {"result_unavailable": "parent_not_running"}
    if adopted:
        if holder.get("settling_at") or record.get("run_nonce") != nonce:
            return {"result_unavailable": "parent_run_mismatch"}
    elif ordinary:
        # A task id can be reused. Only the exact run that dispatched this child may read it.
        parent_nonce = _text(record.get("parent_run_nonce"))
        if (not parent_nonce or holder.get("run_nonce") != parent_nonce or holder.get("task_id") != caller
                or holder.get("settling_at") or not nonce or record.get("run_nonce") != nonce):
            return {"result_unavailable": "parent_run_mismatch"}
    repo_id = _record_repo_id(record)
    if repo_id is None or not same_repository(_record_repo_id(holder), repo_id):
        return {"result_unavailable": "review_not_of_parent_repository"}
    expected = record.get("result_sha256")
    if not isinstance(expected, str) or not re.fullmatch(r"[0-9a-f]{64}", expected):
        return {"result_unavailable": "result_unreadable: no sealed result digest"}
    from lu_machinery.orchestration.task_record_store import task_archive_lock
    from lu_machinery.review import record_cf_verdict as recorder

    root = store.tasks_dir()
    try:
        name = store.record_path(_text(record.get("task_id")) or "").name  # validates the id; ValueError otherwise
        with task_archive_lock(root):  # the record and its reply move to archive/ together
            raw = recorder._hot_or_archived(root, name).with_suffix(".result").read_bytes()
        if hashlib.sha256(raw).hexdigest() != expected:
            return {"result_unavailable": "result_unreadable: terminal_result_digest_mismatch"}
        return {"result": raw.decode("utf-8")}
    except (OSError, ValueError) as exc:
        return {"result_unavailable": f"result_unreadable: {type(exc).__name__}"}


def _reread_run(task_id: str, nonce: str | None, seen: dict) -> dict:
    """Read ``task_id`` again after this reader saw ``seen``; a run moved aside reads as it ended (#2252).

    Pinned readers follow the recorded outcome into history. Only an unpinned reader
    in the gap before the successor's hold can fall back to the last run it saw.
    """
    from lu_machinery.orchestration.dispatch_admission import moved_aside_run

    try:
        current = store.read_for_wait(task_id, nonce)
    except ValueError as exc:
        if nonce is not None or str(exc) != "task not found":
            raise
        current = None
    if current is not None:
        return current
    ended = moved_aside_run(seen) if nonce is None else None
    if ended is None:
        raise ValueError("task not found")
    return ended


def wait(task_id: str, nonce: str | None = None, timeout: float = 0, poll_interval: float = 1, *,
         reply: bool = False, keepalive_interval: float = 0) -> tuple[dict, int]:
    from lu_machinery.dispatcher import prepared_work

    started = time.monotonic()
    deadline = started + timeout if timeout else None
    next_keepalive = started + keepalive_interval if keepalive_interval > 0 else None
    # Inside a write boundary (#423) the task store is read-only and host processes are in another PID namespace,
    # so a waiter there only reads: settling a crashed supervisor stays with the host's own observers.
    # A read-only AGY launch with a Fleet publication target also sets BROKER_ENV, so it only reads
    # and cannot use --reply. AGY account launches use a separate broker. Without BROKER_ENV, --reply
    # stays available and _observe settles only what it can prove from its PID view (#2502).
    inside = bool(os.environ.get(write_boundary.BROKER_ENV))
    seen: dict | None = None
    ticket: dict | None = None
    while True:
        # A start waiting for host capacity has no record that speaks for it yet (#2996).
        queued = None
        if seen is None:
            ticket = queue.waiting(task_id, nonce, ticket)
            queued = {"status": "queued"} if ticket is not None else prepared_work.find_view(task_id, nonce)
        if queued is not None:
            record = queued
        else:
            current = store.read_for_wait(task_id, nonce) if seen is None else _reread_run(task_id, nonce, seen)
            record = seen = _read_only(current) if inside else _observe(current)
        if queued is None and record["status"] not in store.ACTIVE:
            if record.get("schema_version") == 2 and not inside:
                # Crash recovery settles a terminal task under this lock; report it only after that ends.
                with store.task_state_lock(store.record_path(task_id)):
                    current = _reread_run(task_id, nonce, record)
                if current["status"] in store.ACTIVE:
                    seen = current
                    continue  # without a nonce the wait follows the id to a same-id relaunch (#2252)
                record = current
            if _text(record.get("delivery_pr")) and not isinstance(record.get("closeout"), dict):
                reason = None
                if record.get("worktree_disposition") != "removed":
                    reason = _text(record.get("worktree_disposition_reason"))
                record["closeout_missing_reason"] = reason or _text(record.get("merged_delivery_lookup")) or "receipt_unavailable"
            if reply:
                record.update({"result_unavailable": "inside_write_boundary"} if inside
                              else _own_child_reply(record, nonce))
            # A failed closeout leaves cleanup to the driver (full-send step 10), so it fails the wait too.
            return record, 0 if record["status"] == "done" and not _closeout_failed(record) else 1
        now_mono = time.monotonic()
        remaining = deadline - now_mono if deadline is not None else None
        if remaining is not None and remaining <= 0:
            # Only this answer shows the place in line, which takes a read of the whole line.
            return queue.view(ticket) if ticket is not None else record, 124
        if next_keepalive is not None and now_mono >= next_keepalive:
            elapsed = int(now_mono - started)
            print(f"wait keepalive: {task_id} status={record['status']} elapsed={elapsed}s",
                  file=sys.stderr, flush=True)
            next_keepalive = now_mono + keepalive_interval
        sleep_s = poll_interval
        if remaining is not None:
            sleep_s = min(sleep_s, remaining)
        if next_keepalive is not None:
            sleep_s = min(sleep_s, max(0.0, next_keepalive - now_mono))
        time.sleep(max(0.0, sleep_s))


def _mark_client_cancel(task_id: str, run_nonce: str) -> dict | None:
    """Mark the run before signalling and return its state at the mark, serialized with PID publication."""
    path = store.record_path(task_id)
    with store.task_state_lock(path):
        current = store.read(task_id, run_nonce, missing_ok=True)
        if isinstance(current, dict) and current.get("status") in store.ACTIVE:
            current[store.CLIENT_CANCEL_NONCE_KEY] = run_nonce
            store.replace(current, path, require_existing=True)
        return current


def cancel(task_id: str, nonce: str | None = None) -> dict:
    from lu_machinery.orchestration.dispatch_admission import is_admission_hold_record

    record = _observe(store.read(task_id, nonce))
    if record.get("schema_version") != 2:
        raise ValueError("legacy task cancellation belongs to its original supervisor")
    if record["status"] in store.ACTIVE and is_admission_hold_record(record):
        # Serialize with PID publication. The store carries this mark across both the prompt
        # and supervisor writes. Never signal the dispatcher, which still owns setup and cleanup.
        current = _mark_client_cancel(task_id, record["run_nonce"])
        if current is None:
            raise ValueError("task not found")
        if is_admission_hold_record(current):
            return current
        record = current
    if record["status"] in store.ACTIVE:
        if _placed_server(record):
            path = store.record_path(task_id)
            try:
                run = _open_placed_run(path, record)
            except FileNotFoundError:
                _mark_client_cancel(task_id, record["run_nonce"])
                # The supervisor checks this marker before preparing and before committing.
            else:
                run.cancel(record["run_nonce"])
            return wait(task_id, nonce, timeout=10, poll_interval=0.05)[0]
        if not record.get("pid") or not record.get("process_start"):
            raise ValueError("supervisor identity is unavailable; cancellation refused")
        try:
            pidfd = os.pidfd_open(record["pid"])
            try:
                if _identity(record["pid"]) != record["process_start"]:
                    raise ValueError("supervisor identity changed; cancellation refused")
                if isinstance(record.get("run_nonce"), str) and record["run_nonce"]:
                    _mark_client_cancel(task_id, record["run_nonce"])
                signal.pidfd_send_signal(pidfd, signal.SIGTERM)
            finally:
                os.close(pidfd)
        except ProcessLookupError:
            return _observe(record)
        return wait(task_id, nonce, timeout=10, poll_interval=0.05)[0]
    return record


if __name__ == "__main__":
    # Run as -m, this module is __main__; a later `import scripts.dispatcher.worker` (the removal chokepoint's
    # liveness proof) must get this running copy, not a second one loaded from a checkout that has moved since.
    sys.modules.setdefault("lu_machinery.dispatcher.worker", sys.modules[__name__])
    settings = json_depth.load(sys.stdin, max_depth=512)
    supervise(Path(sys.argv[1]), **settings)
