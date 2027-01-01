"""Git cleanup and pull-request reads.

Mounted at /api/git in main.py.

Endpoints:
    GET /api/git/cleanup        Stale branches and removable worktrees
    GET /api/git/cleanup?repo=<fleet repository key>
                                Every branch and worktree of one fleet repository, each with a class
    GET /api/git/pull-requests  Open PRs and merge-queue state per fleet repository
"""

from __future__ import annotations

import asyncio
import bisect
import dataclasses
import os
import re
import subprocess
import threading
import time
import tomllib
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal, TypedDict, TypeGuard, cast

from fastapi import APIRouter, Depends, HTTPException, Response
from fastapi.responses import JSONResponse
from pydantic import AfterValidator, AwareDatetime, BaseModel, Field

from lu_machinery.api.config import monitor_projects
from lu_machinery.common import github_client, json_depth
from lu_machinery.common.git_context import sanitized_git_env
from lu_machinery.common.git_credentials import repository_registry
from lu_machinery.common.task_store_paths import bind_collector_batch, collector_task_batch, read_monitor_task
from lu_machinery.common.task_store_paths import tasks_dir as default_tasks_dir
from lu_machinery.orchestration.fleet_repos import (
    FleetRepo,
    FleetRepoError,
    default_config_path,
    load_fleet_repos,
    resolve_active_fleet_repo,
    resolve_fleet_repo,
)
from lu_machinery.orchestration.task_record_store import (
    candidate_task_record_names,
    locate_task_record,
    task_record_path,
)
from lu_machinery.telemetry import emit

from . import panel_values, snapshot_store
from .delegate_router import _authoritative_task_repository, active_snapshot
from .monitor_context import MonitorContext, get_ctx, resolve_context
from .opsec_sanitize import sanitize_text
from .panel_values import isoformat_z as _isoformat_z
from .state_helpers import (
    cache_get,
    cache_get_or_compute,
    cache_get_or_compute_async,
    cache_get_stored,
    ctx_scoped_ttl_key,
    schedule_cache_refresh,
    swr_route,
)
from .worktrees_router import parse_worktree_list

router = APIRouter(tags=["git"])
_GIT_TIMEOUT_S = 2.0
# A cleanup report runs git per branch and per worktree; branches move slowly.
GIT_CLEANUP_TTL_S = 60.0





def _json_text(value: str) -> str:
    """``value`` with each byte that is not UTF-8 spelled as a backslash, ``x`` and two hex digits.

    Names and paths are read from git losslessly (``surrogateescape``), and a lone
    surrogate cannot be written as JSON. The spelling keeps the exact bytes visible.
    """
    return value.encode("utf-8", "surrogateescape").decode("utf-8", "backslashreplace")


# A name or path git printed, as the report shows it; the same text for UTF-8 data.
GitText = Annotated[str, AfterValidator(_json_text)]


class StaleBranch(BaseModel):
    name: GitText
    upstream_gone: bool
    fully_merged_to_main: bool
    last_commit_sha: str
    last_commit_date: str
    committer: GitText


class Worktree(BaseModel):
    path: GitText
    branch: GitText
    clean: bool | None = None
    upstream_gone: bool | None = None
    fully_merged_to_main: bool | None = None
    disk_bytes: int | None = None
    reason: str


class CleanupReport(BaseModel):
    stale_branches: list[StaleBranch]
    removable_worktrees: list[Worktree]
    protected_worktrees: list[Worktree]
    total_reclaimable_bytes: int
    computed_at: str
    performance_ms: float
    # Set only when git could not list the branches or worktrees: the lists are then empty because the
    # read failed, not because nothing is stale.
    availability: str | None = None
    error: str | None = None


def _git_dir_options(cwd: Path) -> list[str]:
    git_path = cwd / ".git"
    if git_path.is_file():
        # As git reads a gitfile: bytes, ``gitdir: `` then the path, only the trailing CR and LF removed
        # (a path may end in any other character, even a Unicode space).
        line = git_path.read_bytes().decode("utf-8", "surrogateescape").rstrip("\r\n")
        if line.startswith("gitdir: "):
            raw_git_dir = Path(line.removeprefix("gitdir: "))
            git_dir = raw_git_dir if raw_git_dir.is_absolute() else cwd / raw_git_dir
            return [f"--git-dir={git_dir}", f"--work-tree={cwd}"]
    if git_path.is_dir():
        return [f"--git-dir={git_path}", f"--work-tree={cwd}"]
    return []


def _decode(data: bytes) -> str:
    return data.decode("utf-8", "surrogateescape")


def _run_git(
    args: list[str],
    *,
    cwd: Path,
    input_text: str | None = None,
    timeout_s: float = _GIT_TIMEOUT_S,
) -> tuple[int, str, str]:
    """Run git; the output is read as bytes and decoded losslessly (``surrogateescape``).

    A name or path that is not UTF-8 keeps its exact bytes, and a carriage return is not turned into a newline.
    """
    try:
        env = sanitized_git_env()
        proc = subprocess.run(
            ["git", "--no-optional-locks", *_git_dir_options(cwd), *args],
            cwd=cwd,
            env=env,
            input=None if input_text is None else input_text.encode("utf-8", "surrogateescape"),
            capture_output=True,
            timeout=timeout_s,
            check=False,
        )
        return proc.returncode, _decode(proc.stdout), _decode(proc.stderr)
    except subprocess.TimeoutExpired as exc:
        return 124, "", f"TimeoutExpired after {exc.timeout}s"
    except (FileNotFoundError, PermissionError, OSError, AssertionError) as exc:
        # AssertionError covers the OPSEC sweep's denied-subprocess backstop
        # so /api/git/* can degrade to the documented git-unavailable shape
        # without a router-local _run_git monkeypatch seam (#7269 step 8).
        return 127, "", f"{type(exc).__name__}: {exc}"


# Fields of ``git for-each-ref`` per local branch, NUL-separated.
_BRANCH_FIELDS = "%00".join((
    "%(refname:short)", "%(upstream:short)", "%(upstream:track)",
    "%(objectname:short)", "%(committerdate:unix)", "%(committername)", "%(objectname)",
))


def _list_local_branches(cwd: Path) -> list[dict[str, Any]] | None:
    """The local branches, or ``None`` when git cannot list them (never an empty list for a failed read)."""
    code, stdout, _stderr = _run_git(["for-each-ref", f"--format={_BRANCH_FIELDS}", "refs/heads"], cwd=cwd)
    if code != 0:
        return None

    branches: list[dict[str, Any]] = []
    # ``split("\n")``, not ``splitlines()``: a name may hold a character that one splits on (U+2028, U+0085).
    for line in stdout.split("\n"):
        parts = line.split("\x00")
        if len(parts) != 7:
            continue
        name, upstream, upstream_track, sha, timestamp, committer, full_sha = parts
        try:
            committed_at = datetime.fromtimestamp(int(timestamp), UTC)
            last_commit_date = _isoformat_z(committed_at)
        except (OSError, ValueError):
            last_commit_date = ""
        branches.append({
            "name": name,
            "upstream_gone": bool(upstream and "gone" in upstream_track.lower()),
            "last_commit_sha": sha,
            "last_commit_date": last_commit_date,
            "committer": committer,
            "_full_sha": full_sha,
        })
    return branches


def _list_worktrees(cwd: Path) -> list[dict[str, Any]] | None:
    """The worktrees, or ``None`` when git cannot list them (never an empty list for a failed read)."""
    code, stdout, _stderr = _run_git(["worktree", "list", "--porcelain"], cwd=cwd)
    return parse_worktree_list(stdout) if code == 0 else None


# Parallel git processes for the per-branch and per-worktree probes.
_GIT_WORKERS = min(16, os.cpu_count() or 1)
# ``git cherry`` answers depend only on the two tips. Keep the answers for the
# current ``main`` tip so a cleanup report runs cherry only for moved branches.
# repository -> (main tip, {(branch, branch tip): fully merged}). Only an answer
# about that exact pair of commits is kept.
_merged_memo: dict[str, tuple[str, dict[tuple[str, str], bool]]] = {}
_RECORD = "\x01"
_TipKey = tuple[str, str]
# git hashes a path's bytes with its whitespace removed; mirror that on the bytes, over-removing
# any ASCII whitespace, so a path the hash cannot tell apart is never told apart here either.
_ASCII_WHITESPACE = b" \t\n\v\f\r"
_PathSet = frozenset[bytes] | None


def _log_records(args: list[str], cwd: Path) -> list[tuple[list[str], _PathSet]] | None:
    """``(hash and parents, hashed paths)`` per commit of ``git log --name-only``; ``None`` if git failed.

    The paths are spelled as git hashes them. A commit with a path git quotes (a
    control character, quote or backslash in the name) has no sure spelling: its path set is ``None``.
    A path that is not UTF-8 keeps its exact bytes (``_run_git`` reads losslessly), so
    whitespace removal and comparison act on the bytes git hashes.
    """
    code, stdout, _stderr = _run_git(
        ["-c", "core.quotePath=false", "log", "--root", "--no-renames", "--name-only",
         f"--format={_RECORD}%H %P", *args], cwd=cwd)
    if code != 0:
        return None
    records: list[tuple[list[str], _PathSet]] = []
    for chunk in stdout.split(_RECORD)[1:]:
        head, _, listing = chunk.partition("\n")
        names = [line for line in listing.split("\n") if line]
        quoted = any(name.startswith('"') for name in names)
        records.append((head.split(), None if quoted else frozenset(
            name.encode("utf-8", "surrogateescape").translate(None, _ASCII_WHITESPACE) for name in names)))
    return records


def _decide_without_cherry(keys: list[_TipKey], main: str, cwd: Path) -> dict[_TipKey, bool]:
    """Answers ``git cherry`` would give, for the branches two cheap facts settle; the rest are left out.

    * Every commit of the branch is in ``main``: cherry lists nothing, so merged.
    * A commit of the branch changes a set of paths no commit of ``main`` that the
      branch lacks changes: equal patch ids need equal paths, so cherry lists it
      with ``+`` and the branch is not merged.

    Everything else (a path set ``main`` also changed, an empty commit, an
    unreadable path, a branch without a tip, any git failure) stays with
    ``git cherry``, so a doubtful branch is never decided here. A few ``git log``
    runs replace one cherry run per branch, which re-reads ``main`` back to the
    branch's fork point each time.
    """
    tips = [tip for _name, tip in keys if tip]
    if not tips:
        return {}

    def main_commits() -> list[tuple[list[str], _PathSet]] | None:
        code, stdout, _stderr = _run_git(["merge-base", "--octopus", main, *tips], cwd=cwd)
        common = stdout.split() if code == 0 else []
        if not common:
            return None
        # Every branch holds ``common``, so ``main`` minus it holds each branch's own ``main`` commits.
        # Equal slices of that range are read in parallel; their order is the log's order.
        range_args = ["--no-merges", main, "--not", *common]
        code, stdout, _stderr = _run_git(["rev-list", "--count", *range_args], cwd=cwd)
        if code != 0 or not stdout.strip().isdigit():
            return None
        step = -(-int(stdout) // _GIT_WORKERS) or 1
        with ThreadPoolExecutor(max_workers=_GIT_WORKERS) as slices:
            parts = list(slices.map(
                lambda skip: _log_records([f"--skip={skip}", f"--max-count={step}", *range_args], cwd),
                range(0, int(stdout), step)))
        return None if any(part is None for part in parts) else [record for part in parts for record in part or []]

    with ThreadPoolExecutor(max_workers=2) as pool:
        main_future = pool.submit(main_commits)
        branch_log = _log_records([*tips, "--not", main], cwd)
        main_log = main_future.result()
    if branch_log is None or main_log is None:
        return {}
    main_paths = {paths for _hash, paths in main_log}
    # A ``main`` commit with an unreadable path set might match any branch commit.
    can_exclude = None not in main_paths
    commits = {head[0]: (head[1:], paths) for head, paths in branch_log}
    decided: dict[_TipKey, bool] = {}
    for key in keys:
        if not key[1]:
            continue
        # The branch's own commits: those reachable from its tip without entering ``main``.
        own: set[str] = set()
        pending = [key[1]]
        while pending:
            commit = pending.pop()
            if commit in commits and commit not in own:
                own.add(commit)
                pending.extend(commits[commit][0])
        if not own:
            decided[key] = True
            continue
        # Cherry skips merge commits.
        paths = [commits[commit][1] for commit in own if len(commits[commit][0]) < 2]
        if can_exclude and paths and all(paths) and any(changed not in main_paths for changed in paths):
            decided[key] = False
    return decided


def _resolve_main(cwd: Path) -> str:
    """The commit ``main`` names, or ``""`` when it names none."""
    code, stdout, _stderr = _run_git(["rev-parse", "--verify", "--quiet", "main^{commit}"], cwd=cwd)
    return stdout.strip() if code == 0 else ""


def _branches_merged_to_main(
    branches: list[dict[str, Any]], cwd: Path, main_sha: str | None = None,
) -> dict[str, bool]:
    """``fully_merged_to_main`` per branch name, reusing answers for unchanged tips."""
    if main_sha is None:
        main_sha = _resolve_main(cwd)
    memo_main, previous = _merged_memo.get(str(cwd), ("", {}))
    if not main_sha or memo_main != main_sha:
        previous = {}
    answers: dict[_TipKey, bool] = {}
    missing: list[_TipKey] = []
    for branch in branches:
        key = (branch["name"], branch.get("_full_sha") or "")
        if key[1] and key in previous:
            answers[key] = previous[key]
        else:
            missing.append(key)
    known = dict(answers)

    # Only an answer about those exact commits is kept, so a ref moving mid-scan
    # cannot file one commit's answer under another.
    decided = _decide_without_cherry(missing, main_sha, cwd) if main_sha and missing else {}
    answers.update(decided)
    known.update(decided)
    asked = [key for key in missing if key not in decided]

    def ask(key: _TipKey) -> tuple[bool, bool]:
        name, tip = key
        return _merged_to_main_answer(name, cwd, main=main_sha or "main", tip=tip or None)

    with ThreadPoolExecutor(max_workers=_GIT_WORKERS) as pool:
        computed = list(pool.map(ask, asked))
    for key, (merged, cacheable) in zip(asked, computed, strict=True):
        answers[key] = merged
        if cacheable and key[1]:
            known[key] = merged
    if main_sha:
        # A moved ``main`` replaces every earlier answer for this repository.
        _merged_memo[str(cwd)] = (main_sha, {key: value for key, value in known.items() if key[1]})
    return {name: value for (name, _tip), value in answers.items()}


def _merged_to_main_answer(branch: str, cwd: Path, *, main: str = "main", tip: str | None = None) -> tuple[bool, bool]:
    """``(fully merged, cacheable)`` for ``branch`` (at ``tip`` when given) against ``main``.

    Only a ``git cherry`` answer about those exact commits is cacheable. After
    cherry fails, the ancestry fallback answers for this report only: it cannot
    see patch-equivalent commits, so its "not merged" must not hide a later
    cherry answer. When git cannot say, the branch reads as not merged (never
    removable).
    """
    code, stdout, _stderr = _run_git(["cherry", main, tip or branch], cwd=cwd)
    if code == 0:
        lines = [line.strip() for line in stdout.splitlines() if line.strip()]
        return all(line.startswith("-") for line in lines), True

    code, stdout, _stderr = _run_git(["branch", "--merged", main, "--format=%(refname:short)"], cwd=cwd)
    if code != 0:
        return False, False
    # Split on newlines only and keep each name exactly: a ref may end in, or hold, any Unicode space.
    return branch in {line for line in stdout.split("\n") if line}, False


def _is_worktree_clean(path: Path) -> bool:
    code, stdout, _stderr = _run_git(["status", "--porcelain"], cwd=path)
    return code == 0 and not stdout.strip()


def _disk_bytes(path: Path) -> int | None:
    try:
        proc = subprocess.run(
            ["du", "-sk", str(path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="surrogateescape",
            timeout=_GIT_TIMEOUT_S,
            check=False,
        )
    except (subprocess.TimeoutExpired, FileNotFoundError, PermissionError, OSError, AssertionError):
        return None
    if proc.returncode != 0:
        return None
    first = proc.stdout.split(maxsplit=1)[0] if proc.stdout.split() else ""
    try:
        return int(first) * 1024
    except ValueError:
        return None


def _clean_and_size(path: Path) -> tuple[bool, int | None]:
    """``(clean, disk bytes)`` for one worktree; the size is read only for a clean one."""
    clean = _is_worktree_clean(path)
    return clean, (_disk_bytes(path) if clean else None)


def _task_run(path: Path, tasks_dir: Path, repos: dict[str, FleetRepo] | None = None) -> dict[str, Any] | None:
    """The fields of one task record the reports use, or None when it cannot be read.

    ``repository`` is the record's authoritative repository (None when missing or conflicting); ``public``
    is the telemetry visibility rule (:func:`emit.record_visibility`) against ``repos``, False without them.
    """
    try:
        payload = read_monitor_task(path, tasks_dir=tasks_dir, retain=False)
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(payload, dict):
        return None
    task_id = payload.get("task_id")

    def text(name: str) -> str | None:
        value = payload.get(name)
        return value if isinstance(value, str) and value else None

    return {"stem": path.stem, "task_id": task_id if isinstance(task_id, str) and task_id else None,
            "status": text("status"), "ticket": emit.ticket_reference(payload.get("ticket")),
            "branches": {branch for branch in (text("worktree_branch"), text("publish_branch")) if branch},
            "worktree_path": text("worktree_path"),
            "repository": _authoritative_task_repository(payload),
            "public": repos is not None and emit.record_visibility(payload, repos) == emit.PUBLIC}


def _task_record_names(tasks_dir: Path) -> list[str] | None:
    """The sorted ``*.json`` names in the task store, or ``None`` when it cannot be listed."""
    try:
        batch = collector_task_batch(tasks_dir)
        if batch is not None:
            listing = batch.directories()[tasks_dir]
            return None if tasks_dir in listing.failures else [path.name for path in listing.files]
        return sorted(name for name in os.listdir(tasks_dir) if name.endswith(".json"))
    except OSError:
        return None


def _task_runs(
    tasks_dir: Path, candidates: set[str], names: list[str] | None = None, repos: dict[str, FleetRepo] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """The hot-store records (:func:`_task_run`) of each of the ``candidates`` that has any, oldest name first.

    Dispatch writes a task's record as ``<id>.json`` (``task_record_path``), and a
    re-dispatch archives the old one beside it, so a task's own record is found by
    that file name and its embedded id is checked. A record kept under another file
    name is never consulted: reading every record's embedded id costs about 8.5 s
    on a store of 15,000 records, and a report is a directory listing and a handful
    of cached record reads instead.
    """
    if not candidates:
        return {}
    names = names if names is not None else _task_record_names(tasks_dir)
    if names is None:
        return {}
    runs: dict[str, list[dict[str, Any]]] = {}
    for task_id in candidates:
        prefix = task_record_path(Path(), task_id).stem
        # The sorted names that start with the prefix are one run; a scan of every name per candidate
        # costs seconds on a store of 15,000 records when a report asks about a thousand branches.
        first = bisect.bisect_left(names, prefix)
        last = first
        while last < len(names) and names[last].startswith(prefix):
            last += 1
        located = candidate_task_record_names(task_id, names[first:last])
        # A record names the candidate by its file name or its embedded id.
        found = [run for name in located if (run := _task_run(tasks_dir / name, tasks_dir, repos)) is not None
                 and task_id in (run["stem"], run["task_id"])]
        if found:
            runs[task_id] = found
    return runs


def _running(runs: dict[str, list[dict[str, Any]]]) -> set[str]:
    """The task ids of ``runs`` that a running record names."""
    return {task_id for task_id, found in runs.items() if any(run["status"] == "running" for run in found)}


def _active_task_ids(tasks_dir: Path, candidates: set[str], names: list[str] | None = None) -> set[str]:
    """The ``candidates`` that a running task record in the hot store names (see :func:`_task_runs`)."""
    return _running(_task_runs(tasks_dir, candidates, names))


def _attributed_task(runs: dict[str, list[dict[str, Any]]], ids: set[str], *,
                     branch: str | None, path: str | None = None) -> dict[str, Any] | None:
    """The task in the repository's ``runs`` whose branch or worktree path names this entry.
    Among the ``ids`` to look at, the hot record (``<id>.json``) wins over an archived one. None when no
    record names the entry.

    The id and ticket are shown only for a record public by :func:`emit.record_visibility` (the rule the
    routing view applies); ``issue_ticket`` says whether the record names an issue, so a withheld ticket
    still counts as a link."""
    matches = [run for task_id in sorted(ids) for run in runs.get(task_id, ())
               if (branch is not None and branch in run["branches"]) or (path is not None and path == run["worktree_path"])]
    if not matches:
        return None
    run = max(matches, key=lambda item: (item["stem"] == item["task_id"], item["stem"]))
    return {"id": (run["task_id"] or run["stem"]) if run["public"] else None, "status": run["status"],
            "ticket": run["ticket"] if run["public"] else None, "issue_ticket": run["ticket"] not in (None, "none")}


def _dispatch_task_ids(path: Path) -> set[str]:
    """Task ids a ``.worktrees/dispatch/**`` checkout can belong to; empty for any other path."""
    parts = path.parts
    ids: set[str] = set()
    for idx in range(len(parts) - 2):
        if parts[idx] == ".worktrees" and parts[idx + 1] == "dispatch":
            ids.update((parts[idx + 3] if len(parts) > idx + 3 else path.name, path.name))
    return ids


def _worktree_task_ids(worktrees: list[dict[str, Any]] | None) -> dict[str, set[str]]:
    return {path: _dispatch_task_ids(Path(path)) for record in worktrees or [] if (path := record.get("path"))}


def _list_worktrees_and_active_ids(project_root: Path, tasks_dir: Path) -> tuple[list[dict[str, Any]] | None, set[str]]:
    worktrees = _list_worktrees(project_root)
    candidates = {task_id for ids in _worktree_task_ids(worktrees).values() for task_id in ids}
    return worktrees, _active_task_ids(tasks_dir, candidates)


def _protected_worktree_paths(worktrees: list[dict[str, Any]] | None) -> dict[str, str]:
    protected = {}
    for index, record in enumerate(worktrees or []):
        if not (path := record.get("path")):
            continue
        # Git lists the primary checkout first, even when invoked from a linked worktree.
        if index == 0:
            protected[path] = "primary checkout"
        elif "interactive" in Path(path).name:
            protected[path] = "interactive session (contains 'interactive' in path)"
    return protected


def _display_worktree_path(path: Path, project_root: Path) -> str:
    try:
        return path.relative_to(project_root).as_posix()
    except ValueError:
        return str(path)


def _worktree_reason(upstream_gone: bool, fully_merged_to_main: bool, clean: bool) -> str:
    reasons: list[str] = []
    if upstream_gone:
        reasons.append("upstream gone")
    if fully_merged_to_main:
        reasons.append("fully merged to main")
    if clean:
        reasons.append("working tree clean")
    return ", ".join(reasons)


def compute_git_cleanup(project_root: Path | None = None, *, tasks_dir: Path | None = None) -> CleanupReport:
    """The stale branches and removable worktrees; ``availability`` is ``unavailable`` (with ``error``) and the
    lists are empty when git could not list the branches or worktrees."""
    if project_root is None:
        project_root = resolve_context().roots.live_repo_root
    records = tasks_dir if tasks_dir is not None else default_tasks_dir()

    started = time.perf_counter()
    computed_at = _isoformat_z(datetime.now(UTC))
    # Worktrees, their protection and the ``main`` commit read independently of the branch list.
    with ThreadPoolExecutor(max_workers=2) as pool:
        worktree_future = pool.submit(bind_collector_batch(_list_worktrees_and_active_ids), project_root, records)
        main_future = pool.submit(_resolve_main, project_root)
        branches = _list_local_branches(project_root)
        main_sha = main_future.result()
        merged = _branches_merged_to_main(branches, project_root, main_sha) if branches is not None else {}
        worktrees, active_task_ids = worktree_future.result()
    if branches is None or worktrees is None:
        return CleanupReport(
            stale_branches=[], removable_worktrees=[], protected_worktrees=[], total_reclaimable_bytes=0,
            computed_at=computed_at, performance_ms=round((time.perf_counter() - started) * 1000, 2),
            availability="unavailable", error="git_unreadable")
    checked_out_branches = {
        record["branch"]
        for record in worktrees
        if record.get("branch")
    }

    branches_by_name = {branch["name"]: branch for branch in branches}
    stale_branches: list[StaleBranch] = []
    for branch in branches:
        name = branch["name"]
        if name == "main" or name.startswith("origin/") or name in checked_out_branches:
            continue
        if branch["upstream_gone"] or merged[name]:
            state = {key: value for key, value in branch.items() if key != "_full_sha"}
            stale_branches.append(StaleBranch(**state, fully_merged_to_main=merged[name]))

    protected_worktrees: list[Worktree] = []
    protected_paths = _protected_worktree_paths(worktrees)
    # (path, display path, branch, upstream gone, fully merged) of each worktree that may be removable.
    candidates: list[tuple[Path, str, str, bool, bool]] = []
    for index, record in enumerate(worktrees):
        raw_path = record.get("path")
        if not raw_path:
            continue
        path = Path(raw_path)
        checked_out = record.get("branch") or "(detached HEAD)"
        try:
            serving = path.resolve() == project_root.resolve()
        except OSError:
            serving = False
        display_path = str(path) if serving else _display_worktree_path(path, project_root)

        reason = protected_paths.get(raw_path)
        if serving and index != 0:
            reason = "Monitor checkout"
        if reason is None and _dispatch_task_ids(path) & active_task_ids:
            reason = "active dispatch (matches .worktrees/dispatch/**)"
        if reason is not None:
            protected_worktrees.append(Worktree(path=display_path, branch=checked_out, reason=reason))
            continue

        worktree_state = branches_by_name.get(checked_out)
        if worktree_state is None:
            continue
        upstream_gone = bool(worktree_state["upstream_gone"])
        fully_merged = merged[checked_out]
        if upstream_gone or fully_merged:
            candidates.append((path, display_path, checked_out, upstream_gone, fully_merged))

    with ThreadPoolExecutor(max_workers=_GIT_WORKERS) as pool:
        probes = list(pool.map(_clean_and_size, (candidate[0] for candidate in candidates)))
    removable_worktrees = [
        Worktree(
            path=display_path,
            branch=branch,
            clean=clean,
            upstream_gone=upstream_gone,
            fully_merged_to_main=fully_merged,
            disk_bytes=disk_bytes,
            reason=_worktree_reason(upstream_gone, fully_merged, clean),
        )
        for (_path, display_path, branch, upstream_gone, fully_merged), (clean, disk_bytes)
        in zip(candidates, probes, strict=True)
        if clean
    ]

    total_reclaimable_bytes = sum(
        item.disk_bytes for item in removable_worktrees if item.disk_bytes is not None
    )
    return CleanupReport(
        stale_branches=stale_branches,
        removable_worktrees=removable_worktrees,
        protected_worktrees=protected_worktrees,
        total_reclaimable_bytes=total_reclaimable_bytes,
        computed_at=computed_at,
        performance_ms=round((time.perf_counter() - started) * 1000, 2),
    )


# --- Per-repository leftovers (GET /api/git/cleanup?repo=<fleet repository key>) ---------------------
#
# Lists a fleet repository's local branches, live remote branches and worktrees with one class each, so
# the PR steward can see what a merged PR left behind. Reads only: git for the local state, GitHub for the
# pull requests and the remote heads. A PR is matched to a branch by its tip (the PR's head commit) first
# and by the branch name second; the issue is derived from the PR's closing references or the branch name
# and never stored. A read that fails is reported as unavailable, never as an empty list or a zero.

LEFTOVERS_TTL_S = 120.0
LEFTOVERS_GITHUB_REFRESH_S = 15 * 60.0
CLASS_PROTECTED = "protected"
CLASS_RUNNING = "running task"
CLASS_OPEN = "open PR"
CLASS_MERGED = "merged"
CLASS_CLOSED = "closed"
CLASS_NO_PR = "no-PR"
# A row whose class a failed read leaves undecided; it is never counted as a leftover or as clean.
CLASS_UNKNOWN = "unknown"
CLASSES = (CLASS_PROTECTED, CLASS_RUNNING, CLASS_OPEN, CLASS_MERGED, CLASS_CLOSED, CLASS_NO_PR, CLASS_UNKNOWN)
# The classes whose entries the ``no_issue_link`` count looks at.
_LINKABLE = frozenset({CLASS_OPEN, CLASS_MERGED, CLASS_CLOSED, CLASS_NO_PR})
_LEFTOVER_CLASSES = (CLASS_MERGED, CLASS_CLOSED, CLASS_NO_PR)
OPEN_ISSUE_STALE_DAYS = 14
NO_PR_STALE_DAYS = 7
WORKTREE_IDLE_HOURS = 24
_GRAPHQL_TIMEOUT_S = 30.0
_PAGE_SIZE = 100
# 100,000 pull requests or branches: past this the read is refused, never cut short.
_PAGE_LIMIT = 1000
# A refresh of the index re-reads pull requests updated this long before the newest one it holds.
_PR_REFRESH_OVERLAP_S = 300
_PR_STATES = {"OPEN": "open", "MERGED": "merged", "CLOSED": "closed"}
_SHA = re.compile(r"[0-9a-f]{40}", re.ASCII)
_ISSUE_IN_BRANCH = re.compile(r"(?:issue-)?([0-9]{1,7})(?:-|$)", re.ASCII)
_ORIGIN_PREFIXES = ("https://github.com/", "ssh://git@github.com/", "git@github.com:")

_PR_QUERY = (
    "query($owner: String!, $name: String!, $after: String, $field: IssueOrderField!, $direction: OrderDirection!) {"
    " repository(owner: $owner, name: $name) {"
    f" pullRequests(states: [OPEN, MERGED, CLOSED], first: {_PAGE_SIZE}, after: $after,"
    " orderBy: {field: $field, direction: $direction}) { totalCount pageInfo { hasNextPage endCursor }"
    " nodes { number state headRefName headRefOid updatedAt closingIssuesReferences(first: 10) { nodes { number } } } } } }"
)
_REFS_QUERY = (
    "query($owner: String!, $name: String!, $after: String, $issueCutoff: DateTime!) {"
    " repository(owner: $owner, name: $name) {"
    " defaultBranchRef { name } pullRequests(states: [OPEN]) { totalCount } issues(states: [OPEN]) { totalCount }"
    " recentlyUpdatedIssues: issues(states: [OPEN], filterBy: {since: $issueCutoff}) { totalCount }"
    f" refs(refPrefix: \"refs/heads/\", first: {_PAGE_SIZE}, after: $after) {{"
    " totalCount pageInfo { hasNextPage endCursor } nodes { name target { oid ... on Commit { committedDate } } } } } }"
)


class _ReadFailed(Exception):
    """A GitHub read failed; ``reason`` is a stable code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _graphql(cwd: Path, query: str, **variables: str) -> dict[str, Any]:
    """One GitHub GraphQL read; ``data`` of the answer, or ``_ReadFailed``."""
    args = ["gh", "api", "graphql", "-f", f"query={query}"]
    for name, value in variables.items():
        args += ["-f", f"{name}={value}"]
    try:
        proc = github_client.run(args, cwd=cwd, capture_output=True, text=True, timeout=_GRAPHQL_TIMEOUT_S, check=False)
    except subprocess.TimeoutExpired:
        raise _ReadFailed("github_timeout") from None
    except github_client.GitHubRateLimited:
        raise _ReadFailed("github_rate_limited") from None
    except OSError:
        raise _ReadFailed("github_unavailable") from None
    try:
        document = json_depth.loads(proc.stdout or "", max_depth=512)
    except (ValueError, RecursionError):
        raise _ReadFailed("github_unavailable" if proc.returncode != 0 else "github_invalid_response") from None
    data = document.get("data") if isinstance(document, dict) else None
    if proc.returncode != 0 or not isinstance(data, dict) or document.get("errors"):
        raise _ReadFailed("github_unavailable" if proc.returncode != 0 else "github_invalid_response")
    return data


def _connection(data: dict[str, Any], name: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """``(repository, repository.<name> connection)`` of an answer, or ``_ReadFailed``."""
    repository = data.get("repository")
    connection = repository.get(name) if isinstance(repository, dict) else None
    if not isinstance(repository, dict) or not isinstance(connection, dict):
        raise _ReadFailed("github_invalid_response")
    info = connection.get("pageInfo")
    if (not isinstance(info, dict) or type(info.get("hasNextPage")) is not bool
            or not isinstance(connection.get("nodes"), list) or type(connection.get("totalCount")) is not int):
        raise _ReadFailed("github_invalid_response")
    return repository, connection


def _pages(
    cwd: Path, query: str, connection_name: str, owner: str, name: str,
    *, after: str | None = None, pages_read: int = 0, **filters: str,
) -> Iterator[tuple[dict[str, Any], dict[str, Any]]]:
    """Each page's ``(repository, connection)``, in GitHub's order, up to the page limit."""
    for _ in range(pages_read, _PAGE_LIMIT):
        variables = {"owner": owner, "name": name, **filters}
        if after:
            variables["after"] = after
        repository, connection = _connection(_graphql(cwd, query, **variables), connection_name)
        after = connection["pageInfo"].get("endCursor")
        if connection["pageInfo"]["hasNextPage"] and (not isinstance(after, str) or not after):
            raise _ReadFailed("github_invalid_response")
        yield repository, connection
        if not connection["pageInfo"]["hasNextPage"]:
            return
    raise _ReadFailed("page_limit")


def _pull_request_record(node: object) -> dict[str, Any]:
    """The fields of one PR node the report needs, or ``_ReadFailed`` for a node that lacks them."""
    if not isinstance(node, dict):
        raise _ReadFailed("github_invalid_response")
    number, head, oid = node.get("number"), node.get("headRefName"), node.get("headRefOid")
    state, updated = _PR_STATES.get(node.get("state")), node.get("updatedAt")  # type: ignore[arg-type]
    closing = node.get("closingIssuesReferences")
    closing_nodes = closing.get("nodes") if isinstance(closing, dict) else None
    if (type(number) is not int or number < 1 or state is None or not isinstance(head, str)
            or not (oid is None or (isinstance(oid, str) and _SHA.fullmatch(oid))) or not isinstance(updated, str)
            or not panel_values.timestamp(updated)
            or not isinstance(closing_nodes, list)
            or not all(isinstance(item, dict) and type(item.get("number")) is int for item in closing_nodes)):
        raise _ReadFailed("github_invalid_response")
    return {"number": number, "state": state, "head_ref": head, "head_sha": oid, "updated_at": updated,
            "issues": sorted(item["number"] for item in closing_nodes)}


@dataclass
class _PrIndex:
    """Every PR of one repository by number. Disk rows stay unpublished until refreshed.

    The published fields (everything but ``lock``) change together under ``state``, and ``rows`` is replaced
    whole, never edited in place, so a report reads one consistent snapshot while a fill or refresh runs.
    """

    rows: dict[int, dict[str, Any]] = dataclasses.field(default_factory=dict)
    ready: bool = False  # a full read finished
    complete: bool = False  # the rows are exactly GitHub's count of PRs
    total: int | None = None
    newest: str = ""
    as_of: str | None = None
    refreshed_at: float = 0.0
    filling: bool = False
    failure: str | None = None
    retry_at: float = 0.0  # the next fill of an index that never became ready
    refill_at: float = 0.0  # the next full re-read of an index that is ready but not complete
    lock: threading.Lock = dataclasses.field(default_factory=threading.Lock)  # held while reading GitHub
    state: threading.Lock = dataclasses.field(default_factory=threading.Lock)  # guards the published fields


# slug (lowercased) -> index. In-process, like ``_merged_memo``.
_pr_indexes: dict[str, _PrIndex] = {}
_pr_indexes_lock = threading.Lock()
_full_read_lock = threading.Lock()


class _SavedPr(TypedDict):
    number: Annotated[int, Field(gt=0)]
    state: Literal["open", "merged", "closed"]
    head_ref: str
    head_sha: Annotated[str, Field(pattern=r"^[0-9a-f]{40}$")] | None
    updated_at: str
    issues: list[int]


class _Checkpoint(BaseModel):
    version: Literal["pr-index-v1"]
    slug: str
    rows: list[_SavedPr]
    after: Annotated[str, Field(min_length=1)] | None
    pages: Annotated[int, Field(ge=0, lt=_PAGE_LIMIT)]
    watermark: AwareDatetime


def _checkpoint_path(slug: str, ctx: MonitorContext | None) -> Path:
    return snapshot_store.snapshot_dir(resolve_context(ctx)) / f"pr-index.{slug.lower().replace('/', '.')}.json"


def _load_checkpoint(path: Path, slug: str) -> _Checkpoint | None:
    try:
        saved = _Checkpoint.model_validate_json(path.read_bytes(), strict=True)
        if (saved.slug == slug.lower() and saved.watermark.year > 1 and bool(saved.after) == bool(saved.pages)
                and all(panel_values.timestamp(row["updated_at"]) for row in saved.rows)):
            return saved
    except (ValueError, OSError):
        pass
    return None


def _save_checkpoint(path: Path, slug: str, rows: list[dict[str, Any]], watermark: datetime,
                     after: str | None = None, pages: int = 0) -> None:
    snapshot_store._atomic_write_json(path, {
        "version": "pr-index-v1", "slug": slug.lower(), "rows": rows, "watermark": _isoformat_z(watermark),
        "after": after, "pages": pages,
    })


def _read_pr_pages(cwd: Path, owner: str, name: str, *, since: str) -> tuple[list[dict[str, Any]], int]:
    """Read overlapping updates, newest first, with GitHub's count."""
    rows: list[dict[str, Any]] = []
    total = 0
    for _, connection in _pages(cwd, _PR_QUERY, "pullRequests", owner, name, field="UPDATED_AT", direction="DESC"):
        total = connection["totalCount"]
        page = [_pull_request_record(node) for node in connection["nodes"]]
        rows.extend(page)
        if page and page[-1]["updated_at"] < since:
            break
    return rows, total


def _store_pr_rows(index: _PrIndex, rows: list[dict[str, Any]], total: int, *, replace: bool) -> None:
    """Publish the read: the rows replace the index's (a full read) or fold into them (a refresh)."""
    merged = {} if replace else dict(index.rows)
    merged.update({row["number"]: row for row in rows})
    complete = len(merged) == total
    newest = max((row["updated_at"] for row in merged.values()), default="")
    now = time.monotonic()
    with index.state:
        index.rows, index.newest, index.total, index.complete = merged, newest, total, complete
        index.failure = None if complete else "pr_index_incomplete"
        index.as_of = _isoformat_z(datetime.now(UTC))
        index.refreshed_at = now
        # An index that is not exactly GitHub's count is read in full again, but not at every report: a full
        # read that is still not complete waits before the next one. A refresh never moves that time, or its
        # reads (every minute) would keep postponing the full one.
        if complete:
            index.refill_at = 0.0
        elif replace:
            index.refill_at = now + LEFTOVERS_GITHUB_REFRESH_S
        index.ready = True


def _fill_history(index: _PrIndex, slug: str, cwd: Path, path: Path, saved: _Checkpoint | None) -> None:
    owner, _, name = slug.partition("/")
    rows: list[dict[str, Any]] = [dict(row) for row in saved.rows] if saved else []
    watermark = saved.watermark if saved else datetime.now(UTC)
    after, pages = (saved.after, saved.pages) if saved else (None, 0)
    for _, connection in _pages(cwd, _PR_QUERY, "pullRequests", owner, name, after=after, pages_read=pages,
                                field="CREATED_AT", direction="ASC"):
        rows.extend(_pull_request_record(node) for node in connection["nodes"])
        pages += 1
        info = connection["pageInfo"]
        if info["hasNextPage"]:
            _save_checkpoint(path, slug, rows, watermark, info["endCursor"], pages)
        else:
            total = connection["totalCount"]
            if pages > 1:
                # Earlier pages may have changed during a long or interrupted fill.
                _save_checkpoint(path, slug, rows, watermark)
                updates, total = _read_pr_pages(cwd, owner, name, since=_overlap(watermark))
                rows.extend(updates)
            _store_pr_rows(index, rows, total, replace=True)


def _overlap(watermark: datetime) -> str:
    return _isoformat_z(watermark - timedelta(seconds=_PR_REFRESH_OVERLAP_S))


def _persist_index(index: _PrIndex, path: Path, slug: str) -> None:
    if index.complete:
        watermark = datetime.fromisoformat(index.newest) if index.newest else datetime.now(UTC)
        _save_checkpoint(path, slug, list(index.rows.values()), watermark)
    else:
        snapshot_store._atomic_write_json(path, {})  # discard a cursor that missed a deletion


def fill_pr_index(slug: str, cwd: Path, ctx: MonitorContext | None = None) -> None:
    """Refresh a disk snapshot, resume an interrupted fill or rebuild a mismatched index."""
    path = _checkpoint_path(slug, ctx)
    owner, _, name = slug.partition("/")
    with _pr_indexes_lock:
        index = _pr_indexes.setdefault(slug.lower(), _PrIndex())
    with index.lock:
        with index.state:
            index.filling = True
        try:
            saved = _load_checkpoint(path, slug)
            if saved and saved.after is None and not index.ready:
                updates, total = _read_pr_pages(cwd, owner, name, since=_overlap(saved.watermark))
                _store_pr_rows(index, [dict(row) for row in saved.rows] + updates, total, replace=True)
            else:
                with index.state:
                    index.ready = index.complete = False
                with _full_read_lock:
                    _fill_history(index, slug, cwd, path, saved if saved and saved.after else None)
            _persist_index(index, path, slug)
        except _ReadFailed as exc:
            now = time.monotonic()
            with index.state:
                if not index.ready:
                    index.failure = exc.reason
                index.refreshed_at = now
                index.retry_at = index.refill_at = now + LEFTOVERS_GITHUB_REFRESH_S
        finally:
            with index.state:
                index.filling = False


def _refresh_pr_index(index: _PrIndex, slug: str, cwd: Path, ctx: MonitorContext | None) -> None:
    """Fold the PRs updated since the index's newest one (less an overlap) into it; a failure leaves it stale."""
    owner, _, name = slug.partition("/")
    since = _overlap(datetime.fromisoformat(index.newest) if index.newest else datetime.now(UTC))
    try:
        rows, total = _read_pr_pages(cwd, owner, name, since=since)
        previous = index.rows
        _store_pr_rows(index, rows, total, replace=False)
        if not index.complete or index.rows != previous:
            _persist_index(index, _checkpoint_path(slug, ctx), slug)
    except _ReadFailed as exc:
        with index.state:
            index.failure = f"pr_refresh_failed:{exc.reason}"
            index.refreshed_at = time.monotonic()


_pr_fill_threads: set[threading.Thread] = set()


def drain_pr_index_fills_for_tests(timeout_s: float = 10.0) -> None:  # not-a-parameter: test-only thread join bound
    """Wait for background PR-index fills before test teardown finishes."""
    deadline = time.monotonic() + timeout_s
    current = threading.current_thread()
    while True:
        with _pr_indexes_lock:
            threads = [thread for thread in _pr_fill_threads if thread is not current and thread.is_alive()]
        if not threads:
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        for thread in threads:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            thread.join(timeout=remaining)
    with _pr_indexes_lock:
        alive = [thread.name for thread in _pr_fill_threads if thread is not current and thread.is_alive()]
    if alive:
        raise RuntimeError(f"git PR-index fill worker(s) still alive after drain: {', '.join(alive)}")


def _pr_view(slug: str, cwd: Path, ctx: MonitorContext | None = None) -> dict[str, Any]:
    """The PR index as the report reads it: ``status`` ok or unavailable (with ``reason``), and lookups by tip and name.

    The first read of a repository starts the full fill in the background and answers ``warming``; a ready
    index is refreshed at most every :data:`LEFTOVERS_GITHUB_REFRESH_S`, and one that is
    not exactly GitHub's count is read in full again in the background.
    """
    key = slug.lower()
    with _pr_indexes_lock:
        index = _pr_indexes.setdefault(key, _PrIndex())
    with index.state:
        now = time.monotonic()
        refresh_due = now - index.refreshed_at >= LEFTOVERS_GITHUB_REFRESH_S
        start_fill = not index.filling and not index.lock.locked() and (
            (not index.ready and now >= index.retry_at)
            or (index.ready and not index.complete and now >= index.refill_at and refresh_due))
        if start_fill:
            index.filling = True
        refresh = index.ready and not index.filling and refresh_due and index.lock.acquire(blocking=False)
        if refresh:
            index.failure = "pr_refresh_pending"
    if start_fill:
        def _tracked_fill() -> None:
            try:
                fill_pr_index(slug, cwd, ctx)
            finally:
                with _pr_indexes_lock:
                    _pr_fill_threads.discard(threading.current_thread())

        fill_thread = threading.Thread(
            target=bind_collector_batch(_tracked_fill), name="git-pr-index-fill", daemon=True,
        )
        with _pr_indexes_lock:
            _pr_fill_threads.add(fill_thread)
        try:
            fill_thread.start()
        except BaseException:
            with _pr_indexes_lock:
                _pr_fill_threads.discard(fill_thread)
            with index.state:
                index.filling = False
            raise
    if refresh:
        try:
            _refresh_pr_index(index, slug, cwd, ctx)
        finally:
            index.lock.release()
    with index.state:
        ready, complete, failure, total, as_of, rows = (
            index.ready, index.complete, index.failure, index.total, index.as_of, index.rows)
    if not ready:
        return {"status": "unavailable", "reason": failure or "warming", "indexed": 0, "total": total,
                "as_of": as_of, "by_sha": {}, "by_name": {}}
    by_sha: dict[str, list[dict[str, Any]]] = {}
    by_name: dict[str, list[dict[str, Any]]] = {}
    for row in rows.values():
        if row["head_sha"]:
            by_sha.setdefault(row["head_sha"], []).append(row)
        by_name.setdefault(row["head_ref"], []).append(row)
    usable = complete and failure is None
    return {"status": "ok" if usable else "unavailable", "reason": None if usable else failure or "pr_index_incomplete",
            "indexed": len(rows), "total": total, "as_of": as_of, "by_sha": by_sha, "by_name": by_name}


def _open_total(repository: dict[str, Any], name: str) -> int:
    """Read an open PR, open issue or recently updated open issue count from GitHub."""
    connection = repository.get(name)
    total = connection.get("totalCount") if isinstance(connection, dict) else None
    if type(total) is not int or total < 0:
        raise _ReadFailed("github_invalid_response")
    return total


def _read_remote_heads(cwd: Path, slug: str) -> tuple[list[dict[str, Any]], str | None, dict[str, int]]:
    """``(live branches of the repository on GitHub, its default branch, its open PR and issue counts)``;
    ``_ReadFailed`` unless every branch and both counts were read. The counts come from the last page read."""
    owner, _, name = slug.partition("/")
    cutoff = _isoformat_z(datetime.now(UTC) - timedelta(days=OPEN_ISSUE_STALE_DAYS))
    heads: list[dict[str, Any]] = []
    total = 0
    default: str | None = None
    open_counts: dict[str, int] = {}
    for repository, connection in _pages(cwd, _REFS_QUERY, "refs", owner, name, issueCutoff=cutoff):
        total = connection["totalCount"]
        ref = repository.get("defaultBranchRef")
        default = ref.get("name") if isinstance(ref, dict) and isinstance(ref.get("name"), str) else default
        issues = _open_total(repository, "issues")
        recent = _open_total(repository, "recentlyUpdatedIssues")
        if recent > issues:
            raise _ReadFailed("github_invalid_response")
        open_counts = {"open_pull_requests": _open_total(repository, "pullRequests"), "open_issues": issues,
                       "open_issues_stale_14_days": issues - recent}
        for node in connection["nodes"]:
            target = node.get("target") if isinstance(node, dict) else None
            oid = target.get("oid") if isinstance(target, dict) else None
            if (not isinstance(node, dict) or not isinstance(target, dict) or not isinstance(node.get("name"), str)
                    or not (isinstance(oid, str) and _SHA.fullmatch(oid))):
                raise _ReadFailed("github_invalid_response")
            committed = target.get("committedDate")
            heads.append({"name": node["name"], "tip": oid, "committed_at": committed if isinstance(committed, str) else None})
    if len(heads) != total:
        raise _ReadFailed("remote_heads_incomplete")
    return heads, default, open_counts


def _origin_matches(checkout: Path, repo: FleetRepo) -> bool:
    """Whether the checkout's ``origin`` is one of the registry row's slugs (https or ssh, case-insensitive)."""
    code, stdout, _stderr = _run_git(["config", "--get", "remote.origin.url"], cwd=checkout)
    url = stdout.strip().lower()
    return code == 0 and any(
        url == f"{prefix}{slug.lower()}{suffix}"
        for slug in repo.slugs for prefix in _ORIGIN_PREFIXES for suffix in ("", ".git")
    )


def _issue_from_branch(name: str | None) -> list[int]:
    """The issue number a branch's last path segment starts with (``1526-fix-x``, ``issue-1526``), if any."""
    match = _ISSUE_IN_BRANCH.match(name.rsplit("/", 1)[-1]) if name else None
    return [int(match.group(1))] if match else []


def _best_pull_request(name: str | None, tip: str | None, view: dict[str, Any]) -> tuple[dict[str, Any], str] | None:
    """The PR a branch belongs to, and how it matched (``tip`` or ``name``).

    Open beats closed, a tip match beats a name match, and the newest PR number breaks a tie.
    """
    found: dict[int, tuple[dict[str, Any], str]] = {}
    for row in view["by_name"].get(name, []) if name else []:
        found[row["number"]] = (row, "name")
    for row in view["by_sha"].get(tip, []) if tip else []:
        found[row["number"]] = (row, "tip")
    return max(found.values(), key=lambda item: (item[0]["state"] == "open", item[1] == "tip", item[0]["number"]),
               default=None)


def _leftover_row(
    *, name: str | None, tip: str | None, committed_at: str | None, protected: bool, running: bool, view: dict[str, Any],
    decidable: bool,
) -> dict[str, Any]:
    """One branch or worktree: its class, and the PR and issue it belongs to."""
    match = _best_pull_request(name, tip, view) if view["status"] == "ok" else None
    row: dict[str, Any] = {"tip_sha": tip, "last_commit_at": committed_at, "pr": None, "issue": None}
    if protected:
        row["class"] = CLASS_PROTECTED
    elif not decidable:
        row["class"] = CLASS_UNKNOWN
    elif running:
        row["class"] = CLASS_RUNNING
    elif view["status"] != "ok":
        row["class"] = CLASS_UNKNOWN
    else:
        row["class"] = {"open": CLASS_OPEN, "merged": CLASS_MERGED, "closed": CLASS_CLOSED}[match[0]["state"]] if match else CLASS_NO_PR
    if match:
        pr, matched_by = match
        row["pr"] = {"number": pr["number"], "state": pr["state"], "matched_by": matched_by,
                     "tip_is_pr_head": bool(tip) and tip == pr["head_sha"]}
        if pr["issues"]:
            row["issue"] = {"numbers": pr["issues"], "source": "closing_reference"}
    if row["issue"] is None and (numbers := _issue_from_branch(name)):
        row["issue"] = {"numbers": numbers, "source": "branch_name"}
    return row


def _age_s(timestamp: str | None, now: datetime) -> float | None:
    if not timestamp:
        return None
    try:
        return (now - datetime.fromisoformat(timestamp.replace("Z", "+00:00"))).total_seconds()
    except ValueError:
        return None


def _section(failure: str | None, **extra: Any) -> dict[str, Any]:
    return {"status": "ok" if failure is None else "unavailable", "reason": failure, **extra}


def _unavailable_leftovers(key: str, slug: str | None, reason: str) -> dict[str, Any]:
    """A report of a repository that could not be read at all: no rows and no counts, never an empty list."""
    return {"repo": key, "repository": slug, "availability": "unavailable", "error": reason,
            "computed_at": _isoformat_z(datetime.now(UTC)), "sections": {}, "counts": None,
            "local_branches": None, "remote_branches": None, "worktrees": None}


def _worktree_commit_times(records: list[dict[str, Any]], cwd: Path) -> dict[str, str] | None:
    """Commit time (ISO, UTC) by commit for every worktree HEAD; ``None`` when git cannot say."""
    heads = sorted({record["head"] for record in records if record.get("head") and set(record["head"]) != {"0"}})
    if not heads:
        return {}
    code, stdout, _stderr = _run_git(["log", "--no-walk=unsorted", "--format=%H %ct", *heads], cwd=cwd)
    if code != 0:
        return None
    times: dict[str, str] = {}
    for line in stdout.split("\n"):
        sha, _, stamp = line.partition(" ")
        if sha and stamp.isdigit():
            times[sha] = _isoformat_z(datetime.fromtimestamp(int(stamp), UTC))
    return times if set(heads) <= set(times) else None


def compute_repo_leftovers(
    project_root: Path, key: str, *, tasks_dir: Path | None = None, repos: dict[str, FleetRepo] | None = None,
    ctx: MonitorContext | None = None,
) -> dict[str, Any]:
    """The leftovers report of one fleet repository.

    ``availability`` is ``ok`` only when every section was read; ``partial`` when some failed (``error`` names
    them and the rows they feed stay ``unknown`` and uncounted); ``unavailable`` when the repository itself
    could not be read. A count is ``None`` when a section it depends on was not read, never 0.
    """
    records = tasks_dir if tasks_dir is not None else default_tasks_dir()
    started = time.perf_counter()
    now = datetime.now(UTC)
    try:
        registry = repos if repos is not None else load_fleet_repos()
        repo = registry[key]
        slug = resolve_active_fleet_repo(key, repos=registry).active_github
    except (FleetRepoError, KeyError):
        return _unavailable_leftovers(key, None, "repository_resolution_failed")
    if not _REPOSITORY_SLUG.fullmatch(slug):
        return _unavailable_leftovers(key, None, "invalid_repository")
    try:
        _repo, checkout = resolve_fleet_repo(key, primary_root=project_root, repos=registry)
    except FleetRepoError:
        return _unavailable_leftovers(key, slug, "checkout_unavailable")
    if not _origin_matches(checkout, repo):
        # The Monitor may be served from another repository's checkout: never answer for it.
        return _unavailable_leftovers(key, slug, "checkout_identity_mismatch")

    def read_remote() -> tuple[list[dict[str, Any]], str | None, dict[str, int]] | _ReadFailed:
        # Cache failed attempts too. Report retries (including while PR history warms) must share the API budget.
        try:
            return _read_remote_heads(checkout, slug)
        except _ReadFailed as exc:
            return _ReadFailed(exc.reason)

    with ThreadPoolExecutor(max_workers=3) as pool:
        remote_future = pool.submit(cache_get_or_compute, f"git-leftovers-remote:{slug.lower()}:{checkout}",
                                    LEFTOVERS_GITHUB_REFRESH_S, read_remote)
        worktree_future = pool.submit(_list_worktrees, checkout)
        branches = _list_local_branches(checkout)
        worktrees = worktree_future.result()
        view = _pr_view(slug, checkout, ctx)
        remote_result = remote_future.result()
    if isinstance(remote_result, _ReadFailed):
        remote, default_branch, open_counts, remote_failure = None, None, None, remote_result.reason
    else:
        remote, default_branch, open_counts = remote_result
        remote_failure = None

    local_failure = "git_branches_unreadable" if branches is None else None
    worktree_failure = "git_worktrees_unreadable" if worktrees is None else None
    times = _worktree_commit_times(worktrees, checkout) if worktrees else {}
    if worktrees is not None and times is None:
        worktree_failure = "git_worktree_commits_unreadable"
    record_names = _task_record_names(records)
    tasks_failure = None if record_names is not None else "task_store_unreadable"

    protected_names = {"main", "master", *([default_branch] if default_branch else [])}
    # The primary checkout's branch and every branch checked out in an interactive session stay protected.
    protected_paths = _protected_worktree_paths(worktrees)
    protected_names.update(record["branch"] for record in worktrees or []
                           if record.get("branch") and record.get("path") in protected_paths)
    # Task ids a branch or a worktree path can belong to, for the one read of the running tasks.
    worktree_ids = _worktree_task_ids(worktrees)
    candidates = {branch["name"].rsplit("/", 1)[-1] for branch in branches or []}
    candidates.update(head["name"].rsplit("/", 1)[-1] for head in remote or [])
    candidates.update(task_id for ids in worktree_ids.values() for task_id in ids)
    runs = _task_runs(records, candidates, record_names, registry) if tasks_failure is None else {}
    slugs = frozenset(item.casefold() for item in repo.slugs if item.isascii())
    runs = {task_id: [run for run in found if run["repository"] is not None and run["repository"].casefold() in slugs]
            for task_id, found in runs.items()}
    running_ids = _running(runs)
    # A branch's class needs both reads: which worktrees hold which branches, and which tasks are running.
    decidable = tasks_failure is None and worktrees is not None
    checked_out = {record["branch"]: record.get("path") for record in worktrees or [] if record.get("branch")}

    def branch_row(name: str, tip: str, committed_at: str | None) -> dict[str, Any]:
        ids = {name.rsplit("/", 1)[-1]} | worktree_ids.get(checked_out.get(name) or "", set())
        return {
            **_leftover_row(name=name, tip=tip, committed_at=committed_at, protected=name in protected_names,
                            running=bool(ids & running_ids), view=view, decidable=decidable),
            "task": _attributed_task(runs, ids, branch=name),
        }

    local_rows = [
        {"name": _json_text(branch["name"]), "worktree": branch["name"] in checked_out if worktrees is not None else None,
         **branch_row(branch["name"], branch["_full_sha"], branch["last_commit_date"] or None)}
        for branch in branches
    ] if branches is not None else None
    remote_rows = [
        {"name": _json_text(head["name"]), **branch_row(head["name"], head["tip"], head["committed_at"])}
        for head in remote
    ] if remote is not None else None
    worktree_rows: list[dict[str, Any]] | None = None
    if worktrees is not None and times is not None and worktree_failure is None:
        worktree_rows = []
        for index, record in enumerate(worktrees):
            raw = record.get("path")
            if not raw:
                continue
            path = Path(raw)
            commit = record.get("head") or None
            path_ids = worktree_ids[raw]
            running = bool(path_ids & running_ids)
            row = _leftover_row(name=record.get("branch"), tip=commit, committed_at=times.get(commit or ""),
                                protected=raw in protected_paths, running=running, view=view, decidable=decidable)
            try:
                shown = path.relative_to(checkout).as_posix() if index else "."
            except ValueError:
                shown = path.name
            ids = path_ids | ({record["branch"].rsplit("/", 1)[-1]} if record.get("branch") else set())
            worktree_rows.append({"path": _json_text(shown), "branch": _json_text(record["branch"]) if record.get("branch") else None,
                                  "primary": index == 0, "locked": bool(record.get("locked")),
                                  "prunable": bool(record.get("prunable")), **row,
                                  "task": _attributed_task(runs, ids, branch=record.get("branch"), path=raw)})

    sections = {
        "local_branches": _section(local_failure),
        "remote_branches": _section(remote_failure, source="github_heads"),
        "worktrees": _section(worktree_failure),
        "pull_requests": _section(view["reason"] or "pull_requests_unavailable" if view["status"] != "ok" else None,
                                  indexed=view["indexed"], total=view["total"], as_of=view["as_of"]),
        "running_tasks": _section(tasks_failure),
    }
    classified = view["status"] == "ok" and decidable
    counts = _leftover_counts(local_rows, remote_rows, worktree_rows, view, classified, now)
    # Read with the remote heads: unknown (None), never 0, when that read failed.
    counts["open_pull_requests"] = open_counts["open_pull_requests"] if open_counts else None
    counts["open_issues"] = open_counts["open_issues"] if open_counts else None
    counts["open_issues_stale_14_days"] = open_counts["open_issues_stale_14_days"] if open_counts else None
    failures = [f"{name}:{section['reason']}" for name, section in sections.items() if section["status"] != "ok"]
    return {
        "repo": key,
        "repository": slug,
        "availability": "ok" if not failures else "partial" if len(failures) < len(sections) else "unavailable",
        "error": ",".join(failures) or None,
        "computed_at": _isoformat_z(now),
        "performance_ms": round((time.perf_counter() - started) * 1000, 2),
        "default_branch": default_branch,
        "sections": sections,
        "counts": counts,
        "local_branches": local_rows,
        "remote_branches": remote_rows,
        "worktrees": worktree_rows,
    }


def _leftover_counts(
    local: list[dict[str, Any]] | None, remote: list[dict[str, Any]] | None,
    worktrees: list[dict[str, Any]] | None, view: dict[str, Any], classified: bool, now: datetime,
) -> dict[str, Any]:
    """Per-class totals, the plan's four success measures and the entries with no issue link; each is ``None``
    when a read it needs failed."""

    def by_class(rows: list[dict[str, Any]] | None) -> dict[str, int] | None:
        if rows is None:
            return None
        return {name: sum(1 for row in rows if row["class"] == name) for name in CLASSES}

    local_counts, remote_counts, worktree_counts = by_class(local), by_class(remote), by_class(worktrees)

    def age_over(row: dict[str, Any], seconds: float) -> bool:
        age = _age_s(row["last_commit_at"], now)
        return age is not None and age > seconds

    measures: dict[str, Any] = {
        # Branches, local or remote, whose tip is a merged or closed PR's head.
        "tip_at_merged_or_closed_pr_head": None,
        # Remote branches that are not an open PR's, protected or a running task's.
        "remote_leftovers": None,
        "leftovers": None,
        # Local branches with no PR, last committed over a week ago.
        "no_pr_local_older_than_7_days": None,
        # Worktrees with no running task, last committed over a day ago (the commit date is the age).
        "worktrees_idle_over_24_hours": None,
        # Per kind, entries an open, merged or closed PR or no PR holds that tie to no issue: the PR closes
        # none, the branch name starts with no issue number and the task record that names the entry has no
        # issue ticket. Protected and running-task entries are left out. A ``#N`` in a PR title is no link:
        # squash-merged titles end with the PR's own number.
        "no_issue_link": None,
    }
    if classified:
        if local is not None and remote is not None:
            measures["tip_at_merged_or_closed_pr_head"] = sum(
                any(pr["state"] in {"merged", "closed"} for pr in view["by_sha"].get(row["tip_sha"], []))
                for rows in (local, remote) for row in rows)
        if remote_counts is not None:
            remote_leftovers = sum(remote_counts[name] for name in _LEFTOVER_CLASSES)
            measures["remote_leftovers"] = remote_leftovers
            if local_counts is not None and worktree_counts is not None:
                measures["leftovers"] = remote_leftovers + sum(
                    counts[name] for counts in (local_counts, worktree_counts) for name in _LEFTOVER_CLASSES)
        if local is not None:
            measures["no_pr_local_older_than_7_days"] = sum(
                row["class"] == CLASS_NO_PR and age_over(row, NO_PR_STALE_DAYS * 86400) for row in local)
        if worktrees is not None:
            measures["worktrees_idle_over_24_hours"] = sum(
                row["class"] not in {CLASS_PROTECTED, CLASS_RUNNING} and age_over(row, WORKTREE_IDLE_HOURS * 3600)
                for row in worktrees)
        measures["no_issue_link"] = {
            name: None if rows is None else sum(row["class"] in _LINKABLE and row["issue"] is None
                                                and not _ticketed(row) for row in rows)
            for name, rows in (("local_branches", local), ("remote_branches", remote), ("worktrees", worktrees))
        }
    return {
        "local_branches": local_counts, "remote_branches": remote_counts, "worktrees": worktree_counts,
        **measures,
    }


def _ticketed(row: dict[str, Any]) -> bool:
    """Whether the task record that names the entry carries an issue reference (not ``none``, not unparsed)."""
    task = row.get("task")
    return bool(task and task["issue_ticket"])


def withhold_leftovers(report: dict[str, Any]) -> dict[str, Any]:
    """The report of a repository not confirmed public now: classes and counts only, no names, paths,
    commits, PR or issue numbers, task ids or tickets (the rule ``/pull-requests`` applies to such a row)."""

    def hide(row: dict[str, Any]) -> dict[str, Any]:
        hidden = {**row, "tip_sha": None, "last_commit_at": None}
        for field_name in ("name", "path", "branch"):
            if field_name in hidden:
                hidden[field_name] = None
        if hidden.get("pr"):
            hidden["pr"] = {**hidden["pr"], "number": None}
        if hidden.get("issue"):
            hidden["issue"] = {**hidden["issue"], "numbers": []}
        if hidden.get("task"):
            hidden["task"] = {**hidden["task"], "id": None, "ticket": None}
        return hidden

    out = {**report, "public": False, "default_branch": None}
    for name in ("local_branches", "remote_branches", "worktrees"):
        if isinstance(report.get(name), list):
            out[name] = [hide(row) for row in report[name]]
    return out


# Open pull requests, default-branch CI and the lu-machinery pin for every project in the fleet
# registry (lu_machinery/config/fleet_repos.yaml), in registry order, which also sets the query
# aliases. The display name is the registry's local_name.
_REPOSITORY_SLUG = re.compile(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9._-]{1,100}", re.ASCII)
PULL_REQUESTS_TTL_S = 120.0
# The periodic refresher keeps the cache at most ~120 s old; two 30 s page cycles
# plus collection/HTTP margin fit within this display bound.
PULL_REQUESTS_FRESHNESS_BOUND_S = PULL_REQUESTS_TTL_S + 90.0
PULL_REQUESTS_TIMEOUT_S = 20.0
PULL_REQUESTS_PER_REPOSITORY = 100
# GitHub's own title limit: a longer value is not a GitHub PR title and is withheld.
PR_TITLE_MAX = 256
REVIEW_STATUS_CONTEXT = "fleet/cross-family-review"
# The one file a project's lu-machinery version is read from, at its default branch head.
PIN_FILE = "uv.lock"
# The registry key of the machinery repository itself: its pin column says "self" and its lock
# is not fetched.
SELF_KEY = "machinery"
_CI_STATES = {"success", "failure", "error", "pending", "expected"}
_QUEUE_STATES = {"queued", "awaiting_checks", "locked", "mergeable", "unmergeable"}
# A reading older than the delegate panel's own bound is not a live count.
LIVE_WORKERS_MAX_AGE_S = 60.0
# Since when each project (by fleet key, stable across a slug change) has been unreadable: the first of
# its consecutive failed readings in this process. The first good reading clears it, and a Monitor
# restart starts it again.
_UNKNOWN_SINCE: dict[str, str] = {}
# A commits connection per PR charges for every requested slot, even in an empty repository.
# Read the head directly and check its oid against the PR before using its CI and review states.
_PR_FIELDS = (
    "number title isDraft createdAt headRefName isCrossRepository"
    " mergeQueueEntry { position state }"
    " headRefOid headRef { target { ... on Commit { oid statusCheckRollup { state }"
    f' status {{ context(name: "{REVIEW_STATUS_CONTEXT}") {{ state }} }} }} }} }}'
)


# GitHub's milestone totals count pull requests too; these two connections count issues only.
_MILESTONE_ISSUES = (
    "milestoneIssues: milestones(states: OPEN, first: 100) { totalCount nodes { number"
    " open: issues(states: OPEN) { totalCount } closed: issues(states: CLOSED) { totalCount } } }"
)


_OPEN_PULLS = (
    f"pullRequests(states: OPEN, first: {PULL_REQUESTS_PER_REPOSITORY}, orderBy: {{field: CREATED_AT, direction: DESC}})"
)


def _merge_states(project_root: Path, repositories: list[tuple[str, str, str] | None], data: dict[str, Any], *,
                  timeout: float) -> dict[tuple[str, int], object]:
    """GitHub's merge state by repository alias and PR number; a state it did not give is absent.

    GitHub computes this field for each PR. Ask only for listed candidates for landing and keep
    the read separate, so hitting the limit never costs the public-visibility reading.
    """
    if timeout <= 0:  # the first read used the time; the client would take 0 as its own default of 30 s
        return {}
    blocks = []
    for index, entry in enumerate(repositories):
        if entry is None:
            continue
        pulls = _mapping(_mapping(data.get(f"r{index}")).get("pullRequests")).get("nodes")
        if not isinstance(pulls, list):
            continue
        numbers = {pr["number"] for pr in pulls[:PULL_REQUESTS_PER_REPOSITORY]
                   if isinstance(pr, dict) and _graphql_int(pr.get("number"), 1)
                   and pr.get("isDraft") is False and not _held_title(pr.get("title"))}
        fields = [f'p{n}: pullRequest(number: {n}) {{ number mergeStateStatus }}' for n in sorted(numbers)]
        if fields:
            blocks.append(f'r{index}: repository(owner: "{entry[1]}", name: "{entry[2]}") {{ {" ".join(fields)} }}')
    if not blocks:
        return {}
    query = "query { " + " ".join(blocks) + " }"
    try:
        result = _mapping(_graphql_document(project_root, query, timeout=timeout)[0]).get("data")
        return {
            (alias, node["number"]): node["mergeStateStatus"]
            for alias, repo in _mapping(result).items()
            for key, node in _mapping(repo).items()
            if isinstance(node, dict) and _graphql_int(node.get("number"), 1)
            and key == f'p{node["number"]}'
            and _enum(node.get("mergeStateStatus"), _MERGE_STATE_ENUM)
        }
    except (subprocess.TimeoutExpired, OSError, TypeError):
        return {}


def _graphql_document(project_root: Path, query: str, *, timeout: float) -> tuple[Any, int]:
    """GitHub's whole answer (None when it is not JSON), errors included, and the exit code of the read."""
    proc = github_client.run(
        ["gh", "api", "graphql", "-f", f"query={query}"],
        cwd=project_root, capture_output=True, text=True, timeout=timeout, check=False,
    )
    # With GraphQL errors (one repository unresolvable) the shared client refuses the response and
    # carries the whole document on its typed result; native gh prints it on stdout and exits 1.
    result = getattr(proc, "github_result", None)
    if result is not None and (result.error, result.reason) == ("github_graphql_error", "graphql_errors"):
        return result.value, proc.returncode
    try:
        return json_depth.loads(proc.stdout or "", max_depth=512), proc.returncode
    except (ValueError, TypeError, RecursionError):  # json_depth raises RecursionError past its bound
        return None, proc.returncode


def goal_status_keys(registry: dict[str, FleetRepo]) -> frozenset[str]:
    """Read the opt-in from the same cached registry as the typed repository identities."""
    try:
        rows = repository_registry(default_config_path().resolve())
    except (ValueError, OSError, RuntimeError):
        return frozenset()
    return frozenset(key for key, repo in registry.items()
                     if registry_public(repo) and rows.get(key, {}).get("goal_status") is True)


def _pull_requests_query(repositories: list[tuple[str, str, str] | None], goal_keys: frozenset[str]) -> str:
    blocks = []
    for index, entry in enumerate(repositories):
        if entry is None:  # an invalid slug stays out of the query; its row says so
            continue
        key, owner, name = entry
        header = f'r{index}: repository(owner: "{owner}", name: "{name}")'
        tip = "defaultBranchRef { target { ... on Commit { statusCheckRollup { state } } } }"
        # The machinery repository's own lock is never fetched: its pin reads "self".
        pin = "" if key == SELF_KEY else f'pin: object(expression: "HEAD:{PIN_FILE}") {{ ... on Blob {{ isTruncated text }} }}'
        goals = f"{_MILESTONE_ISSUES} " if key in goal_keys else ""
        # nameWithOwner is GitHub's canonical slug: a renamed or transferred repository answers the
        # old slug too, so only a canonical slug equal to the requested one confirms the row public.
        blocks.append(
            f"{header} {{ nameWithOwner isPrivate {tip} {pin} {goals}{_OPEN_PULLS} {{ totalCount nodes {{ {_PR_FIELDS} }} }} }}"
        )
    return "query { " + " ".join(blocks) + " }"


def _lower(value: object) -> str | None:
    return value.lower() if isinstance(value, str) and value else None


def _mapping(value: object) -> dict[str, Any]:
    """``value`` when it is a JSON object, else an empty one (GitHub nullables included)."""
    return value if isinstance(value, dict) else {}


def _held_title(value: object) -> bool:
    return isinstance(value, str) and value.lower().startswith("[hold]")


def _recorded_task_reference(
    tasks_dir: Path,
    candidate: object,
    slugs: frozenset[str],
    *,
    branch: str | None = None,
    same_repository: bool | None = None,
) -> str | None:
    """Return a branch suffix only when a dispatcher record stores that same id for this repository.

    The suffix is contributor-controlled text. A matching character class is not
    enough: the value is withheld unless the record's own task id equals it and the
    record's authoritative repository is one of this project's registry slugs
    (casefolded), so a PR in another project never takes a worker's reference.
    When ``branch`` is supplied, attribution also requires verified same-repository
    head provenance (``same_repository is True``) and an exact match against the
    record's recorded ``publish_branch`` or ``worktree_branch``.
    """
    if same_repository is False or (branch is not None and same_repository is not True):
        return None
    token = panel_values.task_reference(candidate)
    if token is None:
        return None
    path = locate_task_record(tasks_dir, token)
    if path is None:
        return None
    try:
        record = read_monitor_task(path, tasks_dir=tasks_dir, retain=False)
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(record, dict) or record.get("task_id") != token:
        return None
    for field in ("repository_id", "repository"):
        raw_repo = record.get(field)
        if raw_repo is not None and (not isinstance(raw_repo, str) or not raw_repo.isascii()):
            return None
    repo = _authoritative_task_repository(record)
    if not repo or not repo.isascii() or repo.casefold() not in slugs:
        return None
    if branch is not None:
        branches = {b for b in (record.get("publish_branch"), record.get("worktree_branch")) if isinstance(b, str) and b}
        if not branches or branch not in branches:
            return None
    recorded = record["task_id"]
    return recorded if isinstance(recorded, str) else None


def _pr_head(node: dict[str, Any]) -> dict[str, Any]:
    # A branch can move between GitHub's PR and ref reads. Only its checks are uncertain.
    target = _mapping(_mapping(node.get("headRef")).get("target"))
    return target if target.get("oid") == node.get("headRefOid") else {}


def _pull_request_row(
    node: dict[str, Any], *, private: bool, repository: str, slugs: frozenset[str], tasks_dir: Path,
) -> dict[str, Any]:
    commit = _pr_head(node)
    rollup = _mapping(commit.get("statusCheckRollup"))
    review = _mapping(_mapping(commit.get("status")).get("context"))
    queue = node.get("mergeQueueEntry") if isinstance(node.get("mergeQueueEntry"), dict) else None
    raw_number = node.get("number")
    number = raw_number if type(raw_number) is int and 0 < raw_number < 1_000_000_000 else None
    branch = node.get("headRefName")
    valid_branch = branch if isinstance(branch, str) and branch and len(branch) <= 512 else None
    task_id = valid_branch.rsplit("/", 1)[-1] if valid_branch is not None else None
    same_repository = node.get("isCrossRepository") is False
    task_ref = (
        None
        if private or valid_branch is None or not same_repository
        else _recorded_task_reference(
            tasks_dir, task_id, slugs, branch=valid_branch, same_repository=same_repository,
        )
    )
    # A private project shows counts and states only: no PR number, title, link or creation time.
    # A public title is public GitHub text, with filesystem paths redacted as milestone titles are.
    title = node["title"]
    return {
        "number": None if private else number,
        "title": None if private or len(title) > PR_TITLE_MAX else sanitize_text(title),
        "url": f"https://github.com/{repository}/pull/{number}" if number is not None and not private else None,
        "task_reference": task_ref,
        "draft": node.get("isDraft") is True,
        "held": _held_title(title),
        "created_at": None if private else panel_values.timestamp(node.get("createdAt")),
        "merge_state": panel_values.choice(_lower(node.get("mergeStateStatus")), {
            "behind", "blocked", "clean", "dirty", "draft", "has_hooks", "unknown", "unstable",
        }, "unknown"),
        "ci": panel_values.choice(_lower(rollup.get("state")), _CI_STATES),
        "review": panel_values.choice(_lower(review.get("state")), _CI_STATES),
        "queue": {
            "position": panel_values.number(queue.get("position")),
            "state": panel_values.choice(_lower(queue.get("state")), _QUEUE_STATES, "unknown"),
        } if queue else None,
        **({"_head_branch": valid_branch} if task_ref is not None and valid_branch is not None else {}),
        **({"_same_repo_branch": valid_branch} if not private and same_repository and valid_branch is not None else {}),
    }


def _unreadable_row(entry: dict[str, Any], reason: str, observed_at: str, *, private: bool | None = None) -> dict[str, Any]:
    """A project that could not be read: unknown with the time it first failed, never a zero."""
    since = _UNKNOWN_SINCE.setdefault(entry["key"], observed_at)
    return {**entry, "status": "unknown", "reason": reason, "private": private, "open_total": None,
            "pull_requests": [], "default_branch": None, "pin": None, "unknown_since": since}


def _unknown_pull_requests(reason: str, observed_at: str) -> dict[str, Any]:
    """No reading and no registry to list projects from (``compute_pull_requests`` lists them when it can)."""
    return {"status": "unknown", "reason": reason, "observed_at": observed_at, "repositories": []}


def _locked_version(text: str) -> str | None:
    """The version of the one ``[[package]]`` entry named exactly ``lu-machinery`` in a uv.lock.

    ``None`` when tomllib refuses the text, ``package`` is not an array of tables, there are zero
    or several such entries, or the entry has no non-empty string version.
    """
    try:
        lock = tomllib.loads(text)
    # TOMLDecodeError is a ValueError; so is an integer past the interpreter's digit limit. Deep
    # nesting raises RecursionError.
    except (ValueError, RecursionError):
        return None
    packages = lock.get("package")
    if not isinstance(packages, list) or not all(isinstance(entry, dict) for entry in packages):
        return None
    entries = [entry for entry in packages if entry.get("name") == "lu-machinery"]
    version = entries[0].get("version") if len(entries) == 1 else None
    return version if isinstance(version, str) and version else None


def _pin(repo: dict[str, Any], *, private: bool, errored: bool, own: bool) -> dict[str, Any]:
    """The lu-machinery version a project locks, from the uv.lock at its default branch head.

    ``withheld`` for a private project (counts and states only), ``self`` for the machinery
    repository itself. ``unknown`` when the field is missing or errored, the file is absent, not a
    file, cut short or not text, or it locks no single lu-machinery version. pyproject.toml is not read.
    """
    if private:
        return {"state": "withheld", "version": None}
    if own:
        return {"state": "self", "version": None}
    blob = _mapping(repo.get("pin")) if not errored else {}
    body = blob.get("text")
    version = _locked_version(body) if isinstance(body, str) and blob.get("isTruncated") is False else None
    return {"state": "pinned", "version": version} if version else {"state": "unknown", "version": None}


def _default_branch_ci(repo: dict[str, Any], *, errored: bool) -> dict[str, Any] | None:
    """The check rollup of the default branch's latest commit: ``{"ci": None}`` ("none reported")
    only when GitHub says there is no default branch or no rollup, never success.

    The whole entry is ``None`` (unknown) when GitHub errored on the field, or any part of it is
    missing, of the wrong type, or a state outside GitHub's set.
    """
    if errored or "defaultBranchRef" not in repo:
        return None
    branch = repo["defaultBranchRef"]
    if branch is None:  # a repository with no default branch has no CI on it
        return {"ci": None}
    tip = branch.get("target") if isinstance(branch, dict) else None
    if not isinstance(tip, dict) or "statusCheckRollup" not in tip:
        return None
    rollup = tip["statusCheckRollup"]
    if rollup is None:
        return {"ci": None}
    state = rollup.get("state") if isinstance(rollup, dict) else None
    return {"ci": state.lower()} if _enum(state, _CI_ENUM) else None


def _milestone_issues(repo: dict[str, Any], *, errored: bool) -> dict[int, tuple[int, int]] | None:
    """``(open, closed)`` issues of each open milestone by number, or None when the list is not whole."""
    connection = repo.get("milestoneIssues")
    nodes = connection.get("nodes") if isinstance(connection, dict) and not errored else None
    if not isinstance(nodes, list) or _mapping(connection).get("totalCount") != len(nodes):
        return None
    totals: dict[int, tuple[int, int]] = {}
    for node in nodes:
        number = _mapping(node).get("number")
        opened, closed = (_mapping(_mapping(node).get(state)).get("totalCount") for state in ("open", "closed"))
        if not _graphql_int(number, 1) or not _graphql_int(opened, 0) or not _graphql_int(closed, 0):
            return None
        totals[cast(int, number)] = (cast(int, opened), cast(int, closed))
    return totals


def _errored_fields(document: object, aliases: set[str]) -> dict[str, set[str]] | None:
    """Fields GitHub reported an error for, by repository alias: ``{"r0": {"pin"}}``.

    An error on a repository itself is ``""``. ``None`` when an error names no repository of this
    query (no path, a malformed one, or another root), since then no reading can be trusted.
    """
    errors = document.get("errors") if isinstance(document, dict) else None
    if errors is not None and not isinstance(errors, list):
        return None
    found: dict[str, set[str]] = {}
    for item in errors or []:
        path = item.get("path") if isinstance(item, dict) else None
        if not isinstance(path, list) or not path or not isinstance(path[0], str) or path[0] not in aliases:
            return None
        # Every later segment is a field name or a list index; anything else names no field.
        if not all(isinstance(part, str) or (type(part) is int and part >= 0) for part in path[1:]):
            return None
        field = path[1] if len(path) > 1 else ""
        found.setdefault(path[0], set()).add(field if isinstance(field, str) else "")
    return found


# GitHub's response types for the fields the query reads: enum values are the exact upper-case names
# (compared as whole strings, so no case folding admits another spelling), Int is a 32-bit signed
# integer and never a bool, and DateTime is ISO 8601 in UTC as GitHub writes it.
_CI_ENUM = frozenset(state.upper() for state in _CI_STATES)
_QUEUE_ENUM = frozenset(state.upper() for state in _QUEUE_STATES)
_MERGE_STATE_ENUM = frozenset({"BEHIND", "BLOCKED", "CLEAN", "DIRTY", "DRAFT", "HAS_HOOKS", "UNKNOWN", "UNSTABLE"})
_GRAPHQL_INT_MAX = 2**31 - 1
_DATETIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")


def _graphql_int(value: object, low: int) -> TypeGuard[int]:
    return type(value) is int and low <= value <= _GRAPHQL_INT_MAX


def _enum(value: object, names: frozenset[str]) -> TypeGuard[str]:
    # The type check comes first: an unhashable value would raise on set membership.
    return isinstance(value, str) and value in names


# Keys every PR node, its commit and its queue entry carry when GitHub answers the query as asked.
_PR_NODE_KEYS = {"number", "title", "isDraft", "createdAt", "headRefName", "mergeQueueEntry", "headRef", "headRefOid"}


def _complete_pull_request(node: object) -> bool:
    """Whether a PR node has every field the query asked for, each null where GitHub allows it or
    else a value of GitHub's own type (see the enums, Int and DateTime above).

    A field GitHub left out or sent malformed must not read as "not queued", "no CI yet" or "none".
    """
    if not isinstance(node, dict) or not node.keys() >= _PR_NODE_KEYS:
        return False
    # A malformed number would read as a private PR, and a non-boolean draft flag as ready.
    created = node["createdAt"]
    if (not _graphql_int(node["number"], 1) or node["number"] >= 1_000_000_000 or type(node["isDraft"]) is not bool
            or ("isCrossRepository" in node and type(node["isCrossRepository"]) is not bool)
            or not isinstance(node["title"], str)
            or not isinstance(node["headRefName"], str)
            or not isinstance(created, str) or not _DATETIME.fullmatch(created) or panel_values.timestamp(created) is None):
        return False
    queue, head = node["mergeQueueEntry"], node["headRef"]
    # A queue entry, rollup or review context that is present carries a value of GitHub's own type
    # and set; a malformed one must not read as "not queued", "no CI yet" or "none".
    if queue is not None and not (isinstance(queue, dict) and _enum(queue.get("state"), _QUEUE_ENUM)
                                  and _graphql_int(queue.get("position"), 0)):
        return False
    if not isinstance(node["headRefOid"], str) or not node["headRefOid"]:
        return False
    if head is None:
        return True
    commit = _mapping(head).get("target")
    if not isinstance(commit, dict) or not commit.keys() >= {"oid", "statusCheckRollup", "status"}:
        return False
    if not isinstance(commit["oid"], str) or not commit["oid"]:
        return False
    rollup, status = commit["statusCheckRollup"], commit["status"]
    if rollup is not None and not (isinstance(rollup, dict) and _enum(rollup.get("state"), _CI_ENUM)):
        return False
    if status is None:
        return True
    if not isinstance(status, dict) or "context" not in status:
        return False
    context = status["context"]
    return context is None or (isinstance(context, dict) and _enum(context.get("state"), _CI_ENUM))


def _pull_coverage(total: int, pulls: list[Any]) -> dict[str, Any]:
    missing = total - len(pulls)
    missing_heads = sum(isinstance(pr, dict) and "headRef" in pr and not _pr_head(pr) for pr in pulls)
    notes = []
    if missing:
        notes.append(f"Showing {len(pulls)} of {total} open pull requests. {missing} missing. Counts incomplete.")
    if missing_heads:
        notes.append(f"CI count incomplete. Unavailable PR heads: {missing_heads}.")
    return {
        "missing": missing,
        "missing_heads": missing_heads,
        "coverage_note": " ".join(notes) or None,
    }


def compute_pull_requests(project_root: Path, *, tasks_dir: Path | None = None) -> dict[str, Any]:
    """Read every registered project in one GraphQL call, and the PRs' merge states in a second; never raises.

    ``tasks_dir`` is the dispatcher task store. The HTTP route passes the
    monitor context's store, which is not always ``project_root / batch_state``.
    A repository GitHub cannot resolve stays listed as unknown; the rest of the reading survives it.
    """
    records = tasks_dir if tasks_dir is not None else default_tasks_dir()
    observed_at = datetime.now(UTC).isoformat().replace("+00:00", "Z")
    try:
        registry = load_fleet_repos()
    except FleetRepoError:
        return _unknown_pull_requests("registry_unavailable", observed_at)
    goal_keys = goal_status_keys(registry)
    catalog = list(registry.values())
    # Each project is read at its active slug (a transferred row's host-selected one). A row that does not
    # resolve (a dual-slug row without a trusted selector) is that project's unknown row, labelled with its
    # registry slug, never a read of the slug it may have left and never a failed read for the others.
    active: list[str | None] = []
    for row in catalog:
        try:
            active.append(resolve_active_fleet_repo(row.key, repos=registry).active_github)
        except FleetRepoError:
            active.append(None)
    slugs = [slug or row.github for slug, row in zip(active, catalog, strict=True)]
    targets = [(row.key, slug.split("/", 1)[0], slug.split("/", 1)[1], row.local_name)
               for slug, row in zip(slugs, catalog, strict=True)]
    # One invalid slug is that project's unknown row, never a failed read for the others.
    refused: list[str | None] = [
        "repository_resolution_failed" if slug is None
        else None if _REPOSITORY_SLUG.fullmatch(slug) and slug.split("/", 1)[1] not in {".", ".."}
        else "invalid_repository"
        for slug in active
    ]
    valid = [reason is None for reason in refused]
    repositories: list[tuple[str, str, str] | None] = [
        (key, owner, name) if ok else None for ok, (key, owner, name, _display) in zip(valid, targets, strict=True)
    ]

    def unknown(reason: str) -> dict[str, Any]:
        # A whole failed read: every project is unknown, and one refused before the read keeps its own reason.
        rows = [_unreadable_row({"repository": f"{owner}/{name}", "name": display, "key": key}, own or reason,
                                observed_at)
                for (key, owner, name, display), own in zip(targets, refused, strict=True)]
        return {"status": "unknown", "reason": reason, "observed_at": observed_at, "repositories": rows}

    if not any(valid):
        return unknown("invalid_repository" if "invalid_repository" in refused else "repository_resolution_failed")

    deadline = time.monotonic() + PULL_REQUESTS_TIMEOUT_S  # both reads share it: the collector waits 30 s for them
    # Partial data is read per repository; no data at all is a failed read.
    try:
        document, returncode = _graphql_document(
            project_root, _pull_requests_query(repositories, goal_keys), timeout=PULL_REQUESTS_TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return unknown("github_timeout")
    except OSError:
        return unknown("github_unavailable")
    data = _mapping(document).get("data")
    if not isinstance(data, dict):
        return unknown("github_unavailable" if returncode != 0 else "github_invalid_response")
    errored = _errored_fields(document, {f"r{index}" for index, ok in enumerate(valid) if ok})
    if errored is None:
        return unknown("github_unavailable" if returncode != 0 else "github_invalid_response")
    merge_states = _merge_states(project_root, repositories, data, timeout=deadline - time.monotonic())
    rows = []
    for index, (key, owner, name, display) in enumerate(targets):
        repo = data.get(f"r{index}")
        entry: dict[str, Any] = {"repository": f"{owner}/{name}", "name": display, "key": key}
        if not valid[index]:
            rows.append(_unreadable_row(entry, str(refused[index]), observed_at))
            continue
        failed = errored.get(f"r{index}", set())
        # An error on the repository or anywhere in its PRs leaves them unread (GitHub nulls the
        # failed field and keeps its parent), never an empty queue or a PR with no CI.
        if (not isinstance(repo, dict) or not isinstance(repo.get("pullRequests"), dict)
                or failed - {"nameWithOwner", "isPrivate", "defaultBranchRef", "pin", "milestoneIssues"}):
            rows.append(_unreadable_row(entry, "not_readable", observed_at))
            continue
        # Fail closed: anything but an explicit public repository, a registry row that is not public,
        # or a canonical slug other than the one requested (a rename or transfer GitHub followed) is
        # private. An error on either field makes it private too: GitHub nulls a failed field, so a
        # value beside the error is no reading.
        canonical = repo.get("nameWithOwner")
        private = (repo.get("isPrivate") is not False or "isPrivate" in failed
                   or "nameWithOwner" in failed or not isinstance(canonical, str) or not canonical.isascii()
                   or canonical.lower() != f"{owner}/{name}".lower()
                   or not registry_public(catalog[index]))
        nodes = repo["pullRequests"].get("nodes")
        total = repo["pullRequests"].get("totalCount")
        # A missing or null PR node would silently read as fewer open PRs, and a count that is not an
        # integer at least the number of PRs listed is no reading of the open PRs at all.
        if (not isinstance(nodes, list) or not all(_complete_pull_request(node) for node in nodes)
                or len({node["number"] for node in nodes}) != len(nodes)
                or not _graphql_int(total, len(nodes))):
            rows.append(_unreadable_row(entry, "github_invalid_response", observed_at, private=private))
            continue
        _UNKNOWN_SINCE.pop(entry["key"], None)
        nodes = nodes[:PULL_REQUESTS_PER_REPOSITORY]
        rows.append({
            **entry,
            "status": "ok",
            "reason": None,
            "private": private,
            "open_total": total,
            **_pull_coverage(total, nodes),
            "default_branch": _default_branch_ci(repo, errored="defaultBranchRef" in failed),
            "pin": _pin(repo, private=private, errored="pin" in failed, own=key == SELF_KEY),
            "unknown_since": None,
            # Internal: the goal status reads it; no served pull-request row carries it.
            **({"_milestone_issues": _milestone_issues(repo, errored="milestoneIssues" in failed)}
               if key in goal_keys and not private else {}),
            "pull_requests": [
                _pull_request_row({**node, "mergeStateStatus": merge_states.get((f"r{index}", node["number"]))},
                                  private=private, repository=f"{owner}/{name}",
                                  slugs=frozenset(slug.casefold() for slug in catalog[index].slugs if slug.isascii()),
                                  tasks_dir=records)
                for node in nodes
            ],
        })
    if returncode != 0 and not any(row["status"] == "ok" for row in rows):
        # gh failed (rate limit, auth) and no repository came back: a failed read, not "all unreadable".
        return unknown("github_unavailable")
    return {"status": "ok", "reason": None, "observed_at": observed_at, "repositories": rows}


def _live_workers(ctx: MonitorContext, *, cache_only: bool = False) -> dict[str, int] | None:
    """Live workers by claimed repository, or None when the reading is not live."""
    reading = live_worker_reading(ctx, cache_only=cache_only)
    return None if reading is None else reading[0]


def live_worker_reading(ctx: MonitorContext, *, cache_only: bool = False) -> tuple[dict[str, int], float] | None:
    """Live workers by claimed repository and the age of the delegate panel's snapshot, or None when it is not live.

    ``cache_only`` never waits on a dormant writer: it wakes it and reads the stored observation.
    """
    snapshot = active_snapshot(ctx)
    if cache_only:
        stored = snapshot.read_stored(wake=True)
        if stored is None:
            return None
        payload, age = stored
    else:
        try:
            payload, age = snapshot.read()
        except HTTPException:  # snapshot not ready
            return None
    counts = payload.get("live_by_repository") if isinstance(payload, dict) else None
    if age > LIVE_WORKERS_MAX_AGE_S or not isinstance(counts, dict):
        return None
    merged: dict[str, int] = {}
    for claimed, n in counts.items():
        if type(n) is int:  # ASCII claims that differ only in case are one repository
            raw = claimed if isinstance(claimed, str) else str(claimed)
            key = raw.casefold() if raw.isascii() else raw
            merged[key] = merged.get(key, 0) + n
    return merged, age


def _with_live_workers(payload: dict[str, Any], counts: dict[str, int] | None) -> dict[str, Any]:
    """Add each project's live workers, counted over every slug its registry row carries.

    Workers on a repository no row names, or with no usable claim, are counted apart rather than
    dropped. ``None`` is unknown, never zero.
    """
    rows = payload.get("repositories")
    if not isinstance(rows, list):
        return payload
    try:
        catalog = load_fleet_repos()
    except FleetRepoError:
        catalog = {}
    seen = 0
    out = []
    for cached in rows:
        row = cached
        key = row.get("key") if isinstance(row, dict) else None
        repo = catalog.get(key) if isinstance(key, str) else None
        # Older cached rows have the total and the list but no explicit coverage.
        if isinstance(row, dict) and "missing" not in row:
            pulls, total = row.get("pull_requests"), row.get("open_total")
            if isinstance(pulls, list) and _graphql_int(total, len(pulls)):
                row = {**row, **_pull_coverage(total, pulls)}
        if counts is None or repo is None:
            out.append({**row, "live_workers": None} if isinstance(row, dict) else row)
            continue
        live = sum(counts.get(slug, 0) for slug in {slug.casefold() for slug in repo.slugs if slug.isascii()})
        seen += live
        out.append({**row, "live_workers": live})
    return {**payload, "repositories": out,
            "live_workers_unattributed": None if counts is None else max(0, sum(counts.values()) - seen)}


def _pull_requests_cache_key(ctx: MonitorContext) -> str:
    return ctx_scoped_ttl_key(ctx, "git", "pull-requests", ctx.roots.resolved_tasks_dir)


def registry_public(repo: FleetRepo) -> bool:
    """The registry's half of public evidence: a public role and no non-public visibility."""
    return repo.role.startswith("public-") and repo.visibility in (None, "public")


def confirmed_public_by_key(ctx: MonitorContext) -> frozenset[tuple[str, str]]:
    """The one public-visibility authority: ``(registry key, active slug lowercased)`` pairs.

    A pair is confirmed only while all hold now: the current registry row is public
    (:func:`registry_public`) and resolves to that active slug; the stored PR reading is at most
    ``PULL_REQUESTS_FRESHNESS_BOUND_S`` old by both its cache age and its ``observed_at``; and that
    reading has an ``ok`` row for the key, read at exactly that slug, that GitHub reported public.
    Any error is an empty set: nothing is confirmed.
    """
    try:
        registry = load_fleet_repos()
        stored = cache_get_stored(_pull_requests_cache_key(ctx))
    except (FleetRepoError, OSError, RuntimeError):
        return frozenset()
    if stored is None or not isinstance(stored[0], dict):
        return frozenset()
    payload: dict[str, Any] = stored[0]
    cache_age = stored[1]
    observed_age = panel_values.observation_age_s(payload.get("observed_at"))
    if observed_age is None or max(cache_age, observed_age) > PULL_REQUESTS_FRESHNESS_BOUND_S:
        return frozenset()
    rows = payload.get("repositories")
    confirmed: set[tuple[str, str]] = set()
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, dict) or row.get("status") != "ok" or row.get("private") is not False:
            continue
        key, slug = row.get("key"), row.get("repository")
        repo = registry.get(key) if isinstance(key, str) else None
        if repo is None or not isinstance(slug, str) or not slug.isascii() or not registry_public(repo):
            continue
        try:
            active = resolve_active_fleet_repo(repo.key, repos=registry).active_github
        except FleetRepoError:
            continue
        if active.isascii() and slug.lower() == active.lower():
            confirmed.add((repo.key, active.lower()))
    return frozenset(confirmed)


def _withhold_repository_row(row: dict[str, Any]) -> dict[str, Any]:
    """A row without current public confirmation: counts and states only, as a private project shows."""
    return {
        **{k: v for k, v in row.items() if k != "_milestone_issues"},
        "private": True, "pin": {"state": "withheld", "version": None},
        "pull_requests": [
            {
                **{k: v for k, v in pr.items() if k not in ("_head_branch", "_same_repo_branch")},
                "number": None, "title": None, "url": None, "task_reference": None, "created_at": None,
            }
            if isinstance(pr, dict) else pr
            for pr in (row.get("pull_requests") or [])
        ],
    }


def redact_unconfirmed(payload: dict[str, Any], confirmed: frozenset[tuple[str, str]]) -> dict[str, Any]:
    """Withhold the public fields of every row whose ``(key, repository)`` is not confirmed now."""
    rows = payload.get("repositories")
    if not isinstance(rows, list):
        return payload
    out = []
    for row in rows:
        if isinstance(row, dict) and row.get("private") is False:
            key, slug = row.get("key"), row.get("repository")
            if not (isinstance(key, str) and isinstance(slug, str) and (key, slug.lower()) in confirmed):
                row = _withhold_repository_row(row)
        out.append(row)
    return {**payload, "repositories": out}


def stored_goal_fleet(ctx: MonitorContext) -> tuple[dict[str, Any], frozenset[str]]:
    """Distinguish explicitly private rows from public rows that lost confirmation during redaction."""
    stored = cache_get_stored(_pull_requests_cache_key(ctx))
    payload = _mapping(stored[0]) if stored is not None else {}
    rows = payload.get("repositories")
    if not isinstance(rows, list):
        return {}, frozenset()
    private = frozenset(row["key"] for row in rows if isinstance(row, dict)
                        and row.get("private") is True and isinstance(row.get("key"), str))
    return redact_unconfirmed(payload, confirmed_public_by_key(ctx)), private


def stored_pull_requests(ctx: MonitorContext, *, schedule_refresh: bool = True) -> tuple[dict[str, Any], float] | None:
    """The stored PR reading, redacted at serving time by :func:`confirmed_public_by_key`, and its cache age.

    None when nothing is stored. ``schedule_refresh`` starts the single background read when the
    reading has expired; a cache-only reader passes False and never causes a GitHub read.
    """
    key = _pull_requests_cache_key(ctx)
    stored = cache_get_stored(key)
    if stored is None:
        return None
    value, age = stored
    if schedule_refresh and age >= PULL_REQUESTS_TTL_S:
        project_root, records = ctx.roots.project_root, ctx.roots.resolved_tasks_dir
        schedule_cache_refresh(key, PULL_REQUESTS_TTL_S, lambda: compute_pull_requests(project_root, tasks_dir=records))
    payload = value if isinstance(value, dict) else _unknown_pull_requests(
        "cache_invalid", datetime.now(UTC).isoformat().replace("+00:00", "Z"))
    return redact_unconfirmed(payload, confirmed_public_by_key(ctx)), age


def warm_pull_requests(ctx: MonitorContext) -> None:
    """Warm the existing request-owned single flight off-loop if the cache is cold or expired."""
    key = _pull_requests_cache_key(ctx)
    schedule_cache_refresh(
        key,
        PULL_REQUESTS_TTL_S,
        lambda: compute_pull_requests(ctx.roots.project_root, tasks_dir=ctx.roots.resolved_tasks_dir),
        should_refresh=lambda: cache_get(key, PULL_REQUESTS_TTL_S) is None,
    )


async def refresh_pull_requests_periodically(ctx: MonitorContext) -> None:
    """Keep the PR snapshot warm so a visit does not start on an expired cache.

    Sleeps until the stored snapshot reaches ``PULL_REQUESTS_TTL_S`` before
    scheduling the next background refresh, so the real cache refresh cadence
    matches ``PULL_REQUESTS_FRESHNESS_BOUND_S`` without redundant GitHub reads.
    """
    key = _pull_requests_cache_key(ctx)
    while True:
        stored = cache_get_stored(key)
        if stored is not None and stored[1] < PULL_REQUESTS_TTL_S:
            await asyncio.sleep(max(1.0, PULL_REQUESTS_TTL_S - stored[1]))
            continue
        if stored is None:
            await asyncio.sleep(PULL_REQUESTS_TTL_S)
            warm_pull_requests(ctx)
            continue
        warm_pull_requests(ctx)
        await asyncio.sleep(PULL_REQUESTS_TTL_S)


@router.get("/pull-requests")
async def pull_requests(ctx: MonitorContext = Depends(get_ctx), view: str | None = None) -> JSONResponse:
    """Open PRs, CI rollup, cross-family review status and merge-queue position per fleet repository.

    Two GraphQL calls refreshed at most every two minutes. An expired reading is
    served at once with its true age while one background read replaces it, so
    a page never waits on GitHub after the first read. ``status: unknown`` with
    a ``reason`` when GitHub cannot be read, never an empty "no PRs" list.
    The heading is ``unavailable`` only when no repository loaded. A repository
    that loaded beside one that did not stays visible as ``stale``, at the age
    of that reading. Repository row statuses are unchanged.
    """
    # The record check reads this store. A key scoped only by project root
    # would reuse another context's authorization.
    key = _pull_requests_cache_key(ctx)
    project_root = ctx.roots.project_root

    def compute() -> dict[str, Any]:
        return compute_pull_requests(project_root, tasks_dir=ctx.roots.resolved_tasks_dir)

    if cache_get_stored(key) is None:
        await cache_get_or_compute_async(key, PULL_REQUESTS_TTL_S, compute)
    # Public fields are served only for rows confirmed public now, exactly as the steering view reads them.
    stored = await asyncio.to_thread(stored_pull_requests, ctx)
    payload = stored[0] if stored is not None else _unknown_pull_requests(
        "cache_invalid", datetime.now(UTC).isoformat().replace("+00:00", "Z"))
    if isinstance(payload.get("repositories"), list):
        payload = {**payload, "repositories": [
            {**{k: v for k, v in r.items() if k != "_milestone_issues"},
             "pull_requests": [{k: v for k, v in p.items() if k not in ("_head_branch", "_same_repo_branch")} if isinstance(p, dict) else p
                               for p in r["pull_requests"]]}
            if isinstance(r, dict) and isinstance(r.get("pull_requests"), list) else r
            for r in payload["repositories"]
        ]}
    # A loaded repository is a row the panel can show. An unknown row is a gap
    # in that reading, not an empty panel, so it must not discard the other age.
    counts = await asyncio.to_thread(_live_workers, ctx)
    payload = _with_live_workers(payload, counts)
    raw_repositories = payload.get("repositories")
    rows = raw_repositories if isinstance(raw_repositories, list) else []
    usable = [repo for repo in rows if isinstance(repo, dict) and repo.get("status") == "ok"]
    if view == "monitor":
        monitor = await asyncio.to_thread(monitor_projects)
        visible = monitor.repository_rows(rows, "pull_requests")
        incomplete = len(usable) != len(rows) or monitor.reason is not None
        payload = {**payload, "repositories": visible, "monitor": monitor.catalog(), "coverage_partial": incomplete}
        rows = visible
        usable = [repo for repo in visible if repo.get("status") == "ok"]
    return JSONResponse(content=payload, headers=panel_values.snapshot_headers(
        # Periodic 120 s background refresh keeps stored age within the TTL;
        # allow two 30 s page cycles and collection/HTTP margin in the bound.
        panel_values.observation_age_s(payload.get("observed_at")) if usable else None,
        PULL_REQUESTS_FRESHNESS_BOUND_S,
        unavailable=not usable,
        stale=bool(usable) and len(usable) != len(rows),
    ))


def _default_cleanup(ctx: MonitorContext) -> CleanupReport | dict[str, Any]:
    report = compute_git_cleanup(ctx.roots.live_repo_root, tasks_dir=ctx.roots.batch_state_dir / "tasks")
    # A report that names its own failure is a dict, which the cache refuses to keep (``reports_failure``).
    return report if report.error is None else report.model_dump(mode="json")


def _repo_leftovers(ctx: MonitorContext, repo: str) -> dict[str, Any]:
    return compute_repo_leftovers(ctx.roots.project_root, repo, tasks_dir=ctx.roots.batch_state_dir / "tasks", ctx=ctx)


_default_cleanup_swr = swr_route("git-cleanup", GIT_CLEANUP_TTL_S)(_default_cleanup)
# ``repo`` is checked against the registry before it reaches the cache, so the key set stays bounded.
_repo_leftovers_swr = swr_route("git-leftovers", LEFTOVERS_TTL_S, vary=("repo",))(_repo_leftovers)


def stored_repo_leftovers(ctx: MonitorContext, repo: str) -> tuple[object, float] | None:
    """The report ``/cleanup?repo=`` last stored for ``repo`` (unredacted) and its age; never computes one."""
    stored: tuple[object, float] | None = _repo_leftovers_swr.stored(ctx, repo=repo)  # type: ignore[attr-defined]
    return stored


async def refresh_repo_leftovers_periodically(ctx: MonitorContext) -> None:
    """Keep the same reports warm for the dashboard and the cache-only scrape."""
    while True:
        try:
            registry = await asyncio.to_thread(load_fleet_repos)
        except FleetRepoError:
            registry = {}
        for key in registry:
            await _repo_leftovers_swr(ctx=ctx, repo=key, _swr_response=Response())
        await asyncio.sleep(LEFTOVERS_TTL_S / 2)


@router.get("/cleanup", response_model=CleanupReport, response_model_exclude_none=True)
async def git_cleanup(response: Response, repo: str | None = None, ctx: MonitorContext = Depends(get_ctx)) -> Any:
    """Classify stale branches and removable worktrees without changing git state.

    Served from the last report with its true age (``X-Snapshot-Age-S``);
    ``computed_at`` names when that report was taken. Git that cannot list the
    branches or worktrees answers 200 with ``availability: unavailable`` and an ``error``
    (the lists are empty because the read failed), and that answer is never kept.

    ``?repo=<fleet repository key>`` answers instead with the leftovers of that repository
    (see :func:`compute_repo_leftovers`): its local branches, live remote branches and worktrees, each with a
    ``class`` (open PR, running task, merged, closed, no-PR, protected; ``unknown`` while a read it needs
    failed), the PR and issue it belongs to, and counts for the hygiene success measures, the entries with no
    issue link and GitHub's open pull request and issue counts. An unknown key is a
    404. ``availability`` is ``ok``, ``partial`` or ``unavailable`` with ``error`` naming each failed section;
    the first read of a repository answers ``pull_requests: warming`` while its PR history loads. A repository
    not confirmed public now keeps classes and counts only.
    """
    if repo is None:
        return await _default_cleanup_swr(ctx=ctx, _swr_response=response)
    try:
        registry = await asyncio.to_thread(load_fleet_repos)
    except FleetRepoError:
        raise HTTPException(status_code=503, detail="registry_unavailable") from None
    if repo not in registry:
        raise HTTPException(status_code=404, detail="unknown_repository")
    freshness = Response()
    report = await _repo_leftovers_swr(ctx=ctx, repo=repo, _swr_response=freshness)
    confirmed = await asyncio.to_thread(confirmed_public_by_key, ctx)
    public = (repo, str(report.get("repository")).lower()) in confirmed
    payload = {**report, "public": True} if public else withhold_leftovers(report)
    # Only the freshness headers: the stand-in response's own length and type would describe an empty body.
    headers = {name: value for name, value in freshness.headers.items() if name.lower().startswith(("x-snapshot-", "cache-control"))}
    return JSONResponse(content=payload, headers=headers)
