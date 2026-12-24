"""Snapshot, attribute and fingerprint primary-checkout dirt per shell call (#11253).

``guard-primary-checkout-write.py`` decides from the text of a shell command,
so a launched script that ``cd``s into the primary checkout and redirects to a
relative path writes there unseen. This module backs a second, observational
layer: ``audit-primary-checkout-dirt.py`` takes a snapshot of the protected
primary checkout's ``git status`` before each shell call and compares it after
the call. The audit state directory holds records of paths that become dirty
during the call. Paths already dirty before the call are never attributed to
it. Git-ignored paths never appear,
because ``git status`` omits them.

Attribution is temporal: a path is attributed to every call whose window saw
it appear, so a concurrent writer (another session or the operator) can be
attributed to an overlapping call. The cleanup command therefore refuses a
file that another session's record also claims, and any file whose identity or
content changed after the record was written.

Each record names the writer: the dispatch task and agent the dispatcher bound
to the session, when it runs as a dispatch worker. It also says whether the
dirtied checkout belongs to the validated host inventory or is a separate
checkout on a protected branch, such as a worker's scratch clone. From the
standalone CTO workspace both native adapters audit all registered protected
primaries, even when the tool runs elsewhere. Other sessions audit the tool
cwd and project (default product if omitted, machinery and product for a
non-Git project). Linked worktrees resolve to their own primary.

Threat model: this is a safety net for honest-agent mistakes plus attribution.
A malicious process running as the same user can bypass or falsify it (edit
the state directory, write between snapshots, or skip the hooks entirely).

Cost: two ``git status --porcelain=v1 -z --untracked-files=all`` runs per protected
root per shell call, with ``GIT_OPTIONAL_LOCKS=0`` so the probe never rewrites the index. When
the second run shows new paths, a confirmation run follows once any concurrent
Git operation in the primary releases its lock (waiting at most
:data:`SETTLE_TIMEOUT_S`) and replaces it, so a fast-forward by another process
that leaves a clean tree is not attributed. Each run is bounded by :data:`GIT_TIMEOUT_S` and :data:`MAX_ENTRIES`; only new
untracked entries are fingerprinted, at most :data:`MAX_FINGERPRINTS` of them,
and only files up to :data:`MAX_HASH_BYTES` are hashed.

Late looks: on a busy host a status can exceed its deadline, or the provider can end the hook. The
snapshot file then stays, and the next look at the same checkout names every path that is dirty now
and was not in it (:func:`unfinished_snapshots`). Such a path is named but gets no record, because
the wider window does not prove which call wrote it and a record permits the cleanup command to
delete the file.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import stat
import subprocess
import time
from collections.abc import Iterable, Mapping
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from pathlib import Path

from lu_machinery import host_context
from lu_machinery.common import json_depth
from lu_machinery.common.git_context import sanitized_git_env
from lu_machinery.common.repo_root import configured_state_root
from lu_machinery.guardrails import worktree_containment as wc

SCHEMA = "primary-dirt-audit.v1"
STATE_NAMESPACE = ("learn-ukrainian", "primary-dirt-audit")
GIT_TIMEOUT_S = 3.0
MAX_ENTRIES = 20_000
MAX_FINGERPRINTS = 200
MAX_HASH_BYTES = 8 * 1024 * 1024
MAX_COMMAND_CHARS = 4000
SNAPSHOT_TTL_S = 6 * 3600
MAX_GC_PER_CALL = 500
# An older snapshot has lost its comparison.
ORPHAN_AFTER_S = 15 * 60  # not-a-parameter: must exceed the provider's 10 minute limit for a foreground call
# Bounded wait for a concurrent Git operation in the primary before the confirmation pass.
SETTLE_TIMEOUT_S = 1.0
SETTLE_POLL_S = 0.02
# The dispatcher binds each worker to its task and agent (dispatcher/environment.py).
DISPATCH_TASK_ENV = "LEARN_UKRAINIAN_DISPATCH_TASK_ID"
DISPATCH_AGENT_ENV = "LEARN_UKRAINIAN_DISPATCH_AGENT"
# The task-id grammar dispatch enforces (dispatcher/store.record_path); agent names fit it too.
_DISPATCH_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")


class AuditError(RuntimeError):
    """A snapshot or record could not be taken; the call is unauditable."""


class LateLook(AuditError):
    """Git gave no answer now. The checkout may be dirty, and a later look must say so."""


# ---------------------------------------------------------------------------
# state directory
# ---------------------------------------------------------------------------


def state_dir(environ: Mapping[str, str] | None = None) -> Path:
    """The configured runtime state, or the per-user XDG audit directory."""
    env = os.environ if environ is None else environ
    runtime_root = configured_state_root(env)
    if runtime_root is not None:
        return runtime_root / ".agent" / STATE_NAMESPACE[-1]
    configured = env.get("XDG_STATE_HOME", "")
    if configured and Path(configured).is_absolute():
        base = Path(configured)
    else:
        base = Path(env.get("HOME") or Path.home()) / ".local" / "state"
    return base.joinpath(*STATE_NAMESPACE)


def _ensure_dir(path: Path) -> Path:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink() or not path.is_dir():
        raise AuditError(f"audit state path is not a real directory: {path}")
    return path


def key(*parts: str) -> str:
    """Filesystem-safe digest of untrusted identifiers (session and tool-use ids)."""
    return hashlib.sha256("\0".join(parts).encode("utf-8", "surrogateescape")).hexdigest()[:32]


def snapshot_path(state: Path, session_id: str, tool_use_id: str) -> Path:
    return state / "snapshots" / f"{key(session_id, tool_use_id)}.json"


def session_records_dir(state: Path, session_id: str) -> Path:
    return state / "records" / key(session_id)


def write_json_atomic(path: Path, data: object) -> None:
    _ensure_dir(path.parent)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(4)}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def append_jsonl(path: Path, data: object) -> None:
    _ensure_dir(path.parent)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as handle:
        handle.write(json.dumps(data, ensure_ascii=False, sort_keys=True) + "\n")


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="microseconds").replace("+00:00", "Z")


# ---------------------------------------------------------------------------
# git probes (read-only; never take optional locks in the primary)
# ---------------------------------------------------------------------------


def _git(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = sanitized_git_env()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        return subprocess.run(
            ["git", "-C", str(root), *args],
            capture_output=True,
            text=True,
            errors="surrogateescape",
            check=False,
            env=env,
            timeout=GIT_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired as exc:
        raise LateLook(f"git {args[0]} exceeded {GIT_TIMEOUT_S:g}s in {root}") from exc
    except OSError as exc:
        raise LateLook(f"git unavailable: {exc}") from exc


def status_entries(root: Path, pathspec: str | None = None) -> dict[str, str]:
    """Map each dirty, non-ignored path under ``root`` to its porcelain ``XY`` code."""
    args = ["status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames"]
    if pathspec is not None:
        args += ["--", f":(literal){pathspec}"]
    proc = _git(root, *args)
    if proc.returncode != 0:
        raise AuditError(f"git status failed in {root}: {(proc.stderr or proc.stdout).strip()}")
    entries: dict[str, str] = {}
    for raw in proc.stdout.split("\0"):
        if len(raw) < 4:
            continue
        entries[raw[3:]] = raw[:2]
        if len(entries) > MAX_ENTRIES:
            raise AuditError(f"primary checkout {root} has more than {MAX_ENTRIES} dirty entries")
    return entries


def look(roots: Iterable[Path]) -> dict[Path, dict[str, str] | AuditError]:
    """One status of each root, side by side, so all of them together take one deadline and not the sum."""

    def one(root: Path) -> dict[str, str] | AuditError:
        try:
            return status_entries(root)
        except AuditError as exc:
            return exc

    roots = list(roots)
    with ThreadPoolExecutor(max(1, len(roots))) as pool:
        return dict(zip(roots, pool.map(one, roots), strict=True))


def settle_git_operation(root: Path, timeout: float = SETTLE_TIMEOUT_S) -> None:
    """Wait, at most ``timeout`` seconds, while a Git operation holds the primary's index or HEAD lock.

    A fast-forward or checkout run by another process rewrites tracked files
    under ``index.lock`` before it commits the index and moves the branch, so
    ``git status`` inside that window lists the files as modified. A stale lock
    only costs the bounded wait.
    """
    proc = _git(root, "rev-parse", "--absolute-git-dir", "--symbolic-full-name", "HEAD")
    if proc.returncode != 0:
        return
    lines = proc.stdout.splitlines()
    if not lines or not Path(lines[0]).is_absolute():
        return
    git_dir = Path(lines[0])
    locks = [git_dir / "index.lock", git_dir / "HEAD.lock"]
    if len(lines) > 1 and lines[1].startswith("refs/") and split_relpath(lines[1]) is not None:
        locks.append(git_dir / f"{lines[1]}.lock")
    deadline = time.monotonic() + timeout
    while any(os.path.lexists(lock) for lock in locks):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return
        time.sleep(min(SETTLE_POLL_S, remaining))


def is_tracked(root: Path, relpath: str) -> bool:
    proc = _git(root, "ls-files", "-z", "--cached", "--", f":(literal){relpath}")
    if proc.returncode != 0:
        raise AuditError(f"git ls-files failed in {root}: {proc.stderr.strip()}")
    return bool(proc.stdout.strip("\0"))


def protected_primary_roots(candidates: Iterable[str | Path | None]) -> list[Path]:
    """Distinct primary checkout roots on a protected branch owning any candidate path."""
    roots: list[Path] = []
    for candidate in candidates:
        if not candidate:
            continue
        try:
            root = wc.resolve_main_root(candidate)
            if root not in roots and wc.is_protected_branch(root):
                roots.append(root)
        except Exception:
            continue
    return roots


def configured_primary_roots(
    env: Mapping[str, str],
    *,
    context: host_context.HostContext | None = None,
    candidates: Iterable[str | Path | None] = (),
    errors: dict[str, str] | None = None,
) -> frozenset[Path] | None:
    """Validated registered roots for this observation, or legacy environment roots.

    A native hook has already validated machinery and the default product.
    Check only additional candidates against the same packaged identities.
    Direct callers without a binding use the primary and product settings.

    A product that is not a Git checkout adds nothing. Any other failure to read
    the configuration returns None, so a caller never calls a root unconfigured
    on a guess.
    """
    from lu_machinery.common.repo_root import configured_primary_root, product_root

    if context is not None:
        from lu_machinery.common.git_credentials import canonical_origins, repository_registry

        roots = {context.repos["machinery"], context.repos[context.products[context.default_product].repo]}
        selected = {Path(path) for path in candidates if path} - roots
        registry = repository_registry(host_context.REGISTRY_PATH)
        for key, root in context.repos.items():
            if root not in selected:
                continue
            row = registry[key]
            origins = canonical_origins({"github": row["github"], "transport": row.get("transport", "ssh")})
            try:
                host_context._check_repo(root, origins)
            except host_context.HostContextError as exc:
                if errors is not None:
                    errors[str(root)] = exc.code
            else:
                roots.add(root)
        return frozenset(roots)

    roots = set()
    try:
        primary = configured_primary_root(env)
        if primary is not None:
            roots.add(wc.resolve_main_root(primary))
        with contextlib.suppress(wc.NotAGitRepositoryError):
            roots.add(wc.resolve_main_root(product_root(env=env)))
    except Exception:
        return None
    return frozenset(roots) or None


def dispatch_writer(env: Mapping[str, str]) -> tuple[str | None, str | None]:
    """The dispatch task id and agent bound to this process; None for each unset or malformed one."""

    def bound(name: str) -> str | None:
        value = env.get(name, "")
        return value if _DISPATCH_NAME.fullmatch(value) and ".." not in value else None

    return bound(DISPATCH_TASK_ENV), bound(DISPATCH_AGENT_ENV)


# ---------------------------------------------------------------------------
# no-follow filesystem access below a root
# ---------------------------------------------------------------------------


def split_relpath(relpath: object) -> list[str] | None:
    """Components of a safe repository-relative path, or None when it could escape."""
    if not isinstance(relpath, str) or not relpath or "\0" in relpath or relpath.startswith("/"):
        return None
    parts = relpath.split("/")
    if any(part in {"", ".", "..", ".git"} for part in parts):
        return None
    return parts


def open_parent(root: Path, parts: list[str]) -> int:
    """Open the parent directory of ``parts`` below ``root`` without following any symlink.

    Raises ``OSError`` (``ELOOP``/``ENOTDIR`` for a symlinked or non-directory
    component, ``ENOENT`` when a component is gone).
    """
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(root, flags)
    try:
        for part in parts[:-1]:
            child = os.open(part, flags, dir_fd=fd)
            os.close(fd)
            fd = child
    except BaseException:
        os.close(fd)
        raise
    return fd


def _kind(mode: int) -> str:
    if stat.S_ISREG(mode):
        return "file"
    if stat.S_ISLNK(mode):
        return "symlink"
    if stat.S_ISDIR(mode):
        return "directory"
    return "other"


def _sha256_at(dir_fd: int, name: str, expected: os.stat_result) -> str | None:
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
    fd = os.open(name, flags, dir_fd=dir_fd)
    try:
        current = os.fstat(fd)
        if (current.st_dev, current.st_ino) != (expected.st_dev, expected.st_ino):
            return None
        digest = hashlib.sha256()
        remaining = MAX_HASH_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, min(1 << 20, remaining))
            if not chunk:
                break
            digest.update(chunk)
            remaining -= len(chunk)
        return None if remaining <= 0 else digest.hexdigest()
    finally:
        os.close(fd)


def fingerprint(root: Path, relpath: str) -> dict[str, object] | None:
    """Identity and content of ``root/relpath`` read without following symlinks, or None."""
    parts = split_relpath(relpath)
    if parts is None:
        return None
    try:
        dir_fd = open_parent(root, parts)
    except OSError:
        return None
    try:
        info = os.stat(parts[-1], dir_fd=dir_fd, follow_symlinks=False)
        result: dict[str, object] = {
            "kind": _kind(info.st_mode),
            "dev": info.st_dev,
            "ino": info.st_ino,
            "size": info.st_size,
            "mtime_ns": info.st_mtime_ns,
            "sha256": None,
        }
        if result["kind"] == "file" and info.st_size <= MAX_HASH_BYTES:
            result["sha256"] = _sha256_at(dir_fd, parts[-1], info)
        return result
    except OSError:
        return None
    finally:
        os.close(dir_fd)


# ---------------------------------------------------------------------------
# hook phases
# ---------------------------------------------------------------------------


def take_snapshot(
    state: Path, session_id: str, tool_use_id: str, candidates: Iterable[str | Path | None],
    *, context: host_context.HostContext | None = None,
) -> dict:
    """Record the dirty entries of every protected primary root before a shell call.

    ``late`` lists the roots without an answer in time. It is written first with every candidate,
    so a process that is ended during a look still leaves its question behind.
    """
    roots: dict[str, dict[str, str]] = {}
    errors: dict[str, str] = {}
    candidates = [candidate for candidate in candidates if candidate]
    snapshot = {
        "schema": SCHEMA,
        "session_id": session_id,
        "tool_use_id": tool_use_id,
        "created_at": utc_now(),
        "roots": roots,
        "late": [str(candidate) for candidate in candidates],
        "errors": errors,
    }
    path = snapshot_path(state, session_id, tool_use_id)
    write_json_atomic(path, snapshot)
    if context is not None:
        configured_primary_roots(os.environ, context=context, candidates=candidates, errors=errors)
        candidates = [root for root in candidates if str(root) not in errors]
    late = snapshot["late"] = []
    for root, answer in look(protected_primary_roots(candidates)).items():
        if isinstance(answer, LateLook):
            late.append(str(root))
        elif isinstance(answer, AuditError):
            errors[str(root)] = str(answer)
        else:
            roots[str(root)] = answer
    write_json_atomic(path, snapshot)
    return snapshot


def collect_stale_snapshots(state: Path, now: float | None = None) -> int:
    """Delete snapshots whose post phase never ran (denied or cancelled calls)."""
    directory = state / "snapshots"
    if not directory.is_dir():
        return 0
    cutoff = (time.time() if now is None else now) - SNAPSHOT_TTL_S
    removed = 0
    with os.scandir(directory) as entries:
        for index, entry in enumerate(entries):
            if index >= MAX_GC_PER_CALL:
                break
            try:
                if entry.is_file(follow_symlinks=False) and entry.stat(follow_symlinks=False).st_mtime < cutoff:
                    os.unlink(entry.path)
                    removed += 1
            except OSError:
                continue
    return removed


def _load_snapshot(path: Path, session_id: str, tool_use_id: str) -> dict | None:
    try:
        data = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=512)
    except (OSError, ValueError):
        return None
    if (
        not isinstance(data, dict)
        or data.get("schema") != SCHEMA
        or data.get("session_id") != session_id
        or data.get("tool_use_id") != tool_use_id
        or not isinstance(data.get("roots"), dict)
    ):
        return None
    return data


def unfinished_snapshots(state: Path, session_id: str, current: Path) -> list[tuple[Path, dict]]:
    """Snapshots whose comparison is still owed, oldest first.

    Either this session's call ended (``command`` is set then) and its look was late or cut off, or
    the snapshot is older than any running call: its hook never started, its session ended, or the
    call was refused.
    """
    found = []
    cutoff = time.time() - ORPHAN_AFTER_S
    for path in (state / "snapshots").glob("*.json"):
        with contextlib.suppress(OSError):
            data = load_record(path) if path != current else None
            if data is None or not isinstance(data.get("roots"), dict):
                continue
            if path.stat().st_mtime < cutoff or (data.get("session_id") == session_id and "command" in data):
                found.append((path, data))
    return sorted(found, key=lambda item: str(item[1].get("created_at")))


def _keep_unfinished(path: Path, snapshot: dict, answered: Iterable[str]) -> None:
    """Drop the answered roots from a snapshot, and the file once nothing is owed."""
    done = set(answered)
    roots = {root: entries for root, entries in snapshot["roots"].items() if root not in done}
    late = [root for root in snapshot.get("late") or [] if root not in done]
    if roots or late:
        write_json_atomic(path, {**snapshot, "roots": roots, "late": late})
    else:
        path.unlink(missing_ok=True)


def finish_call(
    state: Path,
    *,
    session_id: str,
    tool_use_id: str,
    command: str,
    cwd: str,
    hook_event: str,
    tool_name: str,
    candidates: Iterable[str | Path | None],
    environ: Mapping[str, str] | None = None,
    context: host_context.HostContext | None = None,
) -> dict:
    """Compare against the pre-call snapshot and write one record per dirtied root.

    Returns ``{"records": [...], "late": [...], "unaudited": {root: reason}}``. A
    record is written only for a root that gained at least one dirty path.
    ``late`` names dirty paths of calls whose own look before or after was late;
    a root whose look is late now stays owed for the next call. Native hooks
    pass their validated inventory and resolved candidates. Direct callers
    without a binding retain the environment-based classification.
    """
    env = os.environ if environ is None else environ
    path = snapshot_path(state, session_id, tool_use_id)
    snapshot = _load_snapshot(path, session_id, tool_use_id)
    unaudited: dict[str, str] = {}
    records: list[dict] = []
    named: list[dict] = []
    result: dict = {"records": records, "late": named, "unaudited": unaudited}

    if snapshot is None:
        snapshot = {
            "schema": SCHEMA, "session_id": session_id, "tool_use_id": tool_use_id, "created_at": utc_now(),
            "roots": {}, "late": [str(candidate) for candidate in candidates if candidate], "errors": {},
        }
    # Say that the call ended before the slow part: if this process is ended too, the next call compares.
    snapshot["command"] = command[:MAX_COMMAND_CHARS]
    write_json_atomic(path, snapshot)
    # Listed before the look, so every call in the list ended before what the look sees.
    owed = [(path, snapshot), *unfinished_snapshots(state, session_id, path)]
    # The shell can change cwd. Revalidate the snapshot's registered roots,
    # never intersect them with the post-call directory selection.
    configured = configured_primary_roots(
        env, context=context, candidates=[*snapshot["roots"], *(snapshot.get("late") or [])], errors=unaudited,
    )

    for root_text, reason in (snapshot.get("errors") or {}).items():
        unaudited[str(root_text)] = f"pre-call snapshot failed: {reason}"

    # A cut-off snapshot lists every candidate, also those on a branch that is not protected.
    unknown = protected_primary_roots(root for root in snapshot.get("late") or [] if root not in unaudited)
    snapshot["late"] = [str(root) for root in unknown]

    truncated = len(command) > MAX_COMMAND_CHARS
    task_id, agent = dispatch_writer(env)
    # The X-Agent trailer the dispatcher asks its workers to write is <agent>/<task id>.
    x_agent = f"{agent}/{task_id}" if task_id and agent else env.get("LU_X_AGENT_TRAILER", "")
    answers = look([*(Path(text) for text in snapshot["roots"] if text not in unaudited), *unknown])
    late_now = {str(root) for root, answer in answers.items() if isinstance(answer, LateLook)}
    for root, answer in answers.items():
        root_text = str(root)
        if isinstance(answer, AuditError):
            unaudited[root_text] = str(answer)
            if root_text in late_now:
                unaudited[root_text] += "; the next call in this session names what this one left"
            continue
        after = answer
        before = snapshot["roots"].get(root_text)
        earlier = [
            (call, call["roots"].get(root_text)) for _, call in reversed(owed)
            if root_text in call["roots"] or root_text in (call.get("late") or [])
        ]
        if not any(set(after) - set(entries or ()) for _, entries in earlier):
            continue
        # Another process moving the primary's HEAD (a fast-forward of main) shows
        # its files as dirty until it finishes; a clean tree after it is not dirt.
        # Once any Git operation settles, the confirmation pass is the observation:
        # every path dirty then and not before is attributed, including one that
        # first appeared during the wait. If it cannot run, keep the first pass.
        with contextlib.suppress(AuditError):
            settle_git_operation(root)
            after = status_entries(root)
        new_paths = sorted(set(after) - set(before)) if before is not None else []
        told = set(new_paths)
        # A call with a look before it says more than one without, so it names a path first.
        for call, entries in sorted(earlier, key=lambda item: item[1] is None):
            paths = sorted(set(after) - set(entries or ()) - told)
            if not paths:
                continue
            told.update(paths)
            named.append({
                "primary_root": root_text, "entries": [{"path": p, "xy": after[p]} for p in paths],
                "session_id": call["session_id"], "command": call.get("command"),
                "since": None if entries is None else call["created_at"],
            })
            append_jsonl(state / "audit.jsonl", {
                "event": "primary_dirt_named_late", "session_id": session_id, "tool_use_id": tool_use_id,
                "late_session_id": call["session_id"], "late_tool_use_id": call["tool_use_id"],
                "primary_root": root_text, "paths": paths[:50], "path_count": len(paths), "at": utc_now(),
            })
        if not new_paths or before is None:
            continue
        changed = sorted(p for p in set(after) & set(before) if after[p] != before[p])
        entries = []
        for index, relpath in enumerate(new_paths):
            xy = after[relpath]
            kind = "untracked" if xy == "??" else "tracked"
            with_fingerprint = kind == "untracked" and index < MAX_FINGERPRINTS
            entries.append(
                {
                    "path": relpath,
                    "xy": xy,
                    "kind": kind,
                    "fingerprint": fingerprint(root, relpath) if with_fingerprint else None,
                }
            )
        record = {
            "schema": SCHEMA,
            "record_id": f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%S%fZ')}-{secrets.token_hex(4)}",
            "session_id": session_id,
            "tool_use_id": tool_use_id,
            "hook_event_name": hook_event,
            "tool_name": tool_name,
            "x_agent": x_agent,
            "task_id": task_id,
            "agent": agent,
            "command": command[:MAX_COMMAND_CHARS],
            "command_truncated": truncated,
            "cwd": cwd,
            "primary_root": root_text,
            # False: a separate checkout. None: the configuration is unreadable.
            "configured_primary": None if configured is None else root in configured,
            "snapshot_taken_at": snapshot.get("created_at"),
            "created_at": utc_now(),
            "entries": entries,
            "status_changed": [{"path": p, "before": before[p], "after": after[p]} for p in changed],
        }
        write_json_atomic(session_records_dir(state, session_id) / f"{record['record_id']}.json", record)
        append_jsonl(
            state / "audit.jsonl",
            {
                "event": "primary_dirt_attributed",
                "record_id": record["record_id"],
                "session_id": session_id,
                "tool_use_id": tool_use_id,
                "task_id": task_id,
                "primary_root": root_text,
                "configured_primary": record["configured_primary"],
                "paths": new_paths[:50],
                "path_count": len(new_paths),
                "at": record["created_at"],
            },
        )
        records.append(record)
    _keep_unfinished(path, snapshot, {*snapshot["roots"], *snapshot["late"]} - late_now)
    looked = {str(root) for root, answer in answers.items() if isinstance(answer, dict)}
    for other, call in owed[1:]:
        if looked & {*call["roots"], *(call.get("late") or [])}:
            _keep_unfinished(other, call, looked)
    return result


def load_record(path: Path) -> dict | None:
    try:
        data = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=512)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and data.get("schema") == SCHEMA else None


def iter_records(state: Path) -> Iterable[tuple[Path, dict]]:
    """Every readable record in the state directory, across all sessions."""
    base = state / "records"
    if not base.is_dir() or base.is_symlink():
        return
    for session_dir in sorted(base.iterdir()):
        if session_dir.is_symlink() or not session_dir.is_dir():
            continue
        for record_path in sorted(session_dir.glob("*.json")):
            if record_path.is_symlink():
                continue
            record = load_record(record_path)
            if record is not None:
                yield record_path, record
