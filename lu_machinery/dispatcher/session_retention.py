"""Retain ended agent sessions (conversation and transcript only) for 48 hours (#3975).

Sandboxed runs (local read-only AGY, local and placed read-only Codex/Claude, placed read-only AGY)
execute inside private temporary homes that are deleted on exit. Before that temporary scratch is
removed, this module exports ONLY allowlisted session files (conversation DB/protobuf and transcript
JSONL) into a private ``0700`` ``kept-sessions/<task_id>.<run_nonce>/`` directory, never copying
sign-in tokens, OAuth files, API keys, settings, MCP configs, caches, temporary files or checkouts.

Workspace-write runs already store their sessions in the CLI's native home (kept 7-14 days by
existing retention). For those runs, this module records the session ID, server, account and native
location on the task record. When a run produced no session (refused before launch, crashed before
writing one, or export refused), the record explicitly notes ``status: "missing"`` and why.

Normal cleanup (``worker.settle_left_worktrees`` on main, ``hands_serve.Host.list`` on peers, and
``hygiene.tmp_sweep``) removes kept session directories once their 48-hour retention window elapses.
"""

from __future__ import annotations

import contextlib
import errno
import json
import os
import re
import stat
import time
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from lu_machinery.common import json_depth, task_scratch
from lu_machinery.common.jsonl import jsonl_lines
from lu_machinery.common.scratch import ensure_scratch_root, resolve_scratch_root

SCHEMA = "session-retention.v1"
RETENTION_SECONDS = 48 * 3600  # not-a-parameter: issue #3975 48h session retention floor
KEPT_DIR_NAME = "kept-sessions"
META_FILENAME = "session-meta.json"
MAX_SESSION_BYTES = 128 * 1024 * 1024  # not-a-parameter: per-session export safety ceiling
MAX_SESSION_FILES = 2048  # not-a-parameter: per-session exported file count safety ceiling
MAX_SESSION_DEPTH = 16  # not-a-parameter: directory depth ceiling under brain/<uuid>
STAGING_STALE_SECONDS = 3600  # not-a-parameter: abandoned staging directory cleanup age
_META_MAX_BYTES = 65536  # not-a-parameter: bounded read ceiling for session-meta.json
_COPY_CHUNK_BYTES = 65536  # not-a-parameter: stream copy buffer size

_AGY_FORMAT = "agy"  # not-a-parameter: CLI session format identifier
_CODEX_FORMAT = "codex"  # not-a-parameter: CLI session format identifier
_CLAUDE_FORMAT = "claude"  # not-a-parameter: CLI session format identifier
SUPPORTED_PROVIDERS = frozenset({_AGY_FORMAT, _CODEX_FORMAT, _CLAUDE_FORMAT})
_UUID_RE = re.compile(r"[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
_TASK_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_RUN_NONCE_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}")
_YEAR_RE = re.compile(r"\d{4}")
_TWO_DIGIT_RE = re.compile(r"\d{2}")
_CODEX_ROLLOUT_RE = re.compile(
    r"rollout-[A-Za-z0-9._-]+-(?P<tid>[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})\.jsonl"
)
_CLAUDE_PROJECT_SLUG_RE = re.compile(r"[A-Za-z0-9._-]{1,255}")
_CLAUDE_SUBAGENT_FILE_RE = re.compile(r"[A-Za-z0-9._-]{1,200}\.jsonl")
_AGY_CONV_STEM_RE = re.compile(
    r"(?P<cid>[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})\.(?:db(?:-wal|-shm)?|pb)"
)
_SAFE_COMPONENT_RE = re.compile(r"[A-Za-z0-9._-]{1,255}")

_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_FILE_READ_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_FILE_WRITE_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC

# Defense-in-depth denylist on top of the positive allowlist: never export credential/config filenames.
_FORBIDDEN_BASENAMES = frozenset({
    "antigravity-oauth-token",
    "auth.json",
    ".credentials.json",
    "credentials.json",
    ".claude.json",
    "settings.json",
    "settings.local.json",
    "mcp_config.json",
    "config.toml",
    ".netrc",
    ".git-credentials",
    "id_rsa",
    "id_ed25519",
    "id_ecdsa",
    "conversation_summaries.db",
    "conversation_summaries.db-wal",
    "conversation_summaries.db-shm",
})
_FORBIDDEN_SUBSTRINGS = ("oauth", "credential")
_FORBIDDEN_SUFFIXES = (".key", ".pem", ".p12", ".pfx")

_SESSION_RECORD_KEYS = frozenset({
    "schema", "provider", "id", "account", "server", "status", "kind", "place",
    "files", "bytes", "retained_at", "expires_at", "disposition", "disposition_reason",
    "expired_at", "reason", "dev", "ino", "model",
})
_MODEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}")


class _ExportAborted(RuntimeError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class _Budget:
    max_bytes: int
    max_files: int
    max_dirs: int
    bytes_used: int = 0
    files_used: int = 0
    dirs_used: int = 0
    deadline: float | None = None

    @classmethod
    def default(cls, *, max_duration_s: float | None = None) -> _Budget:
        deadline = (time.monotonic() + max_duration_s) if max_duration_s is not None else None
        return cls(
            max_bytes=MAX_SESSION_BYTES,
            max_files=MAX_SESSION_FILES,
            max_dirs=MAX_SESSION_FILES,
            deadline=deadline,
        )

    def _check_deadline(self) -> None:
        if self.deadline is not None and time.monotonic() > self.deadline:
            raise _ExportAborted("session_export_timeout")

    def reserve_dir(self) -> None:
        self._check_deadline()
        if self.dirs_used + 1 > self.max_dirs:
            raise _ExportAborted("session_dir_limit_exceeded")
        self.dirs_used += 1

    def reserve_file(self, expected_size: int) -> None:
        self._check_deadline()
        if self.files_used + 1 > self.max_files:
            raise _ExportAborted("session_file_limit_exceeded")
        if expected_size < 0 or self.bytes_used + expected_size > self.max_bytes:
            raise _ExportAborted("session_size_limit_exceeded")
        self.files_used += 1

    def charge_bytes(self, count: int) -> None:
        self._check_deadline()
        if count < 0 or self.bytes_used + count > self.max_bytes:
            raise _ExportAborted("session_size_limit_exceeded")
        self.bytes_used += count


def _is_forbidden_name(name: str) -> bool:
    lower = name.lower()
    if lower in _FORBIDDEN_BASENAMES:
        return True
    if any(token in lower for token in _FORBIDDEN_SUBSTRINGS):
        return True
    return lower.endswith(_FORBIDDEN_SUFFIXES)


def _now_dt(now: float | None = None) -> datetime:
    return datetime.now(UTC) if now is None else datetime.fromtimestamp(now, tz=UTC)


def _parse_iso_ts(value: object) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed.timestamp() if parsed.tzinfo is not None else None


def entry_name(task_id: str, run_nonce: str | None = None) -> str:
    """Stable, validated directory name for one task run's kept session."""
    if not isinstance(task_id, str) or not _TASK_ID_RE.fullmatch(task_id):
        raise ValueError("invalid task_id for kept session")
    if isinstance(run_nonce, str) and run_nonce:
        if not _RUN_NONCE_RE.fullmatch(run_nonce):
            raise ValueError("invalid run_nonce for kept session")
        return f"{task_id}.{run_nonce}"
    return task_id


def kept_sessions_root(base: Path | None = None, *, create: bool = False) -> Path:
    """Root directory holding 48-hour kept sandbox sessions (main scratch root or peer state root)."""
    parent = (ensure_scratch_root() if create else resolve_scratch_root()) if base is None else Path(base)
    root = parent / KEPT_DIR_NAME
    if create:
        parent.mkdir(parents=True, exist_ok=True)
        try:
            root.mkdir(mode=0o700)
        except FileExistsError:
            fd = os.open(root, _DIR_FLAGS)
            try:
                info = os.fstat(fd)
                if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
                    raise ValueError("kept-sessions root is not a directory owned by this user") from None
                if stat.S_IMODE(info.st_mode) != stat.S_IRWXU:
                    os.fchmod(fd, stat.S_IRWXU)
            finally:
                os.close(fd)
    return root


def missing_session(
    provider: str,
    *,
    server: str = "main",
    account: str | None = None,
    reason: str,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Explicit task-record entry when a run ended with no usable session (AC-05)."""
    return {
        "schema": SCHEMA,
        "provider": provider,
        "id": session_id if isinstance(session_id, str) and _UUID_RE.fullmatch(session_id) else None,
        "account": account,
        "server": server,
        "status": "missing",
        "kind": None,
        "place": None,
        "reason": reason,
    }


def _open_dir_strict(
    name: str,
    parent_fd: int | None = None,
    *,
    expected_dev: int | None = None,
    expected_mount: int | None = None,
    uid: int | None = None,
) -> tuple[int, os.stat_result, int]:
    """Open a real directory without following symlinks and verify ownership, device and mount."""
    owner = os.geteuid() if uid is None else uid
    fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    try:
        info = os.fstat(fd)
        mount_id = task_scratch.fd_mount_id(fd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != owner:
            raise _ExportAborted("unsafe_session_directory_owner")
        if mount_id is None:
            raise _ExportAborted("mount_information_unavailable")
        if expected_dev is not None and info.st_dev != expected_dev:
            raise _ExportAborted("session_directory_crosses_device")
        if expected_mount is not None and mount_id != expected_mount:
            raise _ExportAborted("session_directory_crosses_mount")
        return fd, info, mount_id
    except BaseException:
        os.close(fd)
        raise


def _open_dir_chain(
    target: Path,
    *,
    trusted_root: Path | None,
    uid: int,
    min_tail_hops: int = 1,
) -> tuple[int, os.stat_result, int]:
    """Open ``target`` walking every untrusted hop with ``O_NOFOLLOW | O_DIRECTORY`` and mount/uid checks."""
    if trusted_root is not None:
        try:
            rel = target.relative_to(trusted_root)
        except ValueError:
            raise _ExportAborted("session_dir_outside_trusted_root") from None
        anchor = trusted_root
        hops = rel.parts
    else:
        parts = target.parts
        tail = min(max(min_tail_hops, 1), max(len(parts) - 1, 0))
        if tail == 0:
            return _open_dir_strict(str(target), uid=uid)
        anchor = Path(*parts[:-tail])
        hops = parts[-tail:]
    cur_fd, cur_info, cur_mount = _open_dir_strict(str(anchor), uid=uid)
    if not hops:
        return cur_fd, cur_info, cur_mount
    root_dev, root_mount = cur_info.st_dev, cur_mount
    try:
        for part in hops:
            if part in ("", ".", ".."):
                raise _ExportAborted("unsafe_session_path_component")
            next_fd, next_info, next_mount = _open_dir_strict(
                part, cur_fd, expected_dev=root_dev, expected_mount=root_mount, uid=uid,
            )
            os.close(cur_fd)
            cur_fd, cur_info, cur_mount = next_fd, next_info, next_mount
        return cur_fd, cur_info, cur_mount
    except BaseException:
        os.close(cur_fd)
        raise


_LOG_READ_MAX_BYTES = 1024 * 1024  # not-a-parameter: safety cap on reading a provider log for UUID extraction
_AGY_MIN_TAIL_HOPS = 2  # not-a-parameter: fixed .gemini/antigravity-cli suffix depth


def _read_text_strict(
    target: Path,
    *,
    trusted_root: Path | None = None,
    uid: int | None = None,
    max_bytes: int = _LOG_READ_MAX_BYTES,
) -> str | None:
    """Read an owned single-link regular text file without following symlinks on untrusted hops."""
    owner = os.geteuid() if uid is None else uid
    scoped_root = trusted_root if (trusted_root is not None and target.is_relative_to(trusted_root)) else None
    try:
        dir_fd, dir_info, _ = _open_dir_chain(
            target.parent, trusted_root=scoped_root, uid=owner, min_tail_hops=1,
        )
    except (OSError, _ExportAborted):
        return None
    try:
        fd = os.open(target.name, _FILE_READ_FLAGS, dir_fd=dir_fd)
    except OSError:
        return None
    finally:
        os.close(dir_fd)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != owner
                or info.st_dev != dir_info.st_dev or info.st_nlink != 1):
            return None
        chunks: list[bytes] = []
        remaining = max_bytes
        while remaining > 0:
            chunk = os.read(fd, min(_COPY_CHUNK_BYTES, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks).decode("utf-8", errors="replace")
    except OSError:
        return None
    finally:
        os.close(fd)


def _mkdir_and_open(parent_fd: int, name: str) -> int:
    with contextlib.suppress(FileExistsError):
        os.mkdir(name, 0o700, dir_fd=parent_fd)
    fd = os.open(name, _DIR_FLAGS, dir_fd=parent_fd)
    info = os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        os.close(fd)
        raise _ExportAborted("staging_directory_unsafe")
    return fd


def _write_json_strict(dir_fd: int, name: str, payload: Mapping[str, Any]) -> None:
    data = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
    fd = os.open(name, _FILE_WRITE_FLAGS, 0o600, dir_fd=dir_fd)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)


def _copy_file_strict(
    src_dir_fd: int,
    src_name: str,
    dst_dir_fd: int,
    dst_name: str,
    *,
    expected_dev: int,
    uid: int,
    budget: _Budget,
) -> bool:
    """Copy one single-link owned regular file without following symlinks; skip non-regular entries."""
    if _is_forbidden_name(src_name) or _is_forbidden_name(dst_name):
        return False
    try:
        src_fd = os.open(src_name, _FILE_READ_FLAGS, dir_fd=src_dir_fd)
    except OSError as exc:
        if exc.errno in (errno.ELOOP, errno.ENOENT, errno.ENXIO, errno.EACCES):
            return False
        raise
    try:
        info = os.fstat(src_fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != uid
                or info.st_dev != expected_dev or info.st_nlink != 1):
            return False
        budget.reserve_file(info.st_size)
        dst_fd = os.open(dst_name, _FILE_WRITE_FLAGS, 0o600, dir_fd=dst_dir_fd)
        try:
            with os.fdopen(dst_fd, "wb") as out:
                while True:
                    chunk = os.read(src_fd, _COPY_CHUNK_BYTES)
                    if not chunk:
                        break
                    budget.charge_bytes(len(chunk))
                    out.write(chunk)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(dst_name, dir_fd=dst_dir_fd)
            raise
        return True
    finally:
        os.close(src_fd)


def _copy_tree_strict(
    src_fd: int,
    dst_fd: int,
    *,
    expected_dev: int,
    expected_mount: int,
    uid: int,
    budget: _Budget,
    skip_dirs: frozenset[str] = frozenset(),
    depth: int = 0,
) -> None:
    """Recursively copy owned regular files below ``src_fd``, never following symlinks or crossing mounts."""
    budget._check_deadline()
    if depth > MAX_SESSION_DEPTH:
        raise _ExportAborted("session_depth_limit_exceeded")
    with os.scandir(src_fd) as entries:
        names = sorted(entry.name for entry in entries)
    for name in names:
        budget._check_deadline()
        if name in (".", "..") or not _SAFE_COMPONENT_RE.fullmatch(name):
            continue
        try:
            info = os.stat(name, dir_fd=src_fd, follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISLNK(info.st_mode):
            continue
        if stat.S_ISDIR(info.st_mode):
            if name in skip_dirs:
                continue
            budget.reserve_dir()
            try:
                child_src, _, _ = _open_dir_strict(
                    name, src_fd, expected_dev=expected_dev, expected_mount=expected_mount, uid=uid,
                )
            except (OSError, _ExportAborted):
                continue
            try:
                child_dst = _mkdir_and_open(dst_fd, name)
                try:
                    _copy_tree_strict(
                        child_src, child_dst, expected_dev=expected_dev, expected_mount=expected_mount,
                        uid=uid, budget=budget, skip_dirs=frozenset(), depth=depth + 1,
                    )
                finally:
                    os.close(child_dst)
            finally:
                os.close(child_src)
        elif stat.S_ISREG(info.st_mode):
            _copy_file_strict(src_fd, name, dst_fd, name, expected_dev=expected_dev, uid=uid, budget=budget)


def _remove_tree(path: Path) -> None:
    from lu_machinery.dispatcher.agy_sandbox import _remove

    _remove(path)


def _finalize_staging(
    staging: Path,
    dest: Path,
    *,
    provider: str,
    session_id: str,
    account: str | None,
    server: str,
    task_id: str,
    run_nonce: str | None,
    budget: _Budget,
    now: float | None = None,
) -> dict[str, Any]:
    retained_dt = _now_dt(now)
    expires_dt = retained_dt + timedelta(seconds=RETENTION_SECONDS)
    meta = {
        "schema": SCHEMA,
        "task_id": task_id,
        "run_nonce": run_nonce,
        "provider": provider,
        "id": session_id,
        "account": account,
        "server": server,
        "files": budget.files_used,
        "bytes": budget.bytes_used,
        "retained_at": retained_dt.isoformat(),
        "expires_at": expires_dt.isoformat(),
    }
    stage_fd = os.open(staging, _DIR_FLAGS)
    try:
        _write_json_strict(stage_fd, META_FILENAME, meta)
    finally:
        os.close(stage_fd)
    try:
        os.rename(staging, dest)
    except OSError as exc:
        if dest.is_dir() and not dest.is_symlink():
            _remove_tree(staging)
            return _existing_kept_record(dest, provider=provider, session_id=session_id, account=account, server=server)
        raise _ExportAborted(f"rename_failed:{type(exc).__name__}") from None
    info = os.lstat(dest)
    return {
        "schema": SCHEMA,
        "provider": provider,
        "id": session_id,
        "account": account,
        "server": server,
        "status": "available",
        "kind": "kept",
        "place": str(dest),
        "files": budget.files_used,
        "bytes": budget.bytes_used,
        "retained_at": retained_dt.isoformat(),
        "expires_at": expires_dt.isoformat(),
        "disposition": "retained",
        "dev": info.st_dev,
        "ino": info.st_ino,
    }


def _existing_kept_record(
    dest: Path, *, provider: str, session_id: str, account: str | None, server: str,
) -> dict[str, Any]:
    meta = _read_meta(dest) or {}
    info = os.lstat(dest)
    return {
        "schema": SCHEMA,
        "provider": provider,
        "id": meta.get("id") if isinstance(meta.get("id"), str) else session_id,
        "account": meta.get("account", account),
        "server": server,
        "status": "available",
        "kind": "kept",
        "place": str(dest),
        "files": meta.get("files") if type(meta.get("files")) is int else 0,
        "bytes": meta.get("bytes") if type(meta.get("bytes")) is int else 0,
        "retained_at": meta.get("retained_at"),
        "expires_at": meta.get("expires_at"),
        "disposition": "retained",
        "dev": info.st_dev,
        "ino": info.st_ino,
    }


def _read_meta(directory: Path) -> dict[str, Any] | None:
    try:
        dir_fd = os.open(directory, _DIR_FLAGS)
    except OSError:
        return None
    try:
        fd = os.open(META_FILENAME, _FILE_READ_FLAGS, dir_fd=dir_fd)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_size > _META_MAX_BYTES:
                return None
            raw = os.read(fd, _META_MAX_BYTES + 1)
        finally:
            os.close(fd)
    except OSError:
        return None
    finally:
        os.close(dir_fd)
    if len(raw) > _META_MAX_BYTES:
        return None
    try:
        loaded = json_depth.loads(raw.decode("utf-8"), max_depth=json_depth.MAX_DEPTH_CEILING)
    except (UnicodeDecodeError, ValueError, RecursionError):
        return None
    return loaded if isinstance(loaded, dict) and loaded.get("schema") == SCHEMA else None


# --- Session ID extraction from provider streams and logs ---


def extract_agy_session_id(
    *,
    log_file: Path | None = None,
    stdout_path: Path | None = None,
    trusted_root: Path | None = None,
) -> str | None:
    """Resolve an AGY conversation UUID from its diagnostic log or stream-json stdout."""
    from lu_machinery.agent_runtime.adapters.agy import _AGY_CONVERSATION_RE
    from lu_machinery.dispatcher.providers.agy import stream_conversation_id

    if log_file is not None:
        text = _read_text_strict(log_file, trusted_root=trusted_root)
        if text:
            latest: str | None = None
            for line in text.splitlines():
                match = _AGY_CONVERSATION_RE.search(line)
                if match:
                    latest = match.group("id")
            if isinstance(latest, str) and _UUID_RE.fullmatch(latest):
                return latest
    if stdout_path is not None:
        text = _read_text_strict(stdout_path)
        if text:
            found = stream_conversation_id(text)
            if isinstance(found, str) and _UUID_RE.fullmatch(found):
                return found
    return None


def extract_codex_session_id(stdout_path: Path | None) -> str | None:
    """Resolve a Codex thread UUID from its exec JSONL stream, even when the run timed out or failed."""
    if stdout_path is None or not stdout_path.is_file() or stdout_path.is_symlink():
        return None
    from lu_machinery.agent_runtime.adapters.codex_events import parse_exec_stream

    try:
        stream = parse_exec_stream(stdout_path.read_text(encoding="utf-8", errors="replace"))
    except OSError:
        return None
    unique = {tid for tid in stream.thread_ids if isinstance(tid, str) and _UUID_RE.fullmatch(tid)}
    return next(iter(unique)) if len(unique) == 1 else None


def extract_claude_session_id(stdout_path: Path | None) -> str | None:
    """Resolve a Claude session UUID from its stream-json stdout, even when the run timed out or failed."""
    if stdout_path is None or not stdout_path.is_file() or stdout_path.is_symlink():
        return None
    try:
        text = stdout_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    found: str | None = None
    for line in jsonl_lines(text):
        if not line.strip():
            continue
        try:
            event = json_depth.loads(line, max_depth=json_depth.MAX_DEPTH_CEILING)
        except (ValueError, RecursionError):
            continue
        if not isinstance(event, dict):
            continue
        sid = event.get("session_id")
        if isinstance(sid, str) and _UUID_RE.fullmatch(sid):
            if event.get("type") == "system" and event.get("subtype") == "init":
                return sid
            if found is None:
                found = sid
    return found


# --- Sandboxed session exporters (positive allowlist only) ---


def _select_agy_conversation_in_dir(app_fd: int, *, expected_dev: int, expected_mount: int, uid: int) -> str | None:
    """Recover the conversation UUID from a private sandbox (picking the latest on in-sandbox retries)."""
    cids: dict[str, int] = {}
    with contextlib.suppress(OSError, _ExportAborted):
        conv_fd, _, _ = _open_dir_strict(
            "conversations", app_fd, expected_dev=expected_dev, expected_mount=expected_mount, uid=uid,
        )
        try:
            with os.scandir(conv_fd) as entries:
                for entry in entries:
                    if match := _AGY_CONV_STEM_RE.fullmatch(entry.name):
                        try:
                            info = entry.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        if (stat.S_ISREG(info.st_mode) and info.st_uid == uid
                                and info.st_dev == expected_dev and info.st_nlink == 1):
                            cid = match.group("cid")
                            cids[cid] = max(cids.get(cid, -1), info.st_mtime_ns)
        finally:
            os.close(conv_fd)
    if not cids:
        with contextlib.suppress(OSError, _ExportAborted):
            brain_fd, _, _ = _open_dir_strict(
                "brain", app_fd, expected_dev=expected_dev, expected_mount=expected_mount, uid=uid,
            )
            try:
                with os.scandir(brain_fd) as entries:
                    for entry in entries:
                        if _UUID_RE.fullmatch(entry.name) and entry.is_dir(follow_symlinks=False):
                            try:
                                info = entry.stat(follow_symlinks=False)
                            except OSError:
                                continue
                            if info.st_uid == uid and info.st_dev == expected_dev:
                                cids[entry.name] = max(cids.get(entry.name, -1), info.st_mtime_ns)
            finally:
                os.close(brain_fd)
    if not cids:
        return None
    return max(cids.items(), key=lambda item: (item[1], item[0]))[0]


def _default_account(provider: str, account: str | None) -> str | None:
    if account:
        return account
    if provider == _AGY_FORMAT:
        from lu_machinery.agent_runtime.agy_accounts import DEFAULT_AGY_ACCOUNT

        return DEFAULT_AGY_ACCOUNT
    if provider == _CODEX_FORMAT:
        from lu_machinery.agent_runtime.codex_accounts import DEFAULT_CODEX_ACCOUNT

        return DEFAULT_CODEX_ACCOUNT
    if provider == _CLAUDE_FORMAT:
        from lu_machinery.agent_runtime.attempt_boundary import DEFAULT_CLAUDE_ACCOUNT

        return DEFAULT_CLAUDE_ACCOUNT
    return None


def export_attempt_home_session(
    provider: str,
    home_dir: Path,
    *,
    trusted_root: Path,
    task_id: str,
    run_nonce: str | None = None,
    account: str | None = None,
    server: str = "main",
    dest_root: Path | None = None,
    max_duration_s: float | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Export allowlisted session files from a bound formal review attempt's private ``HOME``."""
    if provider == _AGY_FORMAT:
        source_dir = home_dir / ".gemini" / "antigravity-cli"
    elif provider == _CODEX_FORMAT:
        source_dir = home_dir / ".codex"
    elif provider == _CLAUDE_FORMAT:
        source_dir = home_dir / ".claude"
    else:
        return missing_session(provider, server=server, account=account, reason="provider_has_no_session_store")
    return export_sandbox_session(
        provider,
        source_dir,
        task_id=task_id,
        run_nonce=run_nonce,
        account=account,
        server=server,
        dest_root=dest_root,
        trusted_root=trusted_root,
        max_duration_s=max_duration_s,
        now=now,
    )


def export_sandbox_session(
    provider: str,
    source_dir: Path,
    *,
    task_id: str,
    run_nonce: str | None = None,
    account: str | None = None,
    server: str = "main",
    log_file: Path | None = None,
    stdout_path: Path | None = None,
    dest_root: Path | None = None,
    trusted_root: Path | None = None,
    max_duration_s: float | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Dispatch sandbox session export by CLI session format."""
    if provider == _AGY_FORMAT:
        return export_agy_session(
            source_dir, task_id=task_id, run_nonce=run_nonce, account=account,
            server=server, log_file=log_file, stdout_path=stdout_path,
            dest_root=dest_root, trusted_root=trusted_root, max_duration_s=max_duration_s, now=now,
        )
    if provider == _CODEX_FORMAT:
        return export_codex_session(
            source_dir, task_id=task_id, run_nonce=run_nonce, account=account,
            server=server, stdout_path=stdout_path, dest_root=dest_root,
            trusted_root=trusted_root, max_duration_s=max_duration_s, now=now,
        )
    if provider == _CLAUDE_FORMAT:
        return export_claude_session(
            source_dir, task_id=task_id, run_nonce=run_nonce, account=account,
            server=server, stdout_path=stdout_path, dest_root=dest_root,
            trusted_root=trusted_root, max_duration_s=max_duration_s, now=now,
        )
    return missing_session(provider, server=server, account=account, reason="provider_has_no_session_store")


def export_agy_session(
    app_dir: Path,
    *,
    task_id: str,
    run_nonce: str | None = None,
    account: str | None = None,
    server: str = "main",
    log_file: Path | None = None,
    stdout_path: Path | None = None,
    dest_root: Path | None = None,
    trusted_root: Path | None = None,
    max_duration_s: float | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Export only AGY's conversation file(s) and brain/<id>/ (excluding scratch) from a sandbox home."""
    resolved_account = _default_account(_AGY_FORMAT, account)
    try:
        uid = os.geteuid()
        app_fd, app_info, app_mount = _open_dir_chain(
            app_dir, trusted_root=trusted_root, uid=uid, min_tail_hops=_AGY_MIN_TAIL_HOPS,
        )
    except (OSError, _ExportAborted):
        return missing_session(_AGY_FORMAT, server=server, account=resolved_account, reason="sandbox_app_dir_unavailable")
    staging: Path | None = None
    conv_id: str | None = None
    try:
        conv_id = extract_agy_session_id(
            log_file=log_file, stdout_path=stdout_path, trusted_root=trusted_root,
        )
        if conv_id is None:
            conv_id = _select_agy_conversation_in_dir(
                app_fd, expected_dev=app_info.st_dev, expected_mount=app_mount, uid=uid,
            )
        if conv_id is None:
            return missing_session(_AGY_FORMAT, server=server, account=resolved_account, reason="no_conversation_created")
        root = kept_sessions_root(dest_root, create=True)
        dest = root / entry_name(task_id, run_nonce)
        if dest.is_dir() and not dest.is_symlink():
            return _existing_kept_record(
                dest, provider=_AGY_FORMAT, session_id=conv_id, account=resolved_account, server=server,
            )
        staging = root / f".staging-{task_id}-{uuid.uuid4().hex}"
        staging.mkdir(mode=0o700)
        budget = _Budget.default(max_duration_s=max_duration_s)
        stage_fd = os.open(staging, _DIR_FLAGS)
        try:
            # 1. conversations/<conv_id>.db* / <conv_id>.pb
            conv_pattern = re.compile(re.escape(conv_id) + r"\.(?:db(?:-wal|-shm)?|pb)")
            try:
                src_convs, _, _ = _open_dir_strict(
                    "conversations", app_fd, expected_dev=app_info.st_dev, expected_mount=app_mount, uid=uid,
                )
            except FileNotFoundError:
                src_convs = None
            if src_convs is not None:
                try:
                    with os.scandir(src_convs) as entries:
                        matched = sorted(entry.name for entry in entries if conv_pattern.fullmatch(entry.name))
                    if matched:
                        dst_convs = _mkdir_and_open(stage_fd, "conversations")
                        try:
                            for name in matched:
                                _copy_file_strict(
                                    src_convs, name, dst_convs, name,
                                    expected_dev=app_info.st_dev, uid=uid, budget=budget,
                                )
                        finally:
                            os.close(dst_convs)
                finally:
                    os.close(src_convs)
            # 2. brain/<conv_id>/ excluding scratch/
            try:
                src_brain, _, _ = _open_dir_strict(
                    "brain", app_fd, expected_dev=app_info.st_dev, expected_mount=app_mount, uid=uid,
                )
            except FileNotFoundError:
                src_brain = None
            if src_brain is not None:
                try:
                    try:
                        src_conv_brain, _, _ = _open_dir_strict(
                            conv_id, src_brain, expected_dev=app_info.st_dev, expected_mount=app_mount, uid=uid,
                        )
                    except FileNotFoundError:
                        src_conv_brain = None
                    if src_conv_brain is not None:
                        try:
                            dst_brain = _mkdir_and_open(stage_fd, "brain")
                            try:
                                dst_conv_brain = _mkdir_and_open(dst_brain, conv_id)
                                try:
                                    _copy_tree_strict(
                                        src_conv_brain, dst_conv_brain, expected_dev=app_info.st_dev,
                                        expected_mount=app_mount, uid=uid, budget=budget,
                                        skip_dirs=frozenset({"scratch"}),
                                    )
                                finally:
                                    os.close(dst_conv_brain)
                            finally:
                                os.close(dst_brain)
                        finally:
                            os.close(src_conv_brain)
                finally:
                    os.close(src_brain)
        finally:
            os.close(stage_fd)
        if budget.files_used == 0:
            _remove_tree(staging)
            staging = None
            return missing_session(
                _AGY_FORMAT, server=server, account=resolved_account, session_id=conv_id, reason="no_session_files",
            )
        record = _finalize_staging(
            staging, dest, provider=_AGY_FORMAT, session_id=conv_id, account=resolved_account,
            server=server, task_id=task_id, run_nonce=run_nonce, budget=budget, now=now,
        )
        staging = None
        return record
    except _ExportAborted as exc:
        return missing_session(
            _AGY_FORMAT, server=server, account=resolved_account, session_id=conv_id, reason=exc.reason,
        )
    except (OSError, ValueError) as exc:
        return missing_session(
            _AGY_FORMAT, server=server, account=resolved_account, session_id=conv_id,
            reason=f"export_error:{type(exc).__name__}",
        )
    finally:
        os.close(app_fd)
        if staging is not None and os.path.lexists(staging):
            with contextlib.suppress(OSError):
                _remove_tree(staging)


def export_codex_session(
    codex_home: Path,
    *,
    task_id: str,
    run_nonce: str | None = None,
    account: str | None = None,
    server: str = "main",
    stdout_path: Path | None = None,
    dest_root: Path | None = None,
    trusted_root: Path | None = None,
    max_duration_s: float | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Export only Codex rollout JSONL file(s) from a sandbox task-local ``CODEX_HOME``."""
    resolved_account = _default_account(_CODEX_FORMAT, account)
    expected_tid = extract_codex_session_id(stdout_path)
    try:
        uid = os.geteuid()
        home_fd, home_info, home_mount = _open_dir_chain(
            codex_home, trusted_root=trusted_root, uid=uid, min_tail_hops=1,
        )
    except (OSError, _ExportAborted):
        return missing_session(
            _CODEX_FORMAT, server=server, account=resolved_account, session_id=expected_tid,
            reason="sandbox_codex_home_unavailable",
        )
    staging: Path | None = None
    try:
        # Walk strictly sessions/<YYYY>/<MM>/<DD>/rollout-*-<tid>.jsonl
        found: list[tuple[tuple[str, str, str], str, str, int]] = []
        with contextlib.suppress(OSError, _ExportAborted):
            sessions_fd, _, _ = _open_dir_strict(
                "sessions", home_fd, expected_dev=home_info.st_dev, expected_mount=home_mount, uid=uid,
            )
            try:
                with os.scandir(sessions_fd) as years:
                    year_names = sorted(e.name for e in years if _YEAR_RE.fullmatch(e.name))
                for year in year_names:
                    y_fd, _, _ = _open_dir_strict(
                        year, sessions_fd, expected_dev=home_info.st_dev, expected_mount=home_mount, uid=uid,
                    )
                    try:
                        with os.scandir(y_fd) as months:
                            month_names = sorted(e.name for e in months if _TWO_DIGIT_RE.fullmatch(e.name))
                        for month in month_names:
                            m_fd, _, _ = _open_dir_strict(
                                month, y_fd, expected_dev=home_info.st_dev, expected_mount=home_mount, uid=uid,
                            )
                            try:
                                with os.scandir(m_fd) as days:
                                    day_names = sorted(e.name for e in days if _TWO_DIGIT_RE.fullmatch(e.name))
                                for day in day_names:
                                    d_fd, _, _ = _open_dir_strict(
                                        day, m_fd, expected_dev=home_info.st_dev, expected_mount=home_mount, uid=uid,
                                    )
                                    try:
                                        with os.scandir(d_fd) as files:
                                            for entry in sorted(files, key=lambda e: e.name):
                                                match = _CODEX_ROLLOUT_RE.fullmatch(entry.name)
                                                if match is None:
                                                    continue
                                                try:
                                                    info = entry.stat(follow_symlinks=False)
                                                except OSError:
                                                    continue
                                                if (not stat.S_ISREG(info.st_mode) or info.st_uid != uid
                                                        or info.st_dev != home_info.st_dev or info.st_nlink != 1):
                                                    continue
                                                tid = match.group("tid")
                                                if expected_tid is None or tid == expected_tid:
                                                    found.append(((year, month, day), entry.name, tid, info.st_mtime_ns))
                                    finally:
                                        os.close(d_fd)
                            finally:
                                os.close(m_fd)
                    finally:
                        os.close(y_fd)
            finally:
                os.close(sessions_fd)
        if not found:
            return missing_session(
                _CODEX_FORMAT, server=server, account=resolved_account, session_id=expected_tid,
                reason="no_rollout_created",
            )
        if expected_tid is not None:
            thread_id = expected_tid
        else:
            latest_by_tid: dict[str, int] = {}
            for _, _, tid, mtime_ns in found:
                latest_by_tid[tid] = max(latest_by_tid.get(tid, -1), mtime_ns)
            thread_id = max(latest_by_tid.items(), key=lambda item: (item[1], item[0]))[0]
            found = [item for item in found if item[2] == thread_id]
        root = kept_sessions_root(dest_root, create=True)
        dest = root / entry_name(task_id, run_nonce)
        if dest.is_dir() and not dest.is_symlink():
            return _with_codex_model(_existing_kept_record(
                dest, provider=_CODEX_FORMAT, session_id=thread_id, account=resolved_account, server=server,
            ))
        staging = root / f".staging-{task_id}-{uuid.uuid4().hex}"
        staging.mkdir(mode=0o700)
        budget = _Budget.default(max_duration_s=max_duration_s)
        stage_fd = os.open(staging, _DIR_FLAGS)
        try:
            sessions_src, _, _ = _open_dir_strict(
                "sessions", home_fd, expected_dev=home_info.st_dev, expected_mount=home_mount, uid=uid,
            )
            try:
                sessions_dst = _mkdir_and_open(stage_fd, "sessions")
                try:
                    for (year, month, day), filename, _, _ in found:
                        s_y, _, _ = _open_dir_strict(year, sessions_src, expected_dev=home_info.st_dev, expected_mount=home_mount, uid=uid)
                        try:
                            s_m, _, _ = _open_dir_strict(month, s_y, expected_dev=home_info.st_dev, expected_mount=home_mount, uid=uid)
                            try:
                                s_d, _, _ = _open_dir_strict(day, s_m, expected_dev=home_info.st_dev, expected_mount=home_mount, uid=uid)
                                try:
                                    d_y = _mkdir_and_open(sessions_dst, year)
                                    try:
                                        d_m = _mkdir_and_open(d_y, month)
                                        try:
                                            d_d = _mkdir_and_open(d_m, day)
                                            try:
                                                _copy_file_strict(
                                                    s_d, filename, d_d, filename,
                                                    expected_dev=home_info.st_dev, uid=uid, budget=budget,
                                                )
                                            finally:
                                                os.close(d_d)
                                        finally:
                                            os.close(d_m)
                                    finally:
                                        os.close(d_y)
                                finally:
                                    os.close(s_d)
                            finally:
                                os.close(s_m)
                        finally:
                            os.close(s_y)
                finally:
                    os.close(sessions_dst)
            finally:
                os.close(sessions_src)
        finally:
            os.close(stage_fd)
        if budget.files_used == 0:
            _remove_tree(staging)
            staging = None
            return missing_session(
                _CODEX_FORMAT, server=server, account=resolved_account, session_id=thread_id, reason="no_session_files",
            )
        record = _finalize_staging(
            staging, dest, provider=_CODEX_FORMAT, session_id=thread_id, account=resolved_account,
            server=server, task_id=task_id, run_nonce=run_nonce, budget=budget, now=now,
        )
        staging = None
        return _with_codex_model(record)
    except _ExportAborted as exc:
        return missing_session(_CODEX_FORMAT, server=server, account=resolved_account, session_id=expected_tid, reason=exc.reason)
    except (OSError, ValueError) as exc:
        return missing_session(
            _CODEX_FORMAT, server=server, account=resolved_account, session_id=expected_tid,
            reason=f"export_error:{type(exc).__name__}",
        )
    finally:
        os.close(home_fd)
        if staging is not None and os.path.lexists(staging):
            with contextlib.suppress(OSError):
                _remove_tree(staging)


def export_claude_session(
    claude_dir: Path,
    *,
    task_id: str,
    run_nonce: str | None = None,
    account: str | None = None,
    server: str = "main",
    stdout_path: Path | None = None,
    dest_root: Path | None = None,
    trusted_root: Path | None = None,
    max_duration_s: float | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Export only Claude transcript JSONL file(s) from a sandbox ``claude-login`` projection."""
    resolved_account = _default_account(_CLAUDE_FORMAT, account)
    expected_sid = extract_claude_session_id(stdout_path)
    try:
        uid = os.geteuid()
        dir_fd, dir_info, dir_mount = _open_dir_chain(
            claude_dir, trusted_root=trusted_root, uid=uid, min_tail_hops=1,
        )
    except (OSError, _ExportAborted):
        return missing_session(
            _CLAUDE_FORMAT, server=server, account=resolved_account, session_id=expected_sid,
            reason="sandbox_claude_dir_unavailable",
        )
    staging: Path | None = None
    try:
        # Walk strictly projects/<slug>/<uuid>.jsonl (and optional <uuid>/subagents/*.jsonl).
        matches: list[tuple[str, str, int]] = []
        with contextlib.suppress(OSError, _ExportAborted):
            proj_fd, _, _ = _open_dir_strict(
                "projects", dir_fd, expected_dev=dir_info.st_dev, expected_mount=dir_mount, uid=uid,
            )
            try:
                with os.scandir(proj_fd) as slugs:
                    slug_names = sorted(
                        e.name for e in slugs
                        if _CLAUDE_PROJECT_SLUG_RE.fullmatch(e.name) and e.name not in (".", "..")
                    )
                for slug in slug_names:
                    with contextlib.suppress(OSError, _ExportAborted):
                        slug_fd, _, _ = _open_dir_strict(
                            slug, proj_fd, expected_dev=dir_info.st_dev, expected_mount=dir_mount, uid=uid,
                        )
                        try:
                            with os.scandir(slug_fd) as entries:
                                for entry in sorted(entries, key=lambda e: e.name):
                                    if not entry.name.endswith(".jsonl"):
                                        continue
                                    stem = entry.name[:-6]
                                    if not _UUID_RE.fullmatch(stem):
                                        continue
                                    try:
                                        info = entry.stat(follow_symlinks=False)
                                    except OSError:
                                        continue
                                    if (not stat.S_ISREG(info.st_mode) or info.st_uid != uid
                                            or info.st_dev != dir_info.st_dev or info.st_nlink != 1):
                                        continue
                                    if expected_sid is None or stem == expected_sid:
                                        matches.append((slug, stem, info.st_mtime_ns))
                        finally:
                            os.close(slug_fd)
            finally:
                os.close(proj_fd)
        if not matches:
            return missing_session(
                _CLAUDE_FORMAT, server=server, account=resolved_account, session_id=expected_sid,
                reason="no_transcript_created",
            )
        if expected_sid is not None:
            session_id = expected_sid
        else:
            latest_by_sid: dict[str, int] = {}
            for _, sid, mtime_ns in matches:
                latest_by_sid[sid] = max(latest_by_sid.get(sid, -1), mtime_ns)
            session_id = max(latest_by_sid.items(), key=lambda item: (item[1], item[0]))[0]
            matches = [item for item in matches if item[1] == session_id]
        root = kept_sessions_root(dest_root, create=True)
        dest = root / entry_name(task_id, run_nonce)
        if dest.is_dir() and not dest.is_symlink():
            return _existing_kept_record(
                dest, provider=_CLAUDE_FORMAT, session_id=session_id, account=resolved_account, server=server,
            )
        staging = root / f".staging-{task_id}-{uuid.uuid4().hex}"
        staging.mkdir(mode=0o700)
        budget = _Budget.default(max_duration_s=max_duration_s)
        stage_fd = os.open(staging, _DIR_FLAGS)
        try:
            proj_src, _, _ = _open_dir_strict(
                "projects", dir_fd, expected_dev=dir_info.st_dev, expected_mount=dir_mount, uid=uid,
            )
            try:
                proj_dst = _mkdir_and_open(stage_fd, "projects")
                try:
                    for slug, sid, _ in matches:
                        s_slug, _, _ = _open_dir_strict(
                            slug, proj_src, expected_dev=dir_info.st_dev, expected_mount=dir_mount, uid=uid,
                        )
                        try:
                            d_slug = _mkdir_and_open(proj_dst, slug)
                            try:
                                _copy_file_strict(
                                    s_slug, f"{sid}.jsonl", d_slug, f"{sid}.jsonl",
                                    expected_dev=dir_info.st_dev, uid=uid, budget=budget,
                                )
                                # Optional subagent transcripts under projects/<slug>/<sid>/subagents/*.jsonl
                                try:
                                    s_sid, _, _ = _open_dir_strict(
                                        sid, s_slug, expected_dev=dir_info.st_dev, expected_mount=dir_mount, uid=uid,
                                    )
                                except FileNotFoundError:
                                    s_sid = None
                                if s_sid is not None:
                                    try:
                                        try:
                                            s_sub, _, _ = _open_dir_strict(
                                                "subagents", s_sid, expected_dev=dir_info.st_dev,
                                                expected_mount=dir_mount, uid=uid,
                                            )
                                        except FileNotFoundError:
                                            s_sub = None
                                        if s_sub is not None:
                                            try:
                                                with os.scandir(s_sub) as sub_entries:
                                                    sub_files = sorted(
                                                        e.name for e in sub_entries
                                                        if _CLAUDE_SUBAGENT_FILE_RE.fullmatch(e.name)
                                                    )
                                                if sub_files:
                                                    d_sid = _mkdir_and_open(d_slug, sid)
                                                    try:
                                                        d_sub = _mkdir_and_open(d_sid, "subagents")
                                                        try:
                                                            for sub_name in sub_files:
                                                                _copy_file_strict(
                                                                    s_sub, sub_name, d_sub, sub_name,
                                                                    expected_dev=dir_info.st_dev, uid=uid, budget=budget,
                                                                )
                                                        finally:
                                                            os.close(d_sub)
                                                    finally:
                                                        os.close(d_sid)
                                            finally:
                                                os.close(s_sub)
                                    finally:
                                        os.close(s_sid)
                            finally:
                                os.close(d_slug)
                        finally:
                            os.close(s_slug)
                finally:
                    os.close(proj_dst)
            finally:
                os.close(proj_src)
        finally:
            os.close(stage_fd)
        if budget.files_used == 0:
            _remove_tree(staging)
            staging = None
            return missing_session(
                _CLAUDE_FORMAT, server=server, account=resolved_account, session_id=session_id, reason="no_session_files",
            )
        record = _finalize_staging(
            staging, dest, provider=_CLAUDE_FORMAT, session_id=session_id, account=resolved_account,
            server=server, task_id=task_id, run_nonce=run_nonce, budget=budget, now=now,
        )
        staging = None
        return record
    except _ExportAborted as exc:
        return missing_session(_CLAUDE_FORMAT, server=server, account=resolved_account, session_id=expected_sid, reason=exc.reason)
    except (OSError, ValueError) as exc:
        return missing_session(
            _CLAUDE_FORMAT, server=server, account=resolved_account, session_id=expected_sid,
            reason=f"export_error:{type(exc).__name__}",
        )
    finally:
        os.close(dir_fd)
        if staging is not None and os.path.lexists(staging):
            with contextlib.suppress(OSError):
                _remove_tree(staging)


# --- Native session discovery (workspace-write runs on main or peer) ---


def _native_agy_app_dir(account: str | None, env: Mapping[str, str] | None) -> Path:
    from lu_machinery.agent_runtime.agy_accounts import DEFAULT_AGY_ACCOUNT, agy_account_home

    if account and account != DEFAULT_AGY_ACCOUNT:
        with contextlib.suppress(OSError, ValueError):
            return agy_account_home(account) / ".gemini" / "antigravity-cli"
    if env is not None and (app_override := env.get("AGY_APP_DATA_DIR")):
        return Path(app_override)
    env_map = os.environ if env is None else env
    home = Path(env_map.get("HOME") or str(Path.home()))
    return home / ".gemini" / "antigravity-cli"


def _native_codex_home(account: str | None, env: Mapping[str, str] | None) -> Path:
    from lu_machinery.agent_runtime.codex_accounts import (
        DEFAULT_CODEX_ACCOUNT,
        CodexAccountRefused,
        default_codex_home,
        load_codex_account_binding,
    )

    if env is not None and (override := env.get("CODEX_HOME")):
        return Path(override)
    env_map = os.environ if env is None else env
    if account and account != DEFAULT_CODEX_ACCOUNT:
        with contextlib.suppress(CodexAccountRefused, OSError, ValueError):
            return load_codex_account_binding(env_map, label=account).codex_home
    return default_codex_home(env_map)


def _native_claude_dirs(account: str | None, env: Mapping[str, str] | None) -> list[Path]:
    from lu_machinery.agent_runtime.attempt_boundary import (
        DEFAULT_CLAUDE_ACCOUNT,
        ClaudeAccountRefused,
        load_claude_account_binding,
    )

    dirs: list[Path] = []
    if env is not None and (override := env.get("CLAUDE_CONFIG_DIR")):
        dirs.append(Path(override))
    env_map = os.environ if env is None else env
    durable: Path | None = None
    if account and account != DEFAULT_CLAUDE_ACCOUNT:
        with contextlib.suppress(ClaudeAccountRefused, OSError, ValueError):
            durable = load_claude_account_binding(account, environ=env_map).config_dir
    if durable is None:
        durable = Path(env_map.get("HOME") or str(Path.home())) / ".claude"
    if durable not in dirs:
        dirs.append(durable)
    return dirs


def _agy_native_has_session(app_dir: Path, conv_id: str) -> bool:
    for suffix in (".db", ".pb"):
        candidate = app_dir / "conversations" / f"{conv_id}{suffix}"
        if candidate.is_file() and not candidate.is_symlink():
            return True
    brain = app_dir / "brain" / conv_id
    return brain.is_dir() and not brain.is_symlink()


def _find_codex_rollout(codex_home: Path, thread_id: str) -> Path | None:
    sessions = codex_home / "sessions"
    if not sessions.is_dir() or sessions.is_symlink():
        return None
    matches = sorted(
        path for path in sessions.glob(f"*/*/*/rollout-*-{thread_id}.jsonl")
        if path.is_file() and not path.is_symlink()
    )
    return matches[0] if len(matches) == 1 else None


def _with_codex_model(record: dict[str, Any]) -> dict[str, Any]:
    """Add the model that the session's turns name. Codex's output stream does not name it.

    It is the model the CLI used for each turn, not proof of what the vendor served. Without exactly one, the
    record says nothing.
    """
    if record["status"] != "available":
        return record
    place, models = Path(record["place"]), set()
    kept = place.glob(f"sessions/*/*/*/rollout-*-{record['id']}.jsonl")
    try:
        for rollout in kept if record["kind"] == "kept" else (place,):
            with rollout.open("rb") as stream:
                for line in stream:
                    if b'"turn_context"' in line:
                        event = json_depth.loads(line, max_depth=json_depth.MAX_DEPTH_CEILING)
                        if event["type"] == "turn_context":
                            models.add(event["payload"]["model"])
        model, = models
    except (OSError, ValueError, LookupError, TypeError, RecursionError):
        return record
    return {**record, "model": model} if isinstance(model, str) and _MODEL_RE.fullmatch(model) else record


def _find_claude_transcript(claude_dir: Path, session_id: str, worktree: Path | None = None) -> Path | None:
    projects = claude_dir / "projects"
    # claude_writer_config projects <task-scratch>/claude-*/projects -> <durable-login>/projects.
    # Follow only that owned top-level symlink so the recorded place is the durable transcript path.
    try:
        projects_dir = projects.resolve(strict=True) if projects.is_symlink() else projects
        p_info = os.lstat(projects_dir)
    except OSError:
        return None
    if not stat.S_ISDIR(p_info.st_mode) or p_info.st_uid != os.geteuid():
        return None
    if worktree is not None:
        with contextlib.suppress(OSError):
            slug = re.sub(r"[^A-Za-z0-9]", "-", str(worktree.resolve()))
            slug_dir = projects_dir / slug
            candidate = slug_dir / f"{session_id}.jsonl"
            if not slug_dir.is_symlink() and candidate.is_file() and not candidate.is_symlink():
                return candidate
    matches = sorted(
        path for path in projects_dir.glob(f"*/{session_id}.jsonl")
        if not path.parent.is_symlink() and path.is_file() and not path.is_symlink()
    )
    return matches[0] if len(matches) == 1 else None


def inspect_native_session(
    agent: str,
    *,
    account: str | None = None,
    env: Mapping[str, str] | None = None,
    stdout_path: Path | None = None,
    log_file: Path | None = None,
    worktree: Path | None = None,
    server: str = "main",
    now: float | None = None,
) -> dict[str, Any]:
    """Locate and record a workspace-write run's native CLI session, or record why it is missing."""
    retained_dt = _now_dt(now)
    expires_dt = retained_dt + timedelta(seconds=RETENTION_SECONDS)
    if agent == _AGY_FORMAT:
        resolved_account = _default_account(_AGY_FORMAT, account)
        conv_id = extract_agy_session_id(log_file=log_file, stdout_path=stdout_path)
        if conv_id is None:
            return missing_session(_AGY_FORMAT, server=server, account=resolved_account, reason="no_conversation_id_observed")
        app_dir = _native_agy_app_dir(account, env)
        if not _agy_native_has_session(app_dir, conv_id):
            return missing_session(
                _AGY_FORMAT, server=server, account=resolved_account, session_id=conv_id,
                reason="native_session_files_not_found",
            )
        return {
            "schema": SCHEMA,
            "provider": _AGY_FORMAT,
            "id": conv_id,
            "account": resolved_account,
            "server": server,
            "status": "available",
            "kind": "native",
            "place": str(app_dir),
            "retained_at": retained_dt.isoformat(),
            "expires_at": expires_dt.isoformat(),
            "disposition": "native",
        }
    if agent == _CODEX_FORMAT:
        resolved_account = _default_account(_CODEX_FORMAT, account)
        thread_id = extract_codex_session_id(stdout_path)
        if thread_id is None:
            return missing_session(_CODEX_FORMAT, server=server, account=resolved_account, reason="no_thread_id_observed")
        codex_home = _native_codex_home(account, env)
        rollout = _find_codex_rollout(codex_home, thread_id)
        if rollout is None:
            return missing_session(
                _CODEX_FORMAT, server=server, account=resolved_account, session_id=thread_id,
                reason="native_rollout_not_found",
            )
        return _with_codex_model({
            "schema": SCHEMA,
            "provider": _CODEX_FORMAT,
            "id": thread_id,
            "account": resolved_account,
            "server": server,
            "status": "available",
            "kind": "native",
            "place": str(rollout),
            "bytes": rollout.lstat().st_size,
            "retained_at": retained_dt.isoformat(),
            "expires_at": expires_dt.isoformat(),
            "disposition": "native",
        })
    if agent == _CLAUDE_FORMAT:
        resolved_account = _default_account(_CLAUDE_FORMAT, account)
        session_id = extract_claude_session_id(stdout_path)
        if session_id is None:
            return missing_session(_CLAUDE_FORMAT, server=server, account=resolved_account, reason="no_session_id_observed")
        transcript: Path | None = None
        for claude_dir in _native_claude_dirs(account, env):
            transcript = _find_claude_transcript(claude_dir, session_id, worktree=worktree)
            if transcript is not None:
                break
        if transcript is None:
            return missing_session(
                _CLAUDE_FORMAT, server=server, account=resolved_account, session_id=session_id,
                reason="native_transcript_not_found",
            )
        return {
            "schema": SCHEMA,
            "provider": _CLAUDE_FORMAT,
            "id": session_id,
            "account": resolved_account,
            "server": server,
            "status": "available",
            "kind": "native",
            "place": str(transcript),
            "bytes": transcript.lstat().st_size,
            "retained_at": retained_dt.isoformat(),
            "expires_at": expires_dt.isoformat(),
            "disposition": "native",
        }
    return missing_session(agent, server=server, account=account, reason="provider_has_no_session_store")


def validate_session_record(raw: object) -> dict[str, Any] | None:
    """Validate an untrusted peer-reported session summary before storing it in a task record."""
    if not isinstance(raw, dict) or raw.get("schema") != SCHEMA:
        return None
    if not (set(raw) <= _SESSION_RECORD_KEYS):
        return None
    provider = raw.get("provider")
    status = raw.get("status")
    if not isinstance(provider, str) or status not in ("available", "missing"):
        return None
    cleaned: dict[str, Any] = {"schema": SCHEMA, "provider": provider, "status": status}
    for key in ("id", "account", "server", "kind", "place", "retained_at", "expires_at",
                "disposition", "disposition_reason", "expired_at", "reason"):
        if key in raw:
            value = raw[key]
            if value is not None and (not isinstance(value, str) or len(value) > 1024):
                return None
            cleaned[key] = value
    if "model" in raw:
        if not isinstance(raw["model"], str) or not _MODEL_RE.fullmatch(raw["model"]):
            return None
        cleaned["model"] = raw["model"]
    for key in ("files", "bytes", "dev", "ino"):
        if key in raw:
            value = raw[key]
            if value is not None and (type(value) is not int or value < 0):
                return None
            cleaned[key] = value
    return cleaned


# --- 48-hour expiry cleanup (main, peer, and tmp_sweep) ---


def session_expired(record: dict[str, Any], *, now: float | None = None) -> bool:
    """Whether a terminal local task's kept sandbox session has passed its 48-hour retention window."""
    from lu_machinery.dispatcher import store as task_store

    status = record.get("status")
    if not isinstance(status, str) or status not in task_store.TERMINAL:
        return False
    session = record.get("session")
    if (not isinstance(session, dict) or session.get("kind") != "kept"
            or session.get("disposition") not in ("retained", "failed")
            or session.get("server") not in (None, "main")):
        return False
    current = time.time() if now is None else now
    expiry = _parse_iso_ts(session.get("expires_at"))
    if expiry is not None:
        return current >= expiry
    finished = _parse_iso_ts(record.get("finished_at"))
    return finished is not None and current >= finished + RETENTION_SECONDS


def expire_record_session(record: dict[str, Any], *, dest_root: Path | None = None) -> None:
    """Remove a terminal task's expired kept session directory and record the disposition."""
    session = record.get("session")
    if not isinstance(session, dict) or session.get("kind") != "kept":
        return
    place = session.get("place")
    if not isinstance(place, str) or not place:
        session.update(disposition="refused", disposition_reason="session place missing")
        return
    root = kept_sessions_root(dest_root, create=False)
    target = Path(place)
    if target.parent != root or target.name in ("", ".", "..") or not _SAFE_COMPONENT_RE.fullmatch(target.name):
        session.update(disposition="refused", disposition_reason="session place outside kept-sessions root")
        return
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        session.update(
            disposition="absent", disposition_reason="session directory already absent",
            expired_at=_now_dt().isoformat(),
        )
        return
    except OSError as exc:
        session.update(disposition="failed", disposition_reason=f"{type(exc).__name__}: {exc}"[:300])
        return
    expected_dev, expected_ino = session.get("dev"), session.get("ino")
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
            or (type(expected_dev) is int and info.st_dev != expected_dev)
            or (type(expected_ino) is int and info.st_ino != expected_ino)):
        session.update(disposition="refused", disposition_reason="session directory identity mismatch")
        return
    try:
        _remove_tree(target)
    except OSError as exc:
        session.update(disposition="failed", disposition_reason=f"{type(exc).__name__}: {exc}"[:300])
        return
    session.update(
        disposition="removed", disposition_reason="retention window elapsed",
        expired_at=_now_dt().isoformat(),
    )


def expire_kept_sessions_dir(
    base: Path | None = None,
    *,
    active_places: frozenset[str] = frozenset(),
    apply: bool = True,
    now: float | None = None,
) -> dict[str, int]:
    """Sweep expired directories under ``<base>/kept-sessions`` (48h+ old, never touching active tasks)."""
    root = kept_sessions_root(base, create=False)
    report = {"checked": 0, "would_remove": 0, "removed": 0, "kept": 0, "bytes_reclaimable": 0, "bytes_reclaimed": 0, "errors": 0}
    if not os.path.lexists(root):
        return report
    try:
        root_info = os.lstat(root)
        if not stat.S_ISDIR(root_info.st_mode) or root_info.st_uid != os.geteuid():
            report["errors"] += 1
            return report
        names = sorted(os.listdir(root))
    except OSError:
        report["errors"] += 1
        return report
    current = time.time() if now is None else now
    uid = os.geteuid()
    for name in names:
        candidate = root / name
        report["checked"] += 1
        try:
            info = os.lstat(candidate)
        except FileNotFoundError:
            continue
        except OSError:
            report["errors"] += 1
            continue
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != uid or str(candidate) in active_places:
            report["kept"] += 1
            continue
        if name.startswith(".staging-"):
            if current - info.st_mtime < STAGING_STALE_SECONDS:
                report["kept"] += 1
                continue
            expired = True
            entry_bytes = 0
        else:
            meta = _read_meta(candidate)
            expiry = _parse_iso_ts(meta.get("expires_at")) if meta else None
            if expiry is None:
                expiry = info.st_mtime + RETENTION_SECONDS
            expired = current >= expiry
            entry_bytes = meta["bytes"] if meta and type(meta.get("bytes")) is int else 0
        if not expired:
            report["kept"] += 1
            continue
        report["would_remove"] += 1
        report["bytes_reclaimable"] += entry_bytes
        if not apply:
            continue
        try:
            _remove_tree(candidate)
            report["removed"] += 1
            report["bytes_reclaimed"] += entry_bytes
        except OSError:
            report["errors"] += 1
    return report
