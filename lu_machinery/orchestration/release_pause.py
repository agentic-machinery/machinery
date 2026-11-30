"""Coordinate release-install worker pause, hand-off verification, and takeover resume.

When a release must be installed, the CTO runs ``send`` (requiring ``--confirm-owner-go``) to
record an authoritative pause in the task store and publish ``RELEASE-PAUSE`` on Fleet Comms to
every live write worker. Because Fleet Comms ``AuthorityService`` records caller-supplied
``sender`` without cryptographic caller authentication and write workers run outside the write
boundary, workers must verify both ``sender == "claude-cto"`` and the task-store pause record
(``pause_id``, ``token``, ``owner_go_ref``, active state, target membership, and ``run_nonce``)
via ``verify`` before stopping work. After the install, ``status`` reports each target's
hand-off and pushed-head match, and ``resume`` dispatches one ``takeover`` worker per verified
hand-off while refusing any task that did not hand off.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import hmac
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import unicodedata
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from lu_machinery import cto_safe_mode
from lu_machinery.common import json_depth
from lu_machinery.common.git_context import validate_plain_branch_name
from lu_machinery.common.repo_root import project_interpreter
from lu_machinery.common.safe_open import UnsafeEntryError, safe_open_below
from lu_machinery.common.task_store_paths import tasks_dir as default_tasks_dir
from lu_machinery.dispatcher.store import ACTIVE as ACTIVE_STATUSES
from lu_machinery.dispatcher.store import TERMINAL as TERMINAL_STATUSES
from lu_machinery.fleet_comms.authority import AuthorityService, AuthorityServiceError
from lu_machinery.fleet_comms.paths import default_plane_root
from lu_machinery.orchestration.task_record_store import (
    iter_task_records,
    locate_task_record,
    parse_task_record,
    read_regular_bytes,
)

SCHEMA_VERSION = 1
CTO_SENDER = cto_safe_mode.CTO_SEAT
DEFAULT_CHANNEL = "cto"
DEFAULT_REASON = "release install"
PAUSE_DIR_NAME = "release-pauses"
PAUSE_PREFIX = "RELEASE-PAUSE"
AUTHENTICATION_NOTE = (
    "Fleet Comms authority records caller-supplied sender without cryptographic caller "
    "authentication; workers must require sender=='claude-cto' and verify pause_id+token "
    "against the task-store pause record."
)

_MAX_RECORD_BYTES = 256 * 1024
_MAX_HANDOFF_BYTES = 2 * 1024 * 1024
_JSON_MAX_DEPTH = 32
_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_TOKEN_RE = re.compile(r"^[0-9a-f]{32,128}$")
_SHA40_RE = re.compile(r"^[0-9a-f]{40}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_HEADER_KV_RE = re.compile(r"([a-z_]+)=([^\s]+)")
_FORBIDDEN_BRANCHES = frozenset({"main", "master"})
_EXIT_OK = 0
_EXIT_REFUSED = 2
_EXIT_ERROR = 1

DispatchRunner = Callable[[list[str]], tuple[int, str, str]]


class ReleasePauseError(ValueError):
    """Typed fail-closed refusal for release-pause operations."""

    def __init__(self, code: str, reason: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(f"{code}: {reason}")
        self.code = code
        self.reason = reason
        self.details = details or {}

    def to_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"ok": False, "code": self.code, "reason": self.reason}
        if self.details:
            payload["details"] = self.details
        return payload


def _utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _has_forbidden_chars(text: str) -> bool:
    for ch in text:
        code = ord(ch)
        if code < 0x20 or 0x7F <= code <= 0x9F:
            return True
        if unicodedata.category(ch) in ("Cf", "Zl", "Zp"):
            return True
    return False


def _validate_slug(value: str, *, field: str, code: str) -> str:
    if not isinstance(value, str) or not _SLUG_RE.fullmatch(value) or ".." in value:
        raise ReleasePauseError(code, f"{field} must match {_SLUG_RE.pattern} without '..'")
    return value


def _validate_single_line(value: str | None, *, field: str, code: str, max_len: int = 200) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ReleasePauseError(code, f"{field} must be a non-blank string")
    cleaned = value.strip()
    if len(cleaned) > max_len or _has_forbidden_chars(cleaned):
        raise ReleasePauseError(code, f"{field} must be single-line printable text <= {max_len} chars")
    return cleaned


def _validate_token(value: str | None) -> str:
    if not isinstance(value, str) or not _TOKEN_RE.fullmatch(value):
        raise ReleasePauseError("PAUSE_TOKEN_INVALID", "token must be a lowercase hex string (32-128 chars)")
    return value


def _validate_sha40(value: str | None, *, field: str = "head") -> str:
    if not isinstance(value, str) or not _SHA40_RE.fullmatch(value):
        raise ReleasePauseError("INVALID_HEAD_SHA", f"{field} must be a 40-character lowercase hex SHA")
    return value


def _validate_sha256(value: str | None, *, field: str = "handoff_sha256") -> str:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise ReleasePauseError("INVALID_HANDOFF_SHA256", f"{field} must be a 64-character lowercase hex SHA-256")
    return value


def _validate_pr(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ReleasePauseError("INVALID_PR_NUMBER", "pr must be a positive integer")
    return value


def _require_cto_caller(environ: Mapping[str, str], initiator: str | None) -> None:
    if cto_safe_mode.is_worker(environ):
        raise ReleasePauseError(
            "CTO_CALLER_REQUIRED",
            "dispatched workers cannot run CTO release-pause control commands",
        )
    if not cto_safe_mode.is_cto_caller(environ, initiator):
        raise ReleasePauseError(
            "CTO_CALLER_REQUIRED",
            "command requires the CTO seat (SESSION_SEAT=cto, SESSION_EPIC=epics, or --initiator claude-cto "
            "outside any dispatched worker)",
        )


def _resolve_tasks_dir(tasks_dir: Path | None) -> Path:
    root = tasks_dir if tasks_dir is not None else default_tasks_dir()
    return root.expanduser()


def _pause_store_root(tasks_dir: Path) -> Path:
    return tasks_dir / PAUSE_DIR_NAME


def _ensure_safe_dir(path: Path, *, anchor: Path | None = None) -> None:
    """Create ``path`` without following symlinks at any component below ``anchor``."""
    base = anchor if anchor is not None else path.parent
    if base.is_symlink():
        raise ReleasePauseError("UNSAFE_PAUSE_PATH", f"refusing symlink anchor: {base.name}")
    try:
        rel_parts = path.relative_to(base).parts
    except ValueError:
        rel_parts = ()
    current = base
    if not current.exists():
        current.mkdir(parents=True, exist_ok=True, mode=0o700)
    info = os.lstat(current)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        raise ReleasePauseError("UNSAFE_PAUSE_PATH", f"directory is not an owned directory: {current.name}")
    for part in rel_parts:
        current = current / part
        if current.is_symlink():
            raise ReleasePauseError("UNSAFE_PAUSE_PATH", f"refusing symlink directory: {current.name}")
        current.mkdir(exist_ok=True, mode=0o700)
        info = os.lstat(current)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
            raise ReleasePauseError("UNSAFE_PAUSE_PATH", f"directory is not an owned directory: {current.name}")


def _open_owned_dir(path: Path) -> int:
    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        raise
    except OSError as exc:
        raise ReleasePauseError("UNSAFE_PAUSE_PATH", f"directory cannot be opened safely ({type(exc).__name__})") from None
    info = os.fstat(fd)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        os.close(fd)
        raise ReleasePauseError("UNSAFE_PAUSE_PATH", "directory is not owned by the current user")
    return fd


def _read_json_below(directory: Path, filename: str, *, not_found_code: str, invalid_code: str) -> dict[str, Any]:
    try:
        dir_fd = _open_owned_dir(directory)
    except FileNotFoundError:
        raise ReleasePauseError(not_found_code, f"missing directory for {filename}") from None
    try:
        try:
            fd = safe_open_below(dir_fd, filename, os.O_RDONLY)
        except FileNotFoundError:
            raise ReleasePauseError(not_found_code, f"{filename} does not exist") from None
        except UnsafeEntryError:
            raise ReleasePauseError(invalid_code, f"{filename} is a symlink, non-regular file, or foreign-owned") from None
        except OSError as exc:
            raise ReleasePauseError(invalid_code, f"{filename} could not be opened ({type(exc).__name__})") from None
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read(_MAX_RECORD_BYTES + 1)
    finally:
        os.close(dir_fd)
    if len(raw) > _MAX_RECORD_BYTES:
        raise ReleasePauseError(invalid_code, f"{filename} exceeds {_MAX_RECORD_BYTES} bytes")
    try:
        parsed = json_depth.loads(raw.decode("utf-8"), max_depth=_JSON_MAX_DEPTH)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ReleasePauseError(invalid_code, f"{filename} is not valid bounded JSON") from None
    if not isinstance(parsed, dict):
        raise ReleasePauseError(invalid_code, f"{filename} must be a JSON object")
    return parsed


def _write_json_atomic(
    directory: Path,
    filename: str,
    payload: Mapping[str, Any],
    *,
    anchor: Path | None = None,
) -> Path:
    _ensure_safe_dir(directory, anchor=anchor)
    data = (json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
    tmp_name = f".{filename}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
    dir_fd = _open_owned_dir(directory)
    try:
        try:
            fd = safe_open_below(dir_fd, tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except (UnsafeEntryError, OSError) as exc:
            raise ReleasePauseError("WRITE_FAILED", f"could not stage {filename} ({type(exc).__name__})") from None
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
        except BaseException:
            with contextlib.suppress(OSError):
                os.unlink(tmp_name, dir_fd=dir_fd)
            raise
    finally:
        os.close(dir_fd)
    return directory / filename


def _read_regular_sha256(path: Path) -> str:
    if path.is_symlink():
        raise ReleasePauseError("UNSAFE_HANDOFF_FILE", "handoff_path must not be a symlink")
    try:
        dir_fd = _open_owned_dir(path.parent)
    except FileNotFoundError:
        raise ReleasePauseError("HANDOFF_FILE_MISSING", "handoff_path parent directory does not exist") from None
    try:
        try:
            fd = safe_open_below(dir_fd, path.name, os.O_RDONLY)
        except FileNotFoundError:
            raise ReleasePauseError("HANDOFF_FILE_MISSING", "handoff_path does not exist") from None
        except UnsafeEntryError:
            raise ReleasePauseError("UNSAFE_HANDOFF_FILE", "handoff_path must be an owned regular file") from None
        except OSError as exc:
            raise ReleasePauseError("UNSAFE_HANDOFF_FILE", f"handoff_path unreadable ({type(exc).__name__})") from None
        hasher = hashlib.sha256()
        total = 0
        with os.fdopen(fd, "rb") as handle:
            while chunk := handle.read(65536):
                total += len(chunk)
                if total > _MAX_HANDOFF_BYTES:
                    raise ReleasePauseError(
                        "HANDOFF_FILE_TOO_LARGE",
                        f"handoff_path exceeds {_MAX_HANDOFF_BYTES} bytes",
                    )
                hasher.update(chunk)
    finally:
        os.close(dir_fd)
    if total == 0:
        raise ReleasePauseError("HANDOFF_FILE_EMPTY", "handoff_path must not be empty")
    return hasher.hexdigest()


def _load_task_record(tasks_dir: Path, task_id: str) -> dict[str, Any] | None:
    path = locate_task_record(tasks_dir, task_id)
    if path is None:
        return None
    try:
        raw = read_regular_bytes(path)
        record = parse_task_record(path, raw)
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) and record.get("task_id") == task_id else None


def _discover_live_write_tasks(tasks_dir: Path) -> dict[str, dict[str, Any]]:
    live: dict[str, dict[str, Any]] = {}
    if not tasks_dir.is_dir():
        return live
    for path in iter_task_records(tasks_dir, include_archive=False):
        try:
            record = parse_task_record(path, read_regular_bytes(path))
        except (OSError, ValueError):
            continue
        if not isinstance(record, dict):
            continue
        task_id = record.get("task_id")
        if not isinstance(task_id, str) or not _SLUG_RE.fullmatch(task_id):
            continue
        if record.get("status") not in ACTIVE_STATUSES:
            continue
        if record.get("mode") != "workspace-write":
            continue
        if "orchestrator" in record:
            continue
        live[task_id] = record
    return live


def _read_bounded_text(path: Path, *, max_bytes: int = _MAX_RECORD_BYTES) -> str:
    resolved = path.expanduser()
    if resolved.is_symlink():
        raise ReleasePauseError("UNSAFE_MESSAGE_FILE", "message_body_file must not be a symlink")
    try:
        dir_fd = _open_owned_dir(resolved.parent)
    except FileNotFoundError:
        raise ReleasePauseError("MESSAGE_FILE_MISSING", "message_body_file parent directory does not exist") from None
    try:
        try:
            fd = safe_open_below(dir_fd, resolved.name, os.O_RDONLY)
        except FileNotFoundError:
            raise ReleasePauseError("MESSAGE_FILE_MISSING", "message_body_file does not exist") from None
        except UnsafeEntryError:
            raise ReleasePauseError("UNSAFE_MESSAGE_FILE", "message_body_file must be an owned regular file") from None
        except OSError as exc:
            raise ReleasePauseError("UNSAFE_MESSAGE_FILE", f"message_body_file unreadable ({type(exc).__name__})") from None
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read(max_bytes + 1)
    finally:
        os.close(dir_fd)
    if len(raw) > max_bytes:
        raise ReleasePauseError("MESSAGE_FILE_TOO_LARGE", f"message_body_file exceeds {max_bytes} bytes")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ReleasePauseError("MESSAGE_FILE_INVALID", "message_body_file is not valid UTF-8") from None


def parse_release_pause_message(body: str) -> dict[str, str]:
    """Parse the ``RELEASE-PAUSE`` header line from a Fleet Comms message body."""
    if not isinstance(body, str) or not body.startswith(f"{PAUSE_PREFIX} "):
        raise ReleasePauseError(
            "NOT_RELEASE_PAUSE_MESSAGE",
            f"message body must start with '{PAUSE_PREFIX} '",
        )
    first_line = body.splitlines()[0]
    rest = first_line[len(PAUSE_PREFIX) + 1 :].strip()
    fields: dict[str, str] = {}
    for part in rest.split():
        match = _HEADER_KV_RE.fullmatch(part)
        if match is None:
            raise ReleasePauseError("NOT_RELEASE_PAUSE_MESSAGE", f"malformed header token {part!r}")
        key, val = match.group(1), match.group(2)
        if key in fields:
            raise ReleasePauseError("NOT_RELEASE_PAUSE_MESSAGE", f"duplicate header field {key!r}")
        fields[key] = val
    pause_id = _validate_slug(fields.get("pause_id", ""), field="pause_id", code="PAUSE_ID_INVALID")
    token = _validate_token(fields.get("token"))
    owner_go = _validate_single_line(fields.get("owner_go"), field="owner_go", code="OWNER_GO_REQUIRED", max_len=128)
    return {"pause_id": pause_id, "token": token, "owner_go": owner_go}


def _format_pause_message(
    *,
    pause_id: str,
    token: str,
    owner_go_ref: str,
    reason: str,
    task_id: str,
    run_nonce: str,
) -> str:
    return (
        f"{PAUSE_PREFIX} pause_id={pause_id} token={token} owner_go={owner_go_ref}\n"
        f"reason: {reason}\n"
        f"target_task_id: {task_id}\n"
        f"target_run_nonce: {run_nonce}\n"
        "Verify before acting:\n"
        f'"$PY" -m lu_machinery.orchestration.release_pause verify '
        f"--pause-id {pause_id} --token {token} --task-id {task_id} --sender {CTO_SENDER}\n"
        "After verification exits 0: stop new edits/reviews, commit and push your branch, open or update a "
        "draft PR carrying your hand-off record, record the hand-off via release_pause record-handoff, "
        "notify claude-cto on channel cto, ack this delivery, and settle with a clean worktree.\n"
    )


def _load_pause_record(tasks_dir: Path, pause_id: str) -> dict[str, Any]:
    validated = _validate_slug(pause_id, field="pause_id", code="PAUSE_ID_INVALID")
    record = _read_json_below(
        _pause_store_root(tasks_dir) / validated,
        "pause.json",
        not_found_code="PAUSE_RECORD_NOT_FOUND",
        invalid_code="PAUSE_RECORD_INVALID",
    )
    if record.get("schema_version") != SCHEMA_VERSION or record.get("pause_id") != validated:
        raise ReleasePauseError("PAUSE_RECORD_INVALID", "pause.json schema_version or pause_id mismatch")
    if not isinstance(record.get("targets"), dict):
        raise ReleasePauseError("PAUSE_RECORD_INVALID", "pause.json targets must be an object")
    return record


def _resolve_pause_id(tasks_dir: Path, pause_id: str | None) -> str:
    if pause_id is not None:
        return _validate_slug(pause_id, field="pause_id", code="PAUSE_ID_INVALID")
    store_root = _pause_store_root(tasks_dir)
    if not store_root.is_dir() or store_root.is_symlink():
        raise ReleasePauseError("NO_PAUSE_FOUND", "no release-pause records exist in the task store")
    candidates: list[tuple[str, str]] = []
    for entry in sorted(store_root.iterdir()):
        if entry.is_symlink() or not entry.is_dir() or not _SLUG_RE.fullmatch(entry.name):
            continue
        try:
            rec = _load_pause_record(tasks_dir, entry.name)
        except ReleasePauseError:
            continue
        created = rec.get("created_at")
        if isinstance(created, str):
            candidates.append((created, entry.name))
    if not candidates:
        raise ReleasePauseError("NO_PAUSE_FOUND", "no valid release-pause records exist in the task store")
    candidates.sort()
    return candidates[-1][1]


def active_pauses(*, tasks_dir: Path | None = None) -> list[dict[str, Any]]:
    """Return every active release-pause record currently stored under ``tasks_dir``."""
    root = _resolve_tasks_dir(tasks_dir)
    store_root = _pause_store_root(root)
    if not store_root.is_dir() or store_root.is_symlink():
        return []
    found: list[dict[str, Any]] = []
    for entry in sorted(store_root.iterdir()):
        if entry.is_symlink() or not entry.is_dir() or not _SLUG_RE.fullmatch(entry.name):
            continue
        try:
            rec = _load_pause_record(root, entry.name)
        except ReleasePauseError:
            continue
        if rec.get("state") == "active":
            found.append(rec)
    return found


def send_pause(
    *,
    confirm_owner_go: str | None,
    reason: str = DEFAULT_REASON,
    pause_id: str | None = None,
    task_ids: Sequence[str] | None = None,
    channel: str = DEFAULT_CHANNEL,
    initiator: str | None = None,
    tasks_dir: Path | None = None,
    fleet_root: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Record a release pause in the task store and publish ``RELEASE-PAUSE`` to live write tasks."""
    owner_go = _validate_single_line(
        confirm_owner_go,
        field="--confirm-owner-go",
        code="OWNER_GO_REQUIRED",
        max_len=128,
    )
    if any(ch.isspace() for ch in owner_go):
        raise ReleasePauseError("OWNER_GO_REQUIRED", "--confirm-owner-go must be a single reference token without spaces")
    env = os.environ if environ is None else environ
    _require_cto_caller(env, initiator)
    clean_reason = _validate_single_line(reason, field="reason", code="INVALID_REASON", max_len=240)
    clean_channel = _validate_slug(channel, field="channel", code="INVALID_CHANNEL")
    root = _resolve_tasks_dir(tasks_dir)

    if pause_id is None:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
        resolved_pause_id = f"rp-{stamp}-{secrets.token_hex(3)}"
    else:
        resolved_pause_id = _validate_slug(pause_id, field="pause_id", code="PAUSE_ID_INVALID")

    pause_dir = _pause_store_root(root) / resolved_pause_id
    if pause_dir.exists() or pause_dir.is_symlink():
        raise ReleasePauseError("PAUSE_ALREADY_EXISTS", f"pause_id {resolved_pause_id!r} already exists")

    live_write = _discover_live_write_tasks(root)
    if task_ids:
        selected: dict[str, dict[str, Any]] = {}
        for raw_tid in task_ids:
            tid = _validate_slug(raw_tid, field="task_id", code="TASK_ID_INVALID")
            if tid not in live_write:
                raise ReleasePauseError(
                    "TARGET_NOT_LIVE_WRITE_TASK",
                    f"task {tid!r} is not a live workspace-write worker in {root}",
                )
            selected[tid] = live_write[tid]
    else:
        selected = live_write

    token = secrets.token_hex(16)
    created_at = _utc_now()
    targets: dict[str, dict[str, Any]] = {}
    for tid in sorted(selected):
        rec = selected[tid]
        branch = rec.get("publish_branch") or rec.get("worktree_branch")
        targets[tid] = {
            "task_id": tid,
            "run_nonce": str(rec.get("run_nonce") or ""),
            "repo": rec.get("repo"),
            "repository": rec.get("repository"),
            "branch": branch,
            "agent": rec.get("agent"),
            "model": rec.get("model"),
            "effort": rec.get("effort") or "high",
            "owned_paths": list(rec.get("owned_paths") or []),
            "prompt_file": rec.get("prompt_file"),
            "worktree_path": rec.get("worktree_path"),
            "started_at": rec.get("started_at"),
            "message_id": None,
            "delivery_ids": [],
        }

    pause_record: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "pause_id": resolved_pause_id,
        "state": "active",
        "sender": CTO_SENDER,
        "owner_go_ref": owner_go,
        "reason": clean_reason,
        "token": token,
        "created_at": created_at,
        "channel": clean_channel,
        "targets": targets,
    }
    # Write the authoritative pause record before publishing Fleet messages so workers never race verification.
    record_path = _write_json_atomic(pause_dir, "pause.json", pause_record, anchor=root)

    failed_publishes: list[dict[str, str]] = []
    sent_count = 0
    if targets:
        plane_root = fleet_root if fleet_root is not None else default_plane_root()
        try:
            with AuthorityService(root=plane_root) as service:
                for tid, target in targets.items():
                    body = _format_pause_message(
                        pause_id=resolved_pause_id,
                        token=token,
                        owner_go_ref=owner_go,
                        reason=clean_reason,
                        task_id=tid,
                        run_nonce=str(target["run_nonce"]),
                    )
                    try:
                        message = service.publish_message(
                            sender=CTO_SENDER,
                            body=body,
                            channel=clean_channel,
                            recipients=(tid,),
                            kind="request",
                            provenance={"Source": "cto", "Agent": CTO_SENDER, "Via": "release-pause"},
                            idempotency_key=f"release-pause-{resolved_pause_id}-{tid}",
                        )
                    except AuthorityServiceError as exc:
                        failed_publishes.append({"task_id": tid, "error": str(exc)})
                        continue
                    target["message_id"] = message.message_id
                    target["delivery_ids"] = list(message.delivery_ids)
                    sent_count += 1
        except (AuthorityServiceError, OSError) as exc:
            raise ReleasePauseError("FLEET_PUBLISH_UNAVAILABLE", f"fleet comms publish failed: {exc}") from None
        _write_json_atomic(pause_dir, "pause.json", pause_record, anchor=root)

    result: dict[str, Any] = {
        "ok": len(failed_publishes) == 0,
        "pause_id": resolved_pause_id,
        "pause_record": str(record_path),
        "state": "active",
        "owner_go_ref": owner_go,
        "reason": clean_reason,
        "created_at": created_at,
        "channel": clean_channel,
        "sent": sent_count,
        "targets": sorted(targets),
        "failed_publishes": failed_publishes,
        "authentication_note": AUTHENTICATION_NOTE,
    }
    if failed_publishes:
        raise ReleasePauseError(
            "PARTIAL_PUBLISH_FAILURE",
            f"failed to publish RELEASE-PAUSE to {len(failed_publishes)} target(s)",
            details=result,
        )
    return result


def verify_pause(
    *,
    pause_id: str,
    token: str,
    task_id: str,
    sender: str,
    run_nonce: str | None = None,
    message_body: str | None = None,
    tasks_dir: Path | None = None,
) -> dict[str, Any]:
    """Fail-closed worker verification of a ``RELEASE-PAUSE`` message against the task-store record."""
    if sender != CTO_SENDER:
        raise ReleasePauseError(
            "NON_CTO_SENDER",
            f"refusing RELEASE-PAUSE from sender {sender!r}; only exact {CTO_SENDER!r} is authorized",
        )
    clean_pause_id = _validate_slug(pause_id, field="pause_id", code="PAUSE_ID_INVALID")
    clean_token = _validate_token(token)
    clean_task_id = _validate_slug(task_id, field="task_id", code="TASK_ID_INVALID")

    if message_body is not None:
        parsed_header = parse_release_pause_message(message_body)
        if parsed_header["pause_id"] != clean_pause_id or not hmac.compare_digest(parsed_header["token"], clean_token):
            raise ReleasePauseError("MESSAGE_HEADER_MISMATCH", "message header pause_id/token disagrees with arguments")

    root = _resolve_tasks_dir(tasks_dir)
    record = _load_pause_record(root, clean_pause_id)
    if record.get("state") != "active":
        raise ReleasePauseError("PAUSE_NOT_ACTIVE", f"pause {clean_pause_id!r} state is {record.get('state')!r}")
    if record.get("sender") != CTO_SENDER:
        raise ReleasePauseError("PAUSE_RECORD_INVALID", "pause record sender is not claude-cto")
    owner_go = _validate_single_line(record.get("owner_go_ref"), field="owner_go_ref", code="PAUSE_RECORD_INVALID", max_len=128)
    stored_token = record.get("token")
    if not isinstance(stored_token, str) or not _TOKEN_RE.fullmatch(stored_token):
        raise ReleasePauseError("PAUSE_RECORD_INVALID", "pause record token is missing or invalid")
    if not hmac.compare_digest(stored_token, clean_token):
        raise ReleasePauseError("PAUSE_TOKEN_MISMATCH", "token does not match the task-store pause record")

    targets = record["targets"]
    target = targets.get(clean_task_id)
    if not isinstance(target, dict):
        raise ReleasePauseError("TASK_NOT_TARGETED", f"task {clean_task_id!r} is not targeted by pause {clean_pause_id!r}")

    expected_nonce = str(target.get("run_nonce") or "")
    effective_nonce = run_nonce
    if effective_nonce is None:
        live_record = _load_task_record(root, clean_task_id)
        if isinstance(live_record, dict) and isinstance(live_record.get("run_nonce"), str):
            effective_nonce = live_record["run_nonce"]
    if expected_nonce:
        if effective_nonce is None:
            raise ReleasePauseError(
                "RUN_NONCE_UNVERIFIABLE",
                f"task {clean_task_id!r} run_nonce cannot be read to verify against the targeted pause run",
            )
        if effective_nonce != expected_nonce:
            raise ReleasePauseError(
                "RUN_NONCE_MISMATCH",
                f"task {clean_task_id!r} run_nonce does not match the targeted pause run",
            )

    return {
        "ok": True,
        "verified": True,
        "pause_id": clean_pause_id,
        "task_id": clean_task_id,
        "run_nonce": expected_nonce,
        "sender": CTO_SENDER,
        "owner_go_ref": owner_go,
        "reason": record.get("reason"),
        "created_at": record.get("created_at"),
    }


def verify_pause_delivery(
    delivery: Mapping[str, Any],
    *,
    task_id: str,
    run_nonce: str | None = None,
    tasks_dir: Path | None = None,
) -> dict[str, Any]:
    """Verify a raw Fleet Comms ``deliveries receive`` delivery object."""
    sender = delivery.get("sender")
    if not isinstance(sender, str):
        raise ReleasePauseError("NON_CTO_SENDER", "delivery is missing a string sender")
    if sender != CTO_SENDER:
        raise ReleasePauseError(
            "NON_CTO_SENDER",
            f"refusing RELEASE-PAUSE from sender {sender!r}; only exact {CTO_SENDER!r} is authorized",
        )
    body = delivery.get("body")
    if not isinstance(body, str):
        raise ReleasePauseError("NOT_RELEASE_PAUSE_MESSAGE", "delivery is missing a text body")
    parsed = parse_release_pause_message(body)
    return verify_pause(
        pause_id=parsed["pause_id"],
        token=parsed["token"],
        task_id=task_id,
        sender=sender,
        run_nonce=run_nonce,
        message_body=body,
        tasks_dir=tasks_dir,
    )


def record_handoff(
    *,
    pause_id: str,
    token: str,
    task_id: str,
    branch: str,
    head_sha: str,
    pr_number: int,
    handoff_path: Path,
    handoff_sha256: str,
    repo: str | None = None,
    pr_url: str | None = None,
    run_nonce: str | None = None,
    tasks_dir: Path | None = None,
) -> dict[str, Any]:
    """Validate and durably record one worker's release-pause hand-off receipt."""
    verified = verify_pause(
        pause_id=pause_id,
        token=token,
        task_id=task_id,
        sender=CTO_SENDER,
        run_nonce=run_nonce,
        tasks_dir=tasks_dir,
    )
    root = _resolve_tasks_dir(tasks_dir)
    if not isinstance(branch, str) or _has_forbidden_chars(branch):
        raise ReleasePauseError("INVALID_BRANCH", "branch contains forbidden control or format characters")
    try:
        clean_branch = validate_plain_branch_name(branch, repo_root=root)
    except ValueError as exc:
        raise ReleasePauseError("INVALID_BRANCH", str(exc)) from None
    if clean_branch in _FORBIDDEN_BRANCHES:
        raise ReleasePauseError("INVALID_BRANCH", f"refusing protected base branch {clean_branch!r}")
    clean_head = _validate_sha40(head_sha)
    clean_pr = _validate_pr(pr_number)
    expected_digest = _validate_sha256(handoff_sha256)
    resolved_handoff = handoff_path.expanduser()
    actual_digest = _read_regular_sha256(resolved_handoff)
    if not hmac.compare_digest(actual_digest, expected_digest):
        raise ReleasePauseError(
            "HANDOFF_SHA256_MISMATCH",
            f"handoff file digest {actual_digest} does not match claimed {expected_digest}",
        )

    pause_record = _load_pause_record(root, verified["pause_id"])
    target = pause_record["targets"][verified["task_id"]]
    target_branch = target.get("branch")
    if isinstance(target_branch, str) and target_branch and clean_branch != target_branch:
        raise ReleasePauseError(
            "BRANCH_MISMATCH",
            f"handoff branch {clean_branch!r} does not match targeted branch {target_branch!r}",
        )
    clean_repo = repo or target.get("repository") or target.get("repo")
    clean_url = _validate_single_line(pr_url, field="pr_url", code="INVALID_PR_URL", max_len=300) if pr_url else None

    receipt: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "pause_id": verified["pause_id"],
        "task_id": verified["task_id"],
        "run_nonce": verified["run_nonce"],
        "repo": clean_repo,
        "branch": clean_branch,
        "head_sha": clean_head,
        "pr": clean_pr,
        "pr_url": clean_url,
        "handoff_path": str(resolved_handoff),
        "handoff_sha256": actual_digest,
        "recorded_at": _utc_now(),
    }
    handoffs_dir = _pause_store_root(root) / verified["pause_id"] / "handoffs"
    receipt_path = _write_json_atomic(handoffs_dir, f"{verified['task_id']}.json", receipt, anchor=root)
    return {"ok": True, "receipt_path": str(receipt_path), **receipt}


def _read_optional_receipt(directory: Path, filename: str) -> dict[str, Any] | None:
    try:
        return _read_json_below(
            directory,
            filename,
            not_found_code="RECEIPT_MISSING",
            invalid_code="RECEIPT_INVALID",
        )
    except ReleasePauseError as exc:
        if exc.code == "RECEIPT_MISSING":
            return None
        return {"_invalid": exc.reason}


def pause_status(
    *,
    pause_id: str | None = None,
    tasks_dir: Path | None = None,
) -> dict[str, Any]:
    """Report who has handed off, pushed head verification, and resume eligibility for one pause."""
    root = _resolve_tasks_dir(tasks_dir)
    resolved_id = _resolve_pause_id(root, pause_id)
    pause_record = _load_pause_record(root, resolved_id)
    pause_dir = _pause_store_root(root) / resolved_id
    handoffs_dir = pause_dir / "handoffs"
    resumes_dir = pause_dir / "resumes"

    tasks_out: list[dict[str, Any]] = []
    counts = {
        "targeted": 0,
        "active": 0,
        "settled": 0,
        "handed_off": 0,
        "not_handed_off": 0,
        "resumed": 0,
        "resume_eligible": 0,
    }

    for tid in sorted(pause_record["targets"]):
        target = pause_record["targets"][tid]
        counts["targeted"] += 1
        expected_nonce = str(target.get("run_nonce") or "")
        task_rec = _load_task_record(root, tid)
        handoff = _read_optional_receipt(handoffs_dir, f"{tid}.json")
        resumed = _read_optional_receipt(resumes_dir, f"{tid}.json")
        if resumed is not None and "_invalid" in resumed:
            resumed = None

        task_status = str(task_rec.get("status")) if isinstance(task_rec, dict) and task_rec.get("status") else "unknown"
        nonce_matches = (
            isinstance(task_rec, dict)
            and (not expected_nonce or str(task_rec.get("run_nonce") or "") == expected_nonce)
        )
        if task_status in ACTIVE_STATUSES and nonce_matches:
            counts["active"] += 1
        elif task_status in TERMINAL_STATUSES and nonce_matches:
            counts["settled"] += 1

        pushed_head = (
            task_rec.get("remote_head_sha")
            if isinstance(task_rec, dict)
            and nonce_matches
            and task_rec.get("push_state") == "pushed"
            and isinstance(task_rec.get("remote_head_sha"), str)
            else None
        )
        worker_head = (
            task_rec.get("head_sha")
            if isinstance(task_rec, dict) and nonce_matches and isinstance(task_rec.get("head_sha"), str)
            else None
        )

        handoff_valid = (
            isinstance(handoff, dict)
            and "_invalid" not in handoff
            and handoff.get("pause_id") == resolved_id
            and handoff.get("task_id") == tid
            and (not expected_nonce or str(handoff.get("run_nonce") or "") == expected_nonce)
            and isinstance(handoff.get("head_sha"), str)
            and bool(_SHA40_RE.fullmatch(handoff["head_sha"]))
            and isinstance(handoff.get("pr"), int)
            and not isinstance(handoff.get("pr"), bool)
            and handoff["pr"] >= 1
            and isinstance(handoff.get("branch"), str)
            and bool(handoff["branch"])
            and isinstance(handoff.get("handoff_path"), str)
            and bool(handoff["handoff_path"])
            and isinstance(handoff.get("handoff_sha256"), str)
            and bool(_SHA256_RE.fullmatch(handoff["handoff_sha256"]))
        )
        handoff_head = handoff["head_sha"] if handoff_valid and handoff is not None else None
        head_matches = bool(
            handoff_head
            and pushed_head
            and handoff_head == pushed_head
            and (worker_head is None or worker_head == handoff_head)
        )

        not_handed_off_reason: str | None = None
        if task_rec is None:
            not_handed_off_reason = "task_record_missing"
        elif not nonce_matches:
            not_handed_off_reason = "run_nonce_mismatch"
        elif task_status in ACTIVE_STATUSES:
            not_handed_off_reason = "task_still_running"
        elif task_status not in TERMINAL_STATUSES:
            not_handed_off_reason = f"task_status_unknown:{task_status}"
        elif handoff is None:
            not_handed_off_reason = "handoff_missing"
        elif not handoff_valid:
            not_handed_off_reason = "handoff_invalid"
        elif pushed_head is None:
            not_handed_off_reason = "not_pushed"
        elif not head_matches:
            not_handed_off_reason = "head_mismatch"

        handed_off = not_handed_off_reason is None
        already_resumed = resumed is not None
        resume_eligible = handed_off and not already_resumed
        if handed_off:
            counts["handed_off"] += 1
        else:
            counts["not_handed_off"] += 1
        if already_resumed:
            counts["resumed"] += 1
        if resume_eligible:
            counts["resume_eligible"] += 1

        tasks_out.append(
            {
                "task_id": tid,
                "run_nonce": expected_nonce,
                "repo": target.get("repo"),
                "repository": target.get("repository"),
                "task_status": task_status,
                "branch": (handoff["branch"] if handoff_valid and handoff is not None else target.get("branch")),
                "pr": (handoff["pr"] if handoff_valid and handoff is not None else None),
                "pr_url": (handoff.get("pr_url") if handoff_valid and handoff is not None else None),
                "worker_head": worker_head,
                "pushed_head": pushed_head,
                "handoff_head": handoff_head,
                "head_matches_handoff": head_matches,
                "handoff_recorded": handoff_valid,
                "handoff_path": (handoff.get("handoff_path") if handoff_valid and handoff is not None else None),
                "handoff_sha256": (handoff.get("handoff_sha256") if handoff_valid and handoff is not None else None),
                "handoff_recorded_at": (handoff.get("recorded_at") if handoff_valid and handoff is not None else None),
                "handed_off": handed_off,
                "not_handed_off_reason": not_handed_off_reason,
                "resume_eligible": resume_eligible,
                "resumed": resumed,
            }
        )

    return {
        "ok": True,
        "pause_id": resolved_id,
        "state": pause_record.get("state"),
        "owner_go_ref": pause_record.get("owner_go_ref"),
        "reason": pause_record.get("reason"),
        "created_at": pause_record.get("created_at"),
        "all_settled": counts["active"] == 0,
        "counts": counts,
        "tasks": tasks_out,
    }


def _default_dispatch_runner(argv: list[str]) -> tuple[int, str, str]:
    completed = subprocess.run(argv, capture_output=True, text=True, check=False, timeout=120)
    return completed.returncode, completed.stdout, completed.stderr


def _takeover_task_id(source_task_id: str) -> str:
    prefix = "takeover-"
    suffix = "-" + secrets.token_hex(3)
    max_stem = 56 - len(prefix) - len(suffix)
    stem = source_task_id[:max_stem].rstrip("._-") or "task"
    return f"{prefix}{stem}{suffix}"


def _build_takeover_brief(
    *,
    pause_id: str,
    target: Mapping[str, Any],
    entry: Mapping[str, Any],
) -> str:
    pr = entry["pr"]
    branch = entry["branch"]
    head_sha = entry["pushed_head"]
    repo = entry.get("repository") or entry.get("repo") or "unknown"
    owned_paths = list(target.get("owned_paths") or [])
    owned_line = ", ".join(owned_paths) if owned_paths else "(inherit from predecessor PR)"
    return (
        f"# Release-pause takeover: PR #{pr} ({entry['task_id']})\n\n"
        f"Run the `takeover` skill (`takeover #{pr} then full-send`) to finish the work paused by "
        f"release pause `{pause_id}`.\n\n"
        "## Predecessor hand-off\n"
        f"- Predecessor task: `{entry['task_id']}` (run_nonce `{entry['run_nonce']}`)\n"
        f"- Repository: `{repo}`\n"
        f"- Draft PR: `#{pr}`\n"
        f"- Branch (continue in place): `{branch}`\n"
        f"- Verified pushed head at pause: `{head_sha}`\n"
        f"- Hand-off record path: `{entry['handoff_path']}`\n"
        f"- Hand-off record sha256: `{entry['handoff_sha256']}`\n"
        f"- Owned paths: {owned_line}\n\n"
        "## Instructions\n"
        "1. Read the predecessor draft PR, the hand-off record above (verify its sha256), and confirm "
        f"`origin/{branch}` is at `{head_sha}`.\n"
        "2. Continue in place on the same branch (`--branch`) and preserve original contributor credit.\n"
        f"3. When entering `full-send` step 4, mark draft PR `#{pr}` ready via "
        f"`\"$PY\" -m lu_machinery.publish pr-ready --number {pr}` (remove any `hold` label if present) "
        "so PR CI and `review-loop` run on the pushed head.\n"
        "4. Complete `full-send` through review, green CI, landing, and clean exit.\n"
    )


def resume_pause(
    *,
    pause_id: str | None = None,
    task_ids: Sequence[str] | None = None,
    agent: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    initiator: str | None = None,
    dry_run: bool = False,
    tasks_dir: Path | None = None,
    python_executable: str | None = None,
    environ: Mapping[str, str] | None = None,
    dispatch_runner: DispatchRunner | None = None,
) -> dict[str, Any]:
    """Dispatch one ``takeover`` worker per verified handed-off task; refuse tasks that did not hand off."""
    env = os.environ if environ is None else environ
    _require_cto_caller(env, initiator)
    root = _resolve_tasks_dir(tasks_dir)
    status = pause_status(pause_id=pause_id, tasks_dir=root)
    resolved_id = status["pause_id"]
    pause_record = _load_pause_record(root, resolved_id)
    by_id = {entry["task_id"]: entry for entry in status["tasks"]}

    explicit_ids: list[str] | None = None
    if task_ids:
        explicit_ids = []
        for raw_tid in task_ids:
            tid = _validate_slug(raw_tid, field="task_id", code="TASK_ID_INVALID")
            if tid not in by_id:
                raise ReleasePauseError("TASK_NOT_IN_PAUSE", f"task {tid!r} is not part of pause {resolved_id!r}")
            explicit_ids.append(tid)
        for tid in explicit_ids:
            entry = by_id[tid]
            if not entry["handed_off"]:
                raise ReleasePauseError(
                    "HANDOFF_INCOMPLETE",
                    f"refusing takeover for {tid!r}: did not hand off ({entry['not_handed_off_reason']})",
                    details={"task_id": tid, "not_handed_off_reason": entry["not_handed_off_reason"]},
                )
            if entry["resumed"] is not None:
                raise ReleasePauseError(
                    "ALREADY_RESUMED",
                    f"task {tid!r} was already resumed by {entry['resumed'].get('takeover_task_id')!r}",
                )

    candidates = [by_id[tid] for tid in explicit_ids] if explicit_ids is not None else status["tasks"]
    runner = dispatch_runner or _default_dispatch_runner
    py_exe = python_executable or str(project_interpreter())
    resumes_dir = _pause_store_root(root) / resolved_id / "resumes"

    dispatched: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []

    for entry in candidates:
        tid = entry["task_id"]
        if not entry["handed_off"]:
            skipped.append({"task_id": tid, "reason": entry["not_handed_off_reason"]})
            continue
        if entry["resumed"] is not None:
            skipped.append(
                {
                    "task_id": tid,
                    "reason": "already_resumed",
                    "takeover_task_id": entry["resumed"].get("takeover_task_id"),
                }
            )
            continue

        target = pause_record["targets"][tid]
        use_agent = agent or target.get("agent")
        use_model = model or target.get("model")
        use_effort = effort or target.get("effort") or "high"
        use_repo = target.get("repo")
        if not all(isinstance(v, str) and v.strip() for v in (use_agent, use_model, use_repo)):
            failed.append({"task_id": tid, "error": "missing_dispatch_metadata (agent, model, or repo)"})
            continue

        takeover_id = _takeover_task_id(tid)
        brief_text = _build_takeover_brief(pause_id=resolved_id, target=target, entry=entry)
        prompt_path = resumes_dir / f"{tid}.prompt.md"
        if not dry_run:
            _ensure_safe_dir(resumes_dir, anchor=root)
            dir_fd = _open_owned_dir(resumes_dir)
            try:
                tmp_name = f".{tid}.prompt.tmp.{os.getpid()}.{secrets.token_hex(4)}"
                fd = safe_open_below(dir_fd, tmp_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(fd, "wb") as handle:
                    handle.write(brief_text.encode("utf-8"))
                    handle.flush()
                    os.fsync(handle.fileno())
                os.replace(tmp_name, prompt_path.name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
            finally:
                os.close(dir_fd)

        argv = [
            py_exe,
            "-m",
            "lu_machinery.dispatch",
            "dispatch",
            "--agent",
            str(use_agent),
            "--model",
            str(use_model),
            "--effort",
            str(use_effort),
            "--mode",
            "workspace-write",
            "--worktree",
            "--repo",
            str(use_repo),
            "--branch",
            str(entry["branch"]),
            "--task-id",
            takeover_id,
            "--prompt-file",
            str(prompt_path),
            "--initiator",
            CTO_SENDER,
        ]
        for owned in target.get("owned_paths") or []:
            if isinstance(owned, str) and owned:
                argv.extend(["--owned-path", owned])

        if dry_run:
            dispatched.append(
                {
                    "source_task_id": tid,
                    "takeover_task_id": takeover_id,
                    "pr": entry["pr"],
                    "branch": entry["branch"],
                    "head_sha": entry["pushed_head"],
                    "dry_run": True,
                    "argv": argv,
                }
            )
            continue

        rc, stdout, stderr = runner(argv)
        lines = [line.strip() for line in stdout.splitlines() if line.strip()]
        if rc != 0 or len(lines) < 2:
            failed.append(
                {
                    "task_id": tid,
                    "takeover_task_id": takeover_id,
                    "returncode": rc,
                    "stderr": stderr.strip()[:400],
                }
            )
            continue
        actual_task_id, run_nonce = lines[0], lines[1]
        resume_receipt = {
            "schema_version": SCHEMA_VERSION,
            "pause_id": resolved_id,
            "source_task_id": tid,
            "source_run_nonce": entry["run_nonce"],
            "source_pr": entry["pr"],
            "source_branch": entry["branch"],
            "source_head_sha": entry["pushed_head"],
            "takeover_task_id": actual_task_id,
            "takeover_run_nonce": run_nonce,
            "prompt_file": str(prompt_path),
            "resumed_at": _utc_now(),
        }
        _write_json_atomic(resumes_dir, f"{tid}.json", resume_receipt, anchor=root)
        dispatched.append(resume_receipt)

    result = {
        "ok": len(failed) == 0,
        "pause_id": resolved_id,
        "dry_run": dry_run,
        "dispatched": dispatched,
        "skipped": skipped,
        "failed": failed,
    }
    if failed:
        raise ReleasePauseError(
            "RESUME_DISPATCH_FAILED",
            f"failed to dispatch {len(failed)} takeover(s)",
            details=result,
        )
    return result


def close_pause(
    *,
    pause_id: str | None = None,
    initiator: str | None = None,
    tasks_dir: Path | None = None,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Mark an active release-pause record closed after install and resume."""
    env = os.environ if environ is None else environ
    _require_cto_caller(env, initiator)
    root = _resolve_tasks_dir(tasks_dir)
    resolved_id = _resolve_pause_id(root, pause_id)
    record = _load_pause_record(root, resolved_id)
    if record.get("state") == "closed":
        return {"ok": True, "pause_id": resolved_id, "state": "closed", "closed_at": record.get("closed_at")}
    record["state"] = "closed"
    record["closed_at"] = _utc_now()
    _write_json_atomic(_pause_store_root(root) / resolved_id, "pause.json", record, anchor=root)
    return {"ok": True, "pause_id": resolved_id, "state": "closed", "closed_at": record["closed_at"]}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lu_machinery.orchestration.release_pause",
        description=(
            "Pause live write workers for a release install, verify hand-offs, and resume via takeover.\n"
            "Use from the CTO seat for send/status/resume/close, and from workers for verify/record-handoff."
        ),
        epilog=(
            "Examples:\n"
            "  $LU_PYTHON -m lu_machinery.orchestration.release_pause send --confirm-owner-go OWNER-GO-1129\n"
            "  $LU_PYTHON -m lu_machinery.orchestration.release_pause status\n"
            "  $LU_PYTHON -m lu_machinery.orchestration.release_pause resume --pause-id rp-20261129T234500Z-a1b2c3\n"
            "Outputs: JSON report on stdout; pause, hand-off, and resume receipts under <tasks-dir>/release-pauses/<pause-id>/.\n"
            "Exit codes: 0 on success, 2 on fail-closed refusal, 1 on unexpected error.\n"
            "Related: machinery #1707; agents_extensions/shared/skills/full-send/references/delivery.md#release-pause."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    subs = parser.add_subparsers(dest="command", required=True)

    p_send = subs.add_parser(
        "send",
        help="Record an active release pause and publish RELEASE-PAUSE to live write workers",
        description=(
            "Record an authoritative pause in the task store and publish RELEASE-PAUSE to live write tasks.\n"
            "Use from the CTO seat only after recording an owner GO reference (off by default)."
        ),
        epilog=(
            "Examples:\n"
            "  $LU_PYTHON -m lu_machinery.orchestration.release_pause send --confirm-owner-go OWNER-GO-1129\n"
            "Outputs: pause.json under <tasks-dir>/release-pauses/<pause-id>/ and Fleet Comms deliveries.\n"
            "Exit codes: 0 when all deliveries succeed, 2 on refusal (missing owner GO or non-CTO caller).\n"
            "Related: status, verify, resume."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_send.add_argument(
        "--confirm-owner-go",
        default=None,
        help="Required owner GO reference authorizing the release pause (default: none; refused when omitted, e.g. OWNER-GO-1129)",
    )
    p_send.add_argument(
        "--reason",
        default=DEFAULT_REASON,
        help=f"Short release reason included in the pause message (default: {DEFAULT_REASON!r}, e.g. 'install 0.1.88')",
    )
    p_send.add_argument(
        "--pause-id",
        default=None,
        help="Optional explicit pause ID slug (default: auto-generated rp-<utc>-<hex>, e.g. rp-20261129-01)",
    )
    p_send.add_argument(
        "--task-id",
        action="append",
        default=[],
        help="Optional repeatable task ID filter; omit to target every live write task (default: all live write tasks)",
    )
    p_send.add_argument(
        "--channel",
        default=DEFAULT_CHANNEL,
        help=f"Fleet Comms channel for RELEASE-PAUSE messages (default: {DEFAULT_CHANNEL!r})",
    )
    p_send.add_argument(
        "--initiator",
        default=None,
        help="Optional explicit CTO initiator seat when SESSION_SEAT is unset (default: none, e.g. claude-cto)",
    )
    p_send.add_argument(
        "--tasks-dir",
        type=Path,
        default=None,
        help="Task store directory override (default: configured LU_TASKS_DIR / batch_state/tasks)",
    )
    p_send.add_argument(
        "--fleet-root",
        type=Path,
        default=None,
        help="Fleet Comms authority root override (default: configured FLEET_COMMS_ROOT)",
    )

    p_verify = subs.add_parser(
        "verify",
        help="Verify a received RELEASE-PAUSE message against sender==claude-cto and the task-store pause record",
        description=(
            "Fail-closed worker verification of a received RELEASE-PAUSE delivery.\n"
            "Use before stopping work on a Fleet Comms message starting with RELEASE-PAUSE."
        ),
        epilog=(
            "Examples:\n"
            "  $LU_PYTHON -m lu_machinery.orchestration.release_pause verify --pause-id rp-1 --token <hex> "
            "--task-id worker-1 --sender claude-cto\n"
            "Outputs: JSON verification receipt on stdout.\n"
            "Exit codes: 0 when authentic and active for this task, 2 on any mismatch or non-CTO sender.\n"
            "Related: send, record-handoff."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_verify.add_argument("--pause-id", required=True, help="Pause ID from the RELEASE-PAUSE header (e.g. rp-20261129-a1b2c3)")
    p_verify.add_argument("--token", required=True, help="Hex verification token from the RELEASE-PAUSE header")
    p_verify.add_argument("--task-id", required=True, help="This worker's dispatch task ID ($LEARN_UKRAINIAN_DISPATCH_TASK_ID)")
    p_verify.add_argument("--sender", required=True, help="Observed Fleet Comms delivery.sender (must be exact 'claude-cto')")
    p_verify.add_argument("--run-nonce", default=None, help="Optional current task run nonce (default: read from task record)")
    p_verify.add_argument(
        "--message-body-file",
        type=Path,
        default=None,
        help="Optional file holding the received Fleet message body to cross-check header fields (default: none)",
    )
    p_verify.add_argument("--tasks-dir", type=Path, default=None, help="Task store directory override (default: configured LU_TASKS_DIR)")

    p_record = subs.add_parser(
        "record-handoff",
        help="Record a worker's verified pushed head, draft PR, and hand-off digest for a pause",
        description=(
            "Durably record a worker's hand-off receipt after pushing its branch and opening/updating its draft PR.\n"
            "Use after verify succeeds and before acking the RELEASE-PAUSE delivery and exiting."
        ),
        epilog=(
            "Examples:\n"
            "  $LU_PYTHON -m lu_machinery.orchestration.release_pause record-handoff --pause-id rp-1 --token <hex> "
            "--task-id worker-1 --branch agy/worker-1 --head <40-hex> --pr 1710 "
            "--handoff-path /path/handoff.md --handoff-sha256 <64-hex>\n"
            "Outputs: handoffs/<task-id>.json under the pause directory and JSON receipt on stdout.\n"
            "Exit codes: 0 when recorded, 2 on verification or digest mismatch.\n"
            "Related: verify, status."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_record.add_argument("--pause-id", required=True, help="Verified pause ID (e.g. rp-20261129-a1b2c3)")
    p_record.add_argument("--token", required=True, help="Verified pause hex token")
    p_record.add_argument("--task-id", required=True, help="This worker's dispatch task ID")
    p_record.add_argument("--branch", required=True, help="Pushed branch name (e.g. agy/cto-1234-task)")
    p_record.add_argument("--head", required=True, help="Exact pushed 40-char lowercase Git commit SHA")
    p_record.add_argument("--pr", required=True, type=int, help="Open draft PR number (positive integer, e.g. 1710)")
    p_record.add_argument("--handoff-path", required=True, type=Path, help="Path to the written hand-off markdown file")
    p_record.add_argument("--handoff-sha256", required=True, help="Expected 64-char hex SHA-256 of --handoff-path")
    p_record.add_argument("--repo", default=None, help="Optional repository slug override (default: inherited from task record)")
    p_record.add_argument("--pr-url", default=None, help="Optional PR URL (default: none)")
    p_record.add_argument("--run-nonce", default=None, help="Optional run nonce override (default: read from task record)")
    p_record.add_argument("--tasks-dir", type=Path, default=None, help="Task store directory override (default: configured LU_TASKS_DIR)")

    p_status = subs.add_parser(
        "status",
        help="List targeted workers, hand-off receipts, draft PRs, and pushed-head verification",
        description=(
            "Inspect which targeted workers have handed off and whether every pushed head matches.\n"
            "Use before installing a release and before running resume."
        ),
        epilog=(
            "Examples:\n"
            "  $LU_PYTHON -m lu_machinery.orchestration.release_pause status\n"
            "  $LU_PYTHON -m lu_machinery.orchestration.release_pause status --pause-id rp-20261129-a1b2c3\n"
            "Outputs: JSON status summary on stdout.\n"
            "Exit codes: 0 on success, 2 when no pause record exists.\n"
            "Related: send, resume."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_status.add_argument("--pause-id", default=None, help="Pause ID to inspect (default: newest pause in task store)")
    p_status.add_argument("--tasks-dir", type=Path, default=None, help="Task store directory override (default: configured LU_TASKS_DIR)")

    p_resume = subs.add_parser(
        "resume",
        help="Dispatch one takeover worker per verified handed-off draft PR",
        description=(
            "Dispatch one takeover worker (using the takeover skill) for each verified handed-off task.\n"
            "Use after the release install completes; tasks that did not hand off are never resumed."
        ),
        epilog=(
            "Examples:\n"
            "  $LU_PYTHON -m lu_machinery.orchestration.release_pause resume --pause-id rp-20261129-a1b2c3\n"
            "  $LU_PYTHON -m lu_machinery.orchestration.release_pause resume --dry-run\n"
            "Outputs: takeover brief and resume receipt under <tasks-dir>/release-pauses/<pause-id>/resumes/ and JSON on stdout.\n"
            "Exit codes: 0 when all eligible takeovers dispatch, 2 on refusal.\n"
            "Related: status, close."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_resume.add_argument("--pause-id", default=None, help="Pause ID to resume (default: newest pause in task store)")
    p_resume.add_argument(
        "--task-id",
        action="append",
        default=[],
        help="Optional repeatable predecessor task ID to resume; fails closed if that task did not hand off (default: all eligible)",
    )
    p_resume.add_argument("--agent", default=None, help="Optional agent override for takeovers (default: predecessor agent)")
    p_resume.add_argument("--model", default=None, help="Optional model override for takeovers (default: predecessor model)")
    p_resume.add_argument("--effort", default=None, help="Optional effort override for takeovers (default: predecessor effort)")
    p_resume.add_argument("--initiator", default=None, help="Optional CTO initiator seat when SESSION_SEAT is unset (default: none)")
    p_resume.add_argument("--dry-run", action="store_true", help="Print planned takeover dispatches without launching (default: off)")
    p_resume.add_argument("--tasks-dir", type=Path, default=None, help="Task store directory override (default: configured LU_TASKS_DIR)")
    p_resume.add_argument("--python", default=None, help="Optional interpreter path for invoking lu_machinery.dispatch (default: bound runtime)")

    p_close = subs.add_parser(
        "close",
        help="Mark an active release pause closed after the install and resume",
        description=(
            "Transition a release pause record from active to closed.\n"
            "Use from the CTO seat once the install window is over."
        ),
        epilog=(
            "Examples:\n"
            "  $LU_PYTHON -m lu_machinery.orchestration.release_pause close --pause-id rp-20261129-a1b2c3\n"
            "Outputs: updated pause.json with state='closed' and JSON on stdout.\n"
            "Exit codes: 0 on success, 2 on refusal.\n"
            "Related: send, status, resume."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_close.add_argument("--pause-id", default=None, help="Pause ID to close (default: newest pause in task store)")
    p_close.add_argument("--initiator", default=None, help="Optional CTO initiator seat when SESSION_SEAT is unset (default: none)")
    p_close.add_argument("--tasks-dir", type=Path, default=None, help="Task store directory override (default: configured LU_TASKS_DIR)")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "send":
            payload = send_pause(
                confirm_owner_go=args.confirm_owner_go,
                reason=args.reason,
                pause_id=args.pause_id,
                task_ids=args.task_id or None,
                channel=args.channel,
                initiator=args.initiator,
                tasks_dir=args.tasks_dir,
                fleet_root=args.fleet_root,
            )
        elif args.command == "verify":
            body_text = _read_bounded_text(args.message_body_file) if args.message_body_file is not None else None
            payload = verify_pause(
                pause_id=args.pause_id,
                token=args.token,
                task_id=args.task_id,
                sender=args.sender,
                run_nonce=args.run_nonce,
                message_body=body_text,
                tasks_dir=args.tasks_dir,
            )
        elif args.command == "record-handoff":
            payload = record_handoff(
                pause_id=args.pause_id,
                token=args.token,
                task_id=args.task_id,
                branch=args.branch,
                head_sha=args.head,
                pr_number=args.pr,
                handoff_path=args.handoff_path,
                handoff_sha256=args.handoff_sha256,
                repo=args.repo,
                pr_url=args.pr_url,
                run_nonce=args.run_nonce,
                tasks_dir=args.tasks_dir,
            )
        elif args.command == "status":
            payload = pause_status(pause_id=args.pause_id, tasks_dir=args.tasks_dir)
        elif args.command == "resume":
            payload = resume_pause(
                pause_id=args.pause_id,
                task_ids=args.task_id or None,
                agent=args.agent,
                model=args.model,
                effort=args.effort,
                initiator=args.initiator,
                dry_run=args.dry_run,
                tasks_dir=args.tasks_dir,
                python_executable=args.python,
            )
        elif args.command == "close":
            payload = close_pause(
                pause_id=args.pause_id,
                initiator=args.initiator,
                tasks_dir=args.tasks_dir,
            )
        else:
            raise ReleasePauseError("UNKNOWN_COMMAND", f"unsupported subcommand {args.command!r}")
    except ReleasePauseError as exc:
        sys.stdout.write(json.dumps(exc.to_payload(), indent=2, sort_keys=True) + "\n")
        return _EXIT_REFUSED
    except Exception as exc:
        sys.stderr.write(f"release_pause error: {type(exc).__name__}: {exc}\n")
        return _EXIT_ERROR

    sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    return _EXIT_OK


if __name__ == "__main__":
    raise SystemExit(main())
