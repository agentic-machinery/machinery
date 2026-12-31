"""Coordinate release-install worker pause, hand-off verification, and takeover resume.

When a release must be installed, the CTO runs ``send`` (requiring ``--confirm-owner-go``) to
record an authoritative pause in the task store (stamping ``settle_by = send time + settle_seconds``,
controlled by ``--settle-seconds`` / ``LU_RELEASE_PAUSE_SETTLE_SECONDS``, default 900 s) and publish
``RELEASE-PAUSE`` on Fleet Comms to every live write worker. Because Fleet Comms ``AuthorityService``
records caller-supplied ``sender`` without cryptographic caller authentication and write workers run
outside the write boundary, workers must verify both ``sender == "claude-cto"`` and the task-store
pause record (``pause_id``, ``token``, ``owner_go_ref``, active state, target membership, and exact
nonempty ``run_nonce``) via ``verify`` before stopping work. After the install, ``status`` reports
``settle_by``, each target's positive settlement evidence, hand-off digest, and pushed-head match, and
``resume`` verifies the live PR and exact head, reserves a durable takeover identity under lock, and
dispatches one ``takeover`` worker per verified hand-off. A same-agent takeover carries
that worker's own Claude or Codex account. A cross-agent ``--agent`` override carries no
account flag. The dispatcher child starts without the caller's ambient account. Resume
refuses any task that did not hand off.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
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
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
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
from lu_machinery.dispatcher.types import StartRefusal
from lu_machinery.fleet_comms.authority import AuthorityService, AuthorityServiceError
from lu_machinery.fleet_comms.paths import default_plane_root
from lu_machinery.orchestration.dispatch_admission import (
    AdmissionLockTimeout,
    admission_lock,
    classify_never_started_refusal,
)
from lu_machinery.orchestration.task_record_store import (
    ARCHIVE_DIR_NAME,
    iter_task_records,
    parse_task_record,
)

SCHEMA_VERSION = 1
CTO_SENDER = cto_safe_mode.CTO_SEAT
DEFAULT_CHANNEL = "cto"
DEFAULT_REASON = "release install"
# Hand-off window default (seconds), matching the full-send release-pause rule
# ("within 15 minutes", agents_extensions/shared/skills/full-send/references/delivery.md#release-pause).
DEFAULT_SETTLE_SECONDS = 900
ENV_SETTLE_SECONDS = "LU_RELEASE_PAUSE_SETTLE_SECONDS"
_DRY_RUN_TOKEN = "0" * 32
PAUSE_DIR_NAME = "release-pauses"
PAUSE_PREFIX = "RELEASE-PAUSE"
VALID_TERMINALS = frozenset({"merge", "ready"})
VALID_PR_STATES = frozenset({"draft", "ready_held"})
_KNOWN_START_REFUSALS = frozenset(item.value for item in StartRefusal)
# Variables that select a Claude or Codex account, or that make a labelled
# account refuse as an ambient conflict. The takeover dispatcher is a child of
# whoever runs resume, so it must not inherit them: the argv's account flag is
# the only account. Names match attempt_boundary's ambient auth set plus
# CLAUDE_CONFIG_DIR, and codex_accounts' auth set plus CODEX_HOME.
_AMBIENT_ACCOUNT_ENV = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "CLAUDE_API_KEY",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CONFIG_DIR",
        "OPENAI_API_KEY",
        "CODEX_API_KEY",
        "CODEX_ACCESS_TOKEN",
        "CODEX_HOME",
    }
)
_ACCOUNT_FIELD_BY_AGENT = {"claude": "claude_account", "codex": "codex_account"}
AUTHENTICATION_NOTE = (
    "Fleet Comms authority records caller-supplied sender without cryptographic caller "
    "authentication; workers must require sender=='claude-cto' and verify pause_id+token "
    "against the task-store pause record."
)

_MAX_RECORD_BYTES = 2 * 1024 * 1024
# Dispatcher task records carry no size bound here: their writers set none (a settled record holds
# its inventory receipt and one grant-use row per delivered path), and dispatcher.store.read reads
# them whole. A record whose status cannot be parsed still fails the scan closed.
_TASK_RECORD_MAX_BYTES: int | None = None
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
PRInspector = Callable[[str, int], dict[str, Any]]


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


def _validate_slug(value: Any, *, field: str, code: str) -> str:
    if not isinstance(value, str) or not _SLUG_RE.fullmatch(value) or ".." in value:
        raise ReleasePauseError(code, f"{field} must match {_SLUG_RE.pattern} without '..'")
    return value


def _validate_single_line(value: Any, *, field: str, code: str, max_len: int = 200) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ReleasePauseError(code, f"{field} must be a non-blank string")
    cleaned = value.strip()
    if len(cleaned) > max_len or _has_forbidden_chars(cleaned):
        raise ReleasePauseError(code, f"{field} must be single-line printable text <= {max_len} chars")
    return cleaned


def _validate_nonempty_nonce(value: Any, *, field: str = "run_nonce", code: str = "RUN_NONCE_INVALID") -> str:
    if not isinstance(value, str) or not value.strip() or _has_forbidden_chars(value) or len(value) > 128:
        raise ReleasePauseError(code, f"{field} must be a non-empty printable string")
    return value


def _validate_string_list(value: Any, *, field: str, code: str) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list) or any(not isinstance(item, str) or not item or _has_forbidden_chars(item) for item in value):
        raise ReleasePauseError(code, f"{field} must be a list of non-empty printable strings")
    return list(value)


def _validate_token(value: Any) -> str:
    if not isinstance(value, str) or not _TOKEN_RE.fullmatch(value):
        raise ReleasePauseError("PAUSE_TOKEN_INVALID", "token must be a lowercase hex string (32-128 chars)")
    return value


def _validate_sha40(value: Any, *, field: str = "head") -> str:
    if not isinstance(value, str) or not _SHA40_RE.fullmatch(value):
        raise ReleasePauseError("INVALID_HEAD_SHA", f"{field} must be a 40-character lowercase hex SHA")
    return value


def _validate_sha256(value: Any, *, field: str = "handoff_sha256") -> str:
    if not isinstance(value, str) or not _SHA256_RE.fullmatch(value):
        raise ReleasePauseError("INVALID_HANDOFF_SHA256", f"{field} must be a 64-character lowercase hex SHA-256")
    return value


def _validate_pr(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ReleasePauseError("INVALID_PR_NUMBER", "pr must be a positive integer")
    return value


def _validate_settle_seconds(value: Any, *, source: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ReleasePauseError(
            "INVALID_SETTLE_SECONDS",
            f"{source} must be a positive integer number of seconds",
        )
    return value


def _resolve_settle_seconds(settle_seconds: int | None, environ: Mapping[str, str]) -> int:
    if settle_seconds is not None:
        return _validate_settle_seconds(settle_seconds, source="settle_seconds")
    raw = environ.get(ENV_SETTLE_SECONDS)
    if raw is None or not raw.strip():
        return DEFAULT_SETTLE_SECONDS
    cleaned = raw.strip()
    if not cleaned.isascii() or not cleaned.isdigit():
        raise ReleasePauseError(
            "INVALID_SETTLE_SECONDS",
            f"{ENV_SETTLE_SECONDS} must be a positive integer number of seconds",
        )
    return _validate_settle_seconds(int(cleaned), source=ENV_SETTLE_SECONDS)


def _validate_iso_timestamp(value: Any, *, field: str, code: str) -> str:
    if not isinstance(value, str) or not value or _has_forbidden_chars(value) or any(ch.isspace() for ch in value):
        raise ReleasePauseError(code, f"{field} must be a non-empty timezone-aware ISO-8601 timestamp")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ReleasePauseError(code, f"{field} must be a valid timezone-aware ISO-8601 timestamp") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ReleasePauseError(code, f"{field} must include an explicit timezone offset")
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


def _open_owned_dir(path: Path) -> int:
    """Open ``path`` directly without following a leaf symlink and verify directory + UID ownership."""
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


def _open_dir_chain(anchor: Path, *components: str, create: bool = False) -> int:
    """Open each path component relative to ``anchor`` using ``dir_fd`` + ``O_NOFOLLOW`` + UID check.

    Prevents traversing any intermediate symlink below the trusted task-store anchor.
    """
    current_fd = _open_owned_dir(anchor)
    try:
        for part in components:
            if not part or "/" in part or "\\" in part or part in {".", ".."}:
                raise ReleasePauseError("UNSAFE_PAUSE_PATH", f"invalid directory component {part!r}")
            try:
                next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=current_fd)
            except FileNotFoundError:
                if not create:
                    raise
                with contextlib.suppress(FileExistsError):
                    os.mkdir(part, 0o700, dir_fd=current_fd)
                try:
                    next_fd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=current_fd)
                except OSError as exc:
                    raise ReleasePauseError(
                        "UNSAFE_PAUSE_PATH", f"cannot open created component {part!r} ({type(exc).__name__})"
                    ) from None
            except OSError as exc:
                raise ReleasePauseError(
                    "UNSAFE_PAUSE_PATH", f"component {part!r} is unsafe ({type(exc).__name__})"
                ) from None
            info = os.fstat(next_fd)
            if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
                os.close(next_fd)
                raise ReleasePauseError("UNSAFE_PAUSE_PATH", f"component {part!r} is not an owned directory")
            os.close(current_fd)
            current_fd = next_fd
    except BaseException:
        os.close(current_fd)
        raise
    return current_fd


def _read_bounded_bytes_below(
    dir_fd: int, filename: str, *, max_bytes: int | None, not_found_code: str, invalid_code: str
) -> bytes:
    """Read a regular, owner-matching file below ``dir_fd``; ``max_bytes=None`` reads it whole."""
    try:
        fd = safe_open_below(dir_fd, filename, os.O_RDONLY)
    except FileNotFoundError:
        raise ReleasePauseError(not_found_code, f"{filename} does not exist") from None
    except UnsafeEntryError:
        raise ReleasePauseError(invalid_code, f"{filename} is a symlink, non-regular file, or foreign-owned") from None
    except OSError as exc:
        raise ReleasePauseError(invalid_code, f"{filename} could not be opened ({type(exc).__name__})") from None
    with os.fdopen(fd, "rb") as handle:
        raw = handle.read() if max_bytes is None else handle.read(max_bytes + 1)
    if max_bytes is not None and len(raw) > max_bytes:
        raise ReleasePauseError(invalid_code, f"{filename} exceeds {max_bytes} bytes")
    return raw


def _read_json_anchored(
    anchor: Path,
    components: Sequence[str],
    filename: str,
    *,
    not_found_code: str,
    invalid_code: str,
) -> dict[str, Any]:
    try:
        dir_fd = _open_dir_chain(anchor, *components, create=False)
    except FileNotFoundError:
        raise ReleasePauseError(not_found_code, f"missing directory for {filename}") from None
    try:
        raw = _read_bounded_bytes_below(
            dir_fd,
            filename,
            max_bytes=_MAX_RECORD_BYTES,
            not_found_code=not_found_code,
            invalid_code=invalid_code,
        )
    finally:
        os.close(dir_fd)
    try:
        parsed = json_depth.loads(raw.decode("utf-8"), max_depth=_JSON_MAX_DEPTH)
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ReleasePauseError(invalid_code, f"{filename} is not valid bounded JSON") from None
    if not isinstance(parsed, dict):
        raise ReleasePauseError(invalid_code, f"{filename} must be a JSON object")
    return parsed


def _write_bytes_anchored(anchor: Path, components: Sequence[str], filename: str, data: bytes) -> Path:
    dir_fd = _open_dir_chain(anchor, *components, create=True)
    tmp_name = f".{filename}.tmp.{os.getpid()}.{secrets.token_hex(4)}"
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
    return anchor.joinpath(*components, filename)


def _write_json_anchored(anchor: Path, components: Sequence[str], filename: str, payload: Mapping[str, Any]) -> Path:
    data = (json.dumps(payload, indent=2, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")
    return _write_bytes_anchored(anchor, components, filename, data)


@contextlib.contextmanager
def _pause_lock(tasks_dir: Path, pause_id: str, lock_name: str) -> Iterator[None]:
    try:
        dir_fd = _open_dir_chain(tasks_dir, PAUSE_DIR_NAME, pause_id, create=False)
    except FileNotFoundError:
        raise ReleasePauseError("PAUSE_RECORD_NOT_FOUND", f"pause directory does not exist for {pause_id!r}") from None
    try:
        fd = safe_open_below(dir_fd, lock_name, os.O_RDWR | os.O_CREAT, 0o600)
    except (UnsafeEntryError, OSError) as exc:
        os.close(dir_fd)
        raise ReleasePauseError("PAUSE_LOCK_FAILED", f"could not open lock {lock_name} ({type(exc).__name__})") from None
    os.close(dir_fd)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def _resolve_artifact_relpath(tasks_dir: Path, task_id: str, handoff_path: Path) -> tuple[tuple[str, ...], str, Path]:
    """Require ``handoff_path`` to lie strictly inside ``<tasks_dir>/<task_id>.artifacts/``."""
    artifacts_dir_name = f"{task_id}.artifacts"
    artifacts_root = tasks_dir / artifacts_dir_name
    expanded = handoff_path.expanduser()
    if not expanded.is_absolute():
        expanded = artifacts_root / expanded
    # Lexical containment check before opening each component with O_NOFOLLOW.
    try:
        rel = expanded.relative_to(artifacts_root)
    except ValueError:
        try:
            rel = expanded.relative_to(artifacts_root.resolve())
        except (OSError, ValueError):
            raise ReleasePauseError(
                "HANDOFF_OUTSIDE_ARTIFACTS",
                f"handoff_path must live inside {artifacts_dir_name}/",
            ) from None
    parts = rel.parts
    if not parts or any(part in {"", ".", ".."} for part in parts):
        raise ReleasePauseError("HANDOFF_OUTSIDE_ARTIFACTS", f"handoff_path must name a file inside {artifacts_dir_name}/")
    return (artifacts_dir_name, *parts[:-1]), parts[-1], artifacts_root.joinpath(*parts)


def _read_handoff_sha256_anchored(tasks_dir: Path, task_id: str, handoff_path: Path) -> tuple[str, Path]:
    components, filename, canonical_path = _resolve_artifact_relpath(tasks_dir, task_id, handoff_path)
    try:
        dir_fd = _open_dir_chain(tasks_dir, *components, create=False)
    except FileNotFoundError:
        raise ReleasePauseError("HANDOFF_FILE_MISSING", "handoff_path directory does not exist") from None
    try:
        try:
            fd = safe_open_below(dir_fd, filename, os.O_RDONLY)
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
    return hasher.hexdigest(), canonical_path


def _read_bounded_text(path: Path, *, max_bytes: int = _MAX_RECORD_BYTES) -> str:
    resolved = path.expanduser()
    if resolved.is_symlink():
        raise ReleasePauseError("UNSAFE_MESSAGE_FILE", "message_body_file must not be a symlink")
    try:
        dir_fd = _open_owned_dir(resolved.parent)
    except FileNotFoundError:
        raise ReleasePauseError("MESSAGE_FILE_MISSING", "message_body_file parent directory does not exist") from None
    try:
        raw = _read_bounded_bytes_below(
            dir_fd,
            resolved.name,
            max_bytes=max_bytes,
            not_found_code="MESSAGE_FILE_MISSING",
            invalid_code="UNSAFE_MESSAGE_FILE",
        )
    finally:
        os.close(dir_fd)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        raise ReleasePauseError("MESSAGE_FILE_INVALID", "message_body_file is not valid UTF-8") from None


def _load_task_record_strict(tasks_dir: Path, task_id: str) -> tuple[dict[str, Any] | None, str | None]:
    """Read ``task_id``'s hot or archived record with O_NOFOLLOW and a UID check, whatever its size.

    Returns ``(record, error_reason)``. ``(None, None)`` means proven absent.
    """
    filename = f"{task_id}.json"
    for components in ((), (ARCHIVE_DIR_NAME,)):
        try:
            dir_fd = _open_dir_chain(tasks_dir, *components, create=False)
        except FileNotFoundError:
            continue
        except ReleasePauseError as exc:
            return None, exc.code
        try:
            raw = _read_bounded_bytes_below(
                dir_fd,
                filename,
                max_bytes=_TASK_RECORD_MAX_BYTES,
                not_found_code="TASK_RECORD_MISSING",
                invalid_code="TASK_RECORD_UNSAFE",
            )
        except ReleasePauseError as exc:
            if exc.code == "TASK_RECORD_MISSING":
                continue
            return None, exc.code
        finally:
            os.close(dir_fd)
        candidate = tasks_dir.joinpath(*components, filename)
        try:
            record = parse_task_record(candidate, raw)
        except ValueError:
            return None, "task_record_invalid"
        if not isinstance(record, dict) or record.get("task_id") != task_id:
            return None, "task_record_identity_mismatch"
        return record, None
    return None, None


def _discover_live_write_tasks(tasks_dir: Path) -> dict[str, dict[str, Any]]:
    """Return every live workspace-write non-orchestrator task; fail closed on missing or unreadable store."""
    try:
        dir_fd = _open_owned_dir(tasks_dir)
    except FileNotFoundError:
        raise ReleasePauseError("TASKS_DIR_MISSING", f"task store directory does not exist: {tasks_dir}") from None

    scan_errors: list[str] = []

    def on_scan_error(path: Path, exc: OSError) -> None:
        scan_errors.append(f"{path.name}: {type(exc).__name__}")

    live: dict[str, dict[str, Any]] = {}
    try:
        for path in iter_task_records(tasks_dir, include_archive=False, on_error=on_scan_error, report_non_regular=True):
            try:
                raw = _read_bounded_bytes_below(
                    dir_fd,
                    path.name,
                    max_bytes=_TASK_RECORD_MAX_BYTES,
                    not_found_code="TASK_RECORD_VANISHED",
                    invalid_code="TASK_RECORD_UNSAFE",
                )
            except ReleasePauseError as exc:
                if exc.code == "TASK_RECORD_VANISHED":
                    continue
                raise ReleasePauseError(
                    "TASK_STORE_UNREADABLE", f"unsafe task record {path.name}: {exc.reason}"
                ) from None
            try:
                record = parse_task_record(path, raw)
            except ValueError as exc:
                raise ReleasePauseError("TASK_STORE_UNREADABLE", f"malformed task record {path.name}: {exc}") from None
            if record is None:
                continue
            status = record.get("status")
            if not isinstance(status, str):
                raise ReleasePauseError("TASK_RECORD_INVALID", f"task record {path.name} has non-string status")
            if status not in ACTIVE_STATUSES:
                continue
            if record.get("mode") != "workspace-write":
                continue
            if "orchestrator" in record:
                continue
            task_id = _validate_slug(record.get("task_id"), field="task_id", code="TASK_RECORD_INVALID")
            _validate_nonempty_nonce(record.get("run_nonce"), field=f"{task_id}.run_nonce", code="TASK_RECORD_INVALID")
            _validate_string_list(record.get("owned_paths"), field=f"{task_id}.owned_paths", code="TASK_RECORD_INVALID")
            live[task_id] = record
    finally:
        os.close(dir_fd)

    if scan_errors:
        raise ReleasePauseError(
            "TASK_STORE_UNREADABLE",
            f"incomplete task-store scan ({len(scan_errors)} error(s)): {'; '.join(scan_errors[:3])}",
        )
    return live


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
    parsed: dict[str, str] = {"pause_id": pause_id, "token": token, "owner_go": owner_go}
    if "settle_by" in fields:
        parsed["settle_by"] = _validate_iso_timestamp(
            fields["settle_by"], field="settle_by", code="SETTLE_BY_INVALID"
        )
    return parsed


def _format_pause_message(
    *,
    pause_id: str,
    token: str,
    owner_go_ref: str,
    reason: str,
    task_id: str,
    run_nonce: str,
    settle_by: str,
) -> str:
    return (
        f"{PAUSE_PREFIX} pause_id={pause_id} token={token} owner_go={owner_go_ref} settle_by={settle_by}\n"
        f"reason: {reason}\n"
        f"settle_by: {settle_by}\n"
        f"target_task_id: {task_id}\n"
        f"target_run_nonce: {run_nonce}\n"
        "Verify before acting:\n"
        f'"$PY" -m lu_machinery.orchestration.release_pause verify '
        f"--pause-id {pause_id} --token {token} --task-id {task_id} --sender {CTO_SENDER}\n"
        "After verification exits 0: stop new edits/reviews, commit and push HEAD explicitly to your "
        "designated publish branch, open or update a draft PR (or hold an existing ready PR) carrying "
        "your hand-off record, record the hand-off via release_pause record-handoff, notify claude-cto "
        f"on channel cto, ack this delivery, and settle with a clean worktree by {settle_by}.\n"
    )


def _validate_pause_target(tid: Any, raw: Any) -> dict[str, Any]:
    key_tid = _validate_slug(tid, field="targets key", code="PAUSE_RECORD_INVALID")
    if not isinstance(raw, dict):
        raise ReleasePauseError("PAUSE_RECORD_INVALID", f"target {key_tid!r} must be a JSON object")
    if raw.get("task_id") != key_tid:
        raise ReleasePauseError("PAUSE_RECORD_INVALID", f"target {key_tid!r} task_id mismatch")
    _validate_nonempty_nonce(raw.get("run_nonce"), field=f"targets[{key_tid}].run_nonce", code="PAUSE_RECORD_INVALID")
    _validate_string_list(raw.get("owned_paths"), field=f"targets[{key_tid}].owned_paths", code="PAUSE_RECORD_INVALID")
    for opt_str in (
        "repo",
        "repository",
        "branch",
        "agent",
        "model",
        "effort",
        "claude_account",
        "codex_account",
    ):
        val = raw.get(opt_str)
        if val is not None and not isinstance(val, str):
            raise ReleasePauseError("PAUSE_RECORD_INVALID", f"targets[{key_tid}].{opt_str} must be a string or null")
    return raw


def _load_pause_record(tasks_dir: Path, pause_id: str) -> dict[str, Any]:
    validated = _validate_slug(pause_id, field="pause_id", code="PAUSE_ID_INVALID")
    record = _read_json_anchored(
        tasks_dir,
        (PAUSE_DIR_NAME, validated),
        "pause.json",
        not_found_code="PAUSE_RECORD_NOT_FOUND",
        invalid_code="PAUSE_RECORD_INVALID",
    )
    if record.get("schema_version") != SCHEMA_VERSION or record.get("pause_id") != validated:
        raise ReleasePauseError("PAUSE_RECORD_INVALID", "pause.json schema_version or pause_id mismatch")
    if record.get("state") not in {"active", "closed"}:
        raise ReleasePauseError("PAUSE_RECORD_INVALID", "pause.json state must be 'active' or 'closed'")
    if "settle_by" in record and record["settle_by"] is not None:
        _validate_iso_timestamp(record["settle_by"], field="settle_by", code="PAUSE_RECORD_INVALID")
    if "settle_seconds" in record and record["settle_seconds"] is not None:
        raw_seconds = record["settle_seconds"]
        if isinstance(raw_seconds, bool) or not isinstance(raw_seconds, int) or raw_seconds < 1:
            raise ReleasePauseError("PAUSE_RECORD_INVALID", "pause.json settle_seconds must be a positive integer")
    targets = record.get("targets")
    if not isinstance(targets, dict):
        raise ReleasePauseError("PAUSE_RECORD_INVALID", "pause.json targets must be an object")
    for tid, raw_target in targets.items():
        _validate_pause_target(tid, raw_target)
    return record


def _resolve_pause_id(tasks_dir: Path, pause_id: str | None) -> str:
    if pause_id is not None:
        return _validate_slug(pause_id, field="pause_id", code="PAUSE_ID_INVALID")
    try:
        store_fd = _open_dir_chain(tasks_dir, PAUSE_DIR_NAME, create=False)
    except FileNotFoundError:
        raise ReleasePauseError("NO_PAUSE_FOUND", "no release-pause records exist in the task store") from None
    candidates: list[tuple[str, str]] = []
    try:
        names = sorted(os.listdir(store_fd))
    finally:
        os.close(store_fd)
    for name in names:
        if not _SLUG_RE.fullmatch(name):
            continue
        try:
            rec = _load_pause_record(tasks_dir, name)
        except ReleasePauseError:
            continue
        created = rec.get("created_at")
        if isinstance(created, str):
            candidates.append((created, name))
    if not candidates:
        raise ReleasePauseError("NO_PAUSE_FOUND", "no valid release-pause records exist in the task store")
    candidates.sort()
    return candidates[-1][1]


@dataclass(frozen=True)
class TakeoverAdmissionGrant:
    """Verified authorization for one CTO takeover resume during an active release pause."""

    tasks_dir: Path
    pause_id: str
    source_task_id: str
    takeover_task_id: str
    branch: str
    expected_head: str
    prompt_file: str
    prompt_sha256: str


def inspect_active_pauses(tasks_dir: Path | None = None) -> list[dict[str, Any]]:
    """Return every active release-pause record under ``tasks_dir``; fail closed on unsafe or unreadable state."""
    root = _resolve_tasks_dir(tasks_dir)
    try:
        store_fd = _open_dir_chain(root, PAUSE_DIR_NAME, create=False)
    except FileNotFoundError:
        return []
    except ReleasePauseError as exc:
        raise ReleasePauseError("RELEASE_PAUSE_UNREADABLE", exc.reason) from None
    try:
        names = sorted(os.listdir(store_fd))
    except OSError as exc:
        raise ReleasePauseError(
            "RELEASE_PAUSE_UNREADABLE",
            f"cannot list {PAUSE_DIR_NAME} ({type(exc).__name__})",
        ) from None
    finally:
        os.close(store_fd)

    active: list[dict[str, Any]] = []
    for name in names:
        if not _SLUG_RE.fullmatch(name) or ".." in name:
            raise ReleasePauseError(
                "RELEASE_PAUSE_UNREADABLE",
                f"unexpected entry {name!r} inside {PAUSE_DIR_NAME}",
            )
        try:
            rec = _load_pause_record(root, name)
        except ReleasePauseError as exc:
            raise ReleasePauseError(
                "RELEASE_PAUSE_UNREADABLE",
                f"release pause {name!r} is unreadable ({exc.code})",
            ) from None
        if rec.get("state") == "active":
            active.append(rec)
    return active


def _verify_reserved_prompt_file(
    root: Path,
    pause_id: str,
    source_task_id: str,
    supplied_prompt_file: str,
    recorded_prompt_file: Any,
) -> str | None:
    """Verify ``supplied_prompt_file`` names the exact regular prompt file recorded under ``resumes/``."""
    expected_name = f"{source_task_id}.prompt.md"
    expected_path = root / PAUSE_DIR_NAME / pause_id / "resumes" / expected_name
    if not isinstance(recorded_prompt_file, str) or recorded_prompt_file != str(expected_path):
        return None
    supplied = Path(supplied_prompt_file).expanduser()
    try:
        if supplied.is_symlink():
            return None
        if supplied.resolve(strict=True) != expected_path.resolve(strict=True):
            return None
        dir_fd = _open_dir_chain(root, PAUSE_DIR_NAME, pause_id, "resumes", create=False)
    except (OSError, ReleasePauseError):
        return None
    try:
        fd = safe_open_below(dir_fd, expected_name, os.O_RDONLY)
        os.close(fd)
    except (FileNotFoundError, UnsafeEntryError, OSError):
        return None
    finally:
        os.close(dir_fd)
    return str(expected_path)


def _match_reserved_takeover(
    root: Path,
    pause_record: Mapping[str, Any],
    *,
    task_id: str | None,
    branch: str | None,
    expected_head: str | None,
    prompt_file: str | None,
    prompt_sha256: str | None = None,
    repo_key: str | None = None,
    owned_paths: Sequence[str] | None = None,
    check_target_metadata: bool = True,
) -> TakeoverAdmissionGrant | None:
    """Match a dispatch request against a durable ``state=='reserved'`` takeover receipt under an active pause."""
    if (
        not isinstance(task_id, str)
        or not _SLUG_RE.fullmatch(task_id)
        or ".." in task_id
        or not isinstance(branch, str)
        or not branch
        or not isinstance(expected_head, str)
        or not _SHA40_RE.fullmatch(expected_head)
        or not isinstance(prompt_file, str)
        or not prompt_file
        or prompt_file == "-"
        or not isinstance(prompt_sha256, str)
        or not _SHA256_RE.fullmatch(prompt_sha256)
    ):
        return None
    pause_id = str(pause_record["pause_id"])
    targets = pause_record.get("targets")
    if not isinstance(targets, Mapping):
        raise ReleasePauseError("RELEASE_PAUSE_UNREADABLE", f"pause {pause_id!r} targets invalid")
    try:
        resumes_fd = _open_dir_chain(root, PAUSE_DIR_NAME, pause_id, "resumes", create=False)
    except FileNotFoundError:
        return None
    except ReleasePauseError as exc:
        raise ReleasePauseError("RELEASE_PAUSE_UNREADABLE", exc.reason) from None
    try:
        entries = sorted(os.listdir(resumes_fd))
    except OSError as exc:
        raise ReleasePauseError(
            "RELEASE_PAUSE_UNREADABLE",
            f"cannot list resumes for {pause_id!r} ({type(exc).__name__})",
        ) from None
    finally:
        os.close(resumes_fd)

    matches: list[TakeoverAdmissionGrant] = []
    for filename in entries:
        if filename.startswith(".") or not filename.endswith(".json"):
            continue
        try:
            receipt = _read_json_anchored(
                root,
                (PAUSE_DIR_NAME, pause_id, "resumes"),
                filename,
                not_found_code="RECEIPT_MISSING",
                invalid_code="RECEIPT_INVALID",
            )
        except ReleasePauseError as exc:
            if exc.code == "RECEIPT_MISSING":
                continue
            raise ReleasePauseError(
                "RELEASE_PAUSE_UNREADABLE",
                f"resume receipt {filename!r} in {pause_id!r} is unreadable ({exc.code})",
            ) from None
        if (
            receipt.get("schema_version") != SCHEMA_VERSION
            or receipt.get("pause_id") != pause_id
            or receipt.get("state") != "reserved"
            or receipt.get("takeover_task_id") != task_id
            or receipt.get("source_branch") != branch
            or receipt.get("source_head_sha") != expected_head
        ):
            continue
        source_tid = receipt.get("source_task_id")
        if not isinstance(source_tid, str) or filename != f"{source_tid}.json" or source_tid not in targets:
            continue
        target = targets[source_tid]
        if not isinstance(target, Mapping):
            continue
        if check_target_metadata:
            target_repo = target.get("repo")
            if isinstance(target_repo, str) and target_repo and repo_key != target_repo:
                continue
            target_owned = [item for item in (target.get("owned_paths") or []) if isinstance(item, str) and item]
            req_owned = [item for item in (owned_paths or []) if isinstance(item, str) and item]
            if req_owned != target_owned:
                continue
        verified_prompt = _verify_reserved_prompt_file(
            root, pause_id, source_tid, prompt_file, receipt.get("prompt_file")
        )
        if verified_prompt is None:
            continue
        recorded_prompt_sha = receipt.get("prompt_sha256")
        if (
            not isinstance(recorded_prompt_sha, str)
            or not _SHA256_RE.fullmatch(recorded_prompt_sha)
            or not hmac.compare_digest(recorded_prompt_sha, prompt_sha256)
        ):
            continue
        matches.append(
            TakeoverAdmissionGrant(
                tasks_dir=root.resolve(),
                pause_id=pause_id,
                source_task_id=source_tid,
                takeover_task_id=task_id,
                branch=branch,
                expected_head=expected_head,
                prompt_file=verified_prompt,
                prompt_sha256=recorded_prompt_sha,
            )
        )
    if len(matches) > 1:
        raise ReleasePauseError(
            "RELEASE_PAUSE_UNREADABLE",
            f"multiple reserved takeover receipts matched {task_id!r} in pause {pause_id!r}",
        )
    return matches[0] if matches else None


def evaluate_dispatch_admission(
    tasks_dir: Path | None,
    *,
    mode: str,
    orchestrator: bool,
    review: bool,
    task_id: str | None,
    branch: str | None,
    expected_head: str | None,
    prompt_file: str | None,
    prompt_bytes: bytes | None,
    cwd: str | None,
    pinned_head: str | None,
    repo_key: str | None,
    owned_paths: Sequence[str] | None,
    initiator: str | None,
    environ: Mapping[str, str] | None = None,
    parent_task_id: str | None = None,
) -> tuple[TakeoverAdmissionGrant | None, str | None]:
    """Check whether a dispatch may start while a release pause is open.

    Returns ``(grant, refusal_message)``. When no release pause is active, returns ``(None, None)``.
    When a pause is active, only a CTO-initiated ``workspace-write`` takeover resume matching a
    durable ``state=='reserved'`` receipt under the sole active pause is allowed.
    """
    root = _resolve_tasks_dir(tasks_dir)
    try:
        active = inspect_active_pauses(root)
    except ReleasePauseError as exc:
        return None, f"release_pause_unreadable: {exc.reason}"
    if not active:
        return None, None

    pause_ids = ", ".join(str(rec["pause_id"]) for rec in active)
    refused = (
        f"release_pause_active: active release pause {pause_ids} blocks new dispatches "
        "(only a CTO takeover resume matching a reserved hand-off is allowed)"
    )
    env = os.environ if environ is None else environ
    is_cto = (
        not any(marker in env for marker in cto_safe_mode._WORKER_MARKERS)
        and cto_safe_mode.is_cto_caller(env, initiator)
    )
    if (
        len(active) != 1
        or not is_cto
        or parent_task_id is not None
        or mode != "workspace-write"
        or orchestrator
        or review
        or cwd is not None
        or pinned_head is not None
    ):
        return None, refused

    prompt_sha256 = hashlib.sha256(prompt_bytes).hexdigest() if isinstance(prompt_bytes, bytes) else None
    try:
        grant = _match_reserved_takeover(
            root,
            active[0],
            task_id=task_id,
            branch=branch,
            expected_head=expected_head,
            prompt_file=prompt_file,
            prompt_sha256=prompt_sha256,
            repo_key=repo_key,
            owned_paths=owned_paths,
            check_target_metadata=True,
        )
    except ReleasePauseError as exc:
        return None, f"release_pause_unreadable: {exc.reason}"
    if grant is not None:
        return grant, None
    return None, refused


def active_pause_refusal(
    tasks_dir: Path | None = None,
    *,
    takeover_grant: TakeoverAdmissionGrant | None = None,
) -> str | None:
    """Return a typed refusal string when an active or unreadable release pause blocks admission, else ``None``."""
    root = _resolve_tasks_dir(tasks_dir)
    try:
        active = inspect_active_pauses(root)
    except ReleasePauseError as exc:
        return f"release_pause_unreadable: {exc.reason}"
    if not active:
        return None
    if takeover_grant is not None and isinstance(takeover_grant, TakeoverAdmissionGrant):
        try:
            if (
                root.resolve() == takeover_grant.tasks_dir
                and len(active) == 1
                and active[0].get("pause_id") == takeover_grant.pause_id
            ):
                verified = _match_reserved_takeover(
                    root,
                    active[0],
                    task_id=takeover_grant.takeover_task_id,
                    branch=takeover_grant.branch,
                    expected_head=takeover_grant.expected_head,
                    prompt_file=takeover_grant.prompt_file,
                    prompt_sha256=takeover_grant.prompt_sha256,
                    check_target_metadata=False,
                )
                if verified is not None and verified.source_task_id == takeover_grant.source_task_id:
                    return None
        except (OSError, ReleasePauseError) as exc:
            detail = exc.reason if isinstance(exc, ReleasePauseError) else type(exc).__name__
            return f"release_pause_unreadable: {detail}"
    pause_ids = ", ".join(str(rec["pause_id"]) for rec in active)
    return (
        f"release_pause_active: active release pause {pause_ids} blocks new dispatches "
        "(only a CTO takeover resume matching a reserved hand-off is allowed)"
    )


def _takeover_effort() -> str:
    from lu_machinery.review.model_catalog import routing_model

    return routing_model("execution_routing", "release_takeover", "effort")


def _build_pause_targets(
    root: Path,
    *,
    task_ids: Sequence[str] | None,
) -> dict[str, dict[str, Any]]:
    live_write = _discover_live_write_tasks(root)
    if task_ids:
        selected: dict[str, dict[str, Any]] = {}
        seen_ids: set[str] = set()
        for raw_tid in task_ids:
            tid = _validate_slug(raw_tid, field="task_id", code="TASK_ID_INVALID")
            if tid in seen_ids:
                raise ReleasePauseError("DUPLICATE_TARGET", f"duplicate --task-id {tid!r}")
            seen_ids.add(tid)
            if tid not in live_write:
                raise ReleasePauseError(
                    "TARGET_NOT_LIVE_WRITE_TASK",
                    f"task {tid!r} is not a live workspace-write worker in {root}",
                )
            selected[tid] = live_write[tid]
    else:
        selected = live_write

    targets: dict[str, dict[str, Any]] = {}
    for tid in sorted(selected):
        rec = selected[tid]
        branch = rec.get("publish_branch") or rec.get("worktree_branch")
        if branch is not None and not isinstance(branch, str):
            raise ReleasePauseError("TASK_RECORD_INVALID", f"task {tid!r} has non-string branch")
        run_nonce = _validate_nonempty_nonce(rec.get("run_nonce"), field=f"{tid}.run_nonce", code="TASK_RECORD_INVALID")
        owned_paths = _validate_string_list(rec.get("owned_paths"), field=f"{tid}.owned_paths", code="TASK_RECORD_INVALID")
        targets[tid] = {
            "task_id": tid,
            "run_nonce": run_nonce,
            "repo": rec.get("repo") if isinstance(rec.get("repo"), str) else None,
            "repository": rec.get("repository") if isinstance(rec.get("repository"), str) else None,
            "branch": branch,
            "agent": rec.get("agent") if isinstance(rec.get("agent"), str) else None,
            "model": rec.get("model") if isinstance(rec.get("model"), str) else None,
            "effort": rec.get("effort") if isinstance(rec.get("effort"), str) else _takeover_effort(),
            "claude_account": _recorded_account_label(rec.get("claude_account")),
            "codex_account": _recorded_account_label(rec.get("codex_account")),
            "owned_paths": owned_paths,
            "prompt_file": rec.get("prompt_file") if isinstance(rec.get("prompt_file"), str) else None,
            "worktree_path": rec.get("worktree_path") if isinstance(rec.get("worktree_path"), str) else None,
            "started_at": rec.get("started_at") if isinstance(rec.get("started_at"), str) else None,
            "message_id": None,
            "delivery_ids": [],
        }
    return targets


def _check_pause_id_available(root: Path, pause_id: str, *, create_dir: bool) -> None:
    try:
        pause_root_fd = _open_dir_chain(root, PAUSE_DIR_NAME, create=create_dir)
    except FileNotFoundError:
        return
    try:
        try:
            os.lstat(pause_id, dir_fd=pause_root_fd)
        except FileNotFoundError:
            pass
        else:
            raise ReleasePauseError("PAUSE_ALREADY_EXISTS", f"pause_id {pause_id!r} already exists")
    finally:
        os.close(pause_root_fd)


def send_pause(
    *,
    confirm_owner_go: str | None,
    reason: str = DEFAULT_REASON,
    pause_id: str | None = None,
    task_ids: Sequence[str] | None = None,
    channel: str = DEFAULT_CHANNEL,
    settle_seconds: int | None = None,
    dry_run: bool = False,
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
    resolved_settle_seconds = _resolve_settle_seconds(settle_seconds, env)
    root = _resolve_tasks_dir(tasks_dir)

    created_at = _utc_now()
    try:
        sent_at = datetime.fromisoformat(created_at)
        if sent_at.tzinfo is None or sent_at.utcoffset() is None:
            raise ValueError("naive created_at")
        settle_by = (sent_at + timedelta(seconds=resolved_settle_seconds)).isoformat()
    except (ValueError, OverflowError):
        raise ReleasePauseError("INVALID_SETTLE_SECONDS", "settle_seconds exceeds supported timestamp range") from None

    if pause_id is None:
        stamp = sent_at.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
        resolved_pause_id = f"rp-{stamp}-{secrets.token_hex(3)}"
    else:
        resolved_pause_id = _validate_slug(pause_id, field="pause_id", code="PAUSE_ID_INVALID")

    # Verify the task store exists and is owned before taking the admission lock (never auto-create a missing store).
    try:
        root_fd = _open_owned_dir(root)
    except FileNotFoundError:
        raise ReleasePauseError("TASKS_DIR_MISSING", f"task store directory does not exist: {root}") from None
    os.close(root_fd)

    if dry_run:
        targets = _build_pause_targets(root, task_ids=task_ids)
        _check_pause_id_available(root, resolved_pause_id, create_dir=False)
        token = _DRY_RUN_TOKEN
        pause_record: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "pause_id": resolved_pause_id,
            "state": "active",
            "sender": CTO_SENDER,
            "owner_go_ref": owner_go,
            "reason": clean_reason,
            "token": token,
            "created_at": created_at,
            "settle_seconds": resolved_settle_seconds,
            "settle_by": settle_by,
            "channel": clean_channel,
            "targets": targets,
        }
        planned_messages = {
            tid: _format_pause_message(
                pause_id=resolved_pause_id,
                token=token,
                owner_go_ref=owner_go,
                reason=clean_reason,
                task_id=tid,
                run_nonce=str(target["run_nonce"]),
                settle_by=settle_by,
            )
            for tid, target in targets.items()
        }
        return {
            "ok": True,
            "dry_run": True,
            "pause_id": resolved_pause_id,
            "pause_record": str(root / PAUSE_DIR_NAME / resolved_pause_id / "pause.json"),
            "record": pause_record,
            "messages": planned_messages,
            "state": "active",
            "owner_go_ref": owner_go,
            "reason": clean_reason,
            "created_at": created_at,
            "settle_seconds": resolved_settle_seconds,
            "settle_by": settle_by,
            "channel": clean_channel,
            "sent": 0,
            "targets": sorted(targets),
            "failed_publishes": [],
            "authentication_note": AUTHENTICATION_NOTE,
        }

    token = secrets.token_hex(16)
    targets = {}
    try:
        with admission_lock(root):
            targets = _build_pause_targets(root, task_ids=task_ids)
            _check_pause_id_available(root, resolved_pause_id, create_dir=True)
            pause_record = {
                "schema_version": SCHEMA_VERSION,
                "pause_id": resolved_pause_id,
                "state": "active",
                "sender": CTO_SENDER,
                "owner_go_ref": owner_go,
                "reason": clean_reason,
                "token": token,
                "created_at": created_at,
                "settle_seconds": resolved_settle_seconds,
                "settle_by": settle_by,
                "channel": clean_channel,
                "targets": targets,
            }
            record_path = _write_json_anchored(root, (PAUSE_DIR_NAME, resolved_pause_id), "pause.json", pause_record)
    except AdmissionLockTimeout as exc:
        raise ReleasePauseError("ADMISSION_LOCK_TIMEOUT", str(exc)) from None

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
                        settle_by=settle_by,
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
        _write_json_anchored(root, (PAUSE_DIR_NAME, resolved_pause_id), "pause.json", pause_record)

    result: dict[str, Any] = {
        "ok": len(failed_publishes) == 0,
        "dry_run": False,
        "pause_id": resolved_pause_id,
        "pause_record": str(record_path),
        "state": "active",
        "owner_go_ref": owner_go,
        "reason": clean_reason,
        "created_at": created_at,
        "settle_seconds": resolved_settle_seconds,
        "settle_by": settle_by,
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

    parsed_header: dict[str, str] | None = None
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
    if parsed_header is not None and "settle_by" in parsed_header and record.get("settle_by") != parsed_header["settle_by"]:
        raise ReleasePauseError(
            "MESSAGE_HEADER_MISMATCH",
            "message header settle_by disagrees with task-store pause record",
        )

    target = record["targets"].get(clean_task_id)
    if not isinstance(target, dict):
        raise ReleasePauseError("TASK_NOT_TARGETED", f"task {clean_task_id!r} is not targeted by pause {clean_pause_id!r}")

    expected_nonce = _validate_nonempty_nonce(target.get("run_nonce"), field="target.run_nonce", code="PAUSE_RECORD_INVALID")
    effective_nonce = run_nonce
    if effective_nonce is None:
        live_record, load_err = _load_task_record_strict(root, clean_task_id)
        if load_err is not None or not isinstance(live_record, dict):
            raise ReleasePauseError(
                "RUN_NONCE_UNVERIFIABLE",
                f"task {clean_task_id!r} run_nonce cannot be read to verify against the targeted pause run",
            )
        raw_nonce = live_record.get("run_nonce")
        if not isinstance(raw_nonce, str) or not raw_nonce.strip():
            raise ReleasePauseError("RUN_NONCE_UNVERIFIABLE", f"task {clean_task_id!r} record has no valid run_nonce")
        effective_nonce = raw_nonce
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
        "settle_seconds": record.get("settle_seconds"),
        "settle_by": record.get("settle_by"),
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
    if not isinstance(sender, str) or sender != CTO_SENDER:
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
    terminal: str = "merge",
    pr_state: str = "draft",
    added_hold: bool = False,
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
    if terminal not in VALID_TERMINALS:
        raise ReleasePauseError("INVALID_TERMINAL", f"terminal must be one of {sorted(VALID_TERMINALS)}")
    if pr_state not in VALID_PR_STATES:
        raise ReleasePauseError("INVALID_PR_STATE", f"pr_state must be one of {sorted(VALID_PR_STATES)}")
    if not isinstance(added_hold, bool):
        raise ReleasePauseError("INVALID_ADDED_HOLD", "added_hold must be a boolean")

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
    actual_digest, canonical_handoff = _read_handoff_sha256_anchored(root, verified["task_id"], handoff_path)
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
        "pr_state": pr_state,
        "pr_url": clean_url,
        "terminal": terminal,
        "added_hold": added_hold,
        "handoff_path": str(canonical_handoff),
        "handoff_sha256": actual_digest,
        "recorded_at": _utc_now(),
    }
    receipt_path = _write_json_anchored(
        root,
        (PAUSE_DIR_NAME, verified["pause_id"], "handoffs"),
        f"{verified['task_id']}.json",
        receipt,
    )
    return {"ok": True, "receipt_path": str(receipt_path), **receipt}


def _read_optional_receipt(
    tasks_dir: Path,
    components: Sequence[str],
    filename: str,
) -> tuple[dict[str, Any] | None, str | None]:
    try:
        data = _read_json_anchored(
            tasks_dir,
            components,
            filename,
            not_found_code="RECEIPT_MISSING",
            invalid_code="RECEIPT_INVALID",
        )
    except ReleasePauseError as exc:
        if exc.code == "RECEIPT_MISSING":
            return None, None
        return None, exc.code
    return data, None


def pause_status(
    *,
    pause_id: str | None = None,
    tasks_dir: Path | None = None,
) -> dict[str, Any]:
    """Report positive settlement, hand-off digest verification, pushed head, and resume eligibility."""
    root = _resolve_tasks_dir(tasks_dir)
    resolved_id = _resolve_pause_id(root, pause_id)
    pause_record = _load_pause_record(root, resolved_id)

    tasks_out: list[dict[str, Any]] = []
    counts = {
        "targeted": 0,
        "active": 0,
        "settled": 0,
        "unknown": 0,
        "handed_off": 0,
        "not_handed_off": 0,
        "resumed": 0,
        "resume_eligible": 0,
    }

    for tid in sorted(pause_record["targets"]):
        target = pause_record["targets"][tid]
        counts["targeted"] += 1
        expected_nonce = _validate_nonempty_nonce(target.get("run_nonce"), field=f"{tid}.run_nonce", code="PAUSE_RECORD_INVALID")
        task_rec, task_err = _load_task_record_strict(root, tid)
        handoff, handoff_err = _read_optional_receipt(root, (PAUSE_DIR_NAME, resolved_id, "handoffs"), f"{tid}.json")
        resumed, resumed_err = _read_optional_receipt(root, (PAUSE_DIR_NAME, resolved_id, "resumes"), f"{tid}.json")

        raw_status = task_rec.get("status") if isinstance(task_rec, dict) else None
        task_status = raw_status if isinstance(raw_status, str) and raw_status else "unknown"
        raw_nonce = task_rec.get("run_nonce") if isinstance(task_rec, dict) else None
        nonce_matches = isinstance(raw_nonce, str) and raw_nonce == expected_nonce

        if task_err is None and task_rec is not None and nonce_matches and task_status in ACTIVE_STATUSES:
            counts["active"] += 1
        elif task_err is None and task_rec is not None and nonce_matches and task_status in TERMINAL_STATUSES:
            counts["settled"] += 1
        else:
            counts["unknown"] += 1

        pushed_head = (
            task_rec.get("remote_head_sha")
            if isinstance(task_rec, dict)
            and nonce_matches
            and task_rec.get("push_state") == "pushed"
            and isinstance(task_rec.get("remote_head_sha"), str)
            and bool(_SHA40_RE.fullmatch(task_rec["remote_head_sha"]))
            else None
        )
        worker_head = (
            task_rec.get("head_sha")
            if isinstance(task_rec, dict)
            and nonce_matches
            and isinstance(task_rec.get("head_sha"), str)
            and bool(_SHA40_RE.fullmatch(task_rec["head_sha"]))
            else None
        )

        handoff_terminal = handoff.get("terminal", "merge") if isinstance(handoff, dict) else "merge"
        handoff_pr_state = handoff.get("pr_state", "draft") if isinstance(handoff, dict) else "draft"
        handoff_added_hold = handoff.get("added_hold", False) if isinstance(handoff, dict) else False
        handoff_valid = (
            handoff_err is None
            and isinstance(handoff, dict)
            and handoff.get("pause_id") == resolved_id
            and handoff.get("task_id") == tid
            and handoff.get("run_nonce") == expected_nonce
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
            and handoff_terminal in VALID_TERMINALS
            and handoff_pr_state in VALID_PR_STATES
            and isinstance(handoff_added_hold, bool)
        )
        handoff_head = handoff["head_sha"] if handoff_valid and handoff is not None else None

        handoff_file_ok = False
        if handoff_valid and handoff is not None:
            try:
                actual_digest, _ = _read_handoff_sha256_anchored(root, tid, Path(handoff["handoff_path"]))
                handoff_file_ok = hmac.compare_digest(actual_digest, handoff["handoff_sha256"])
            except ReleasePauseError:
                handoff_file_ok = False

        head_matches = bool(
            handoff_head is not None
            and pushed_head is not None
            and worker_head is not None
            and handoff_head == pushed_head == worker_head
        )

        not_handed_off_reason: str | None = None
        if task_err is not None:
            not_handed_off_reason = f"task_record_unreadable:{task_err}"
        elif task_rec is None:
            not_handed_off_reason = "task_record_missing"
        elif not nonce_matches:
            not_handed_off_reason = "run_nonce_mismatch"
        elif task_status in ACTIVE_STATUSES:
            not_handed_off_reason = "task_still_running"
        elif task_status not in TERMINAL_STATUSES:
            not_handed_off_reason = f"task_status_unknown:{task_status}"
        elif handoff_err is not None:
            not_handed_off_reason = f"handoff_unreadable:{handoff_err}"
        elif handoff is None:
            not_handed_off_reason = "handoff_missing"
        elif not handoff_valid:
            not_handed_off_reason = "handoff_invalid"
        elif not handoff_file_ok:
            not_handed_off_reason = "handoff_file_changed"
        elif worker_head is None:
            not_handed_off_reason = "worker_head_missing"
        elif pushed_head is None:
            not_handed_off_reason = "not_pushed"
        elif not head_matches:
            not_handed_off_reason = "head_mismatch"

        handed_off = not_handed_off_reason is None
        resume_state = resumed.get("state") if isinstance(resumed, dict) else None
        already_resumed = resumed_err is None and resumed is not None and resume_state == "dispatched"
        resume_eligible = handed_off and resumed_err is None and resumed is None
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
                "pr_state": (handoff_pr_state if handoff_valid else None),
                "pr_url": (handoff.get("pr_url") if handoff_valid and handoff is not None else None),
                "terminal": (handoff_terminal if handoff_valid else None),
                "added_hold": (handoff_added_hold if handoff_valid else None),
                "worker_head": worker_head,
                "pushed_head": pushed_head,
                "handoff_head": handoff_head,
                "head_matches_handoff": head_matches,
                "handoff_recorded": handoff_valid,
                "handoff_file_verified": handoff_file_ok,
                "handoff_path": (handoff.get("handoff_path") if handoff_valid and handoff is not None else None),
                "handoff_sha256": (handoff.get("handoff_sha256") if handoff_valid and handoff is not None else None),
                "handoff_recorded_at": (handoff.get("recorded_at") if handoff_valid and handoff is not None else None),
                "handed_off": handed_off,
                "not_handed_off_reason": not_handed_off_reason,
                "resume_eligible": resume_eligible,
                "resume_receipt_error": resumed_err,
                "resumed": resumed,
            }
        )

    all_settled = counts["targeted"] == counts["settled"] and counts["active"] == 0 and counts["unknown"] == 0
    return {
        "ok": True,
        "pause_id": resolved_id,
        "state": pause_record.get("state"),
        "owner_go_ref": pause_record.get("owner_go_ref"),
        "reason": pause_record.get("reason"),
        "created_at": pause_record.get("created_at"),
        "settle_seconds": pause_record.get("settle_seconds"),
        "settle_by": pause_record.get("settle_by"),
        "all_settled": all_settled,
        "counts": counts,
        "tasks": tasks_out,
    }


def _default_pr_inspector(repo_slug: str, pr_number: int) -> dict[str, Any]:
    from lu_machinery.publish import github as publish_github

    result = publish_github.read(
        "pull",
        repo=repo_slug,
        number=pr_number,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    if result.returncode != 0:
        raise ReleasePauseError("PR_READ_FAILED", f"cannot inspect PR #{pr_number} in {repo_slug}")
    try:
        parsed = json_depth.loads(result.stdout, max_depth=_JSON_MAX_DEPTH)
    except (ValueError, RecursionError):
        raise ReleasePauseError("PR_READ_FAILED", f"invalid JSON while inspecting PR #{pr_number}") from None
    if not isinstance(parsed, dict):
        raise ReleasePauseError("PR_READ_FAILED", f"PR #{pr_number} response is not an object")
    return parsed


def _verify_live_pr_for_takeover(
    inspector: PRInspector,
    *,
    repo_slug: str,
    pr_number: int,
    expected_branch: str,
    expected_head: str,
    expected_pr_state: str,
) -> str | None:
    """Return ``None`` when live PR matches the hand-off exactly, else a typed refusal reason."""
    try:
        pr_data = inspector(repo_slug, pr_number)
    except ReleasePauseError as exc:
        return f"pr_verify_failed:{exc.code}"
    except Exception as exc:
        return f"pr_verify_failed:{type(exc).__name__}"

    if not isinstance(pr_data, dict):
        return "pr_verify_invalid_response"
    state = pr_data.get("state")
    if not isinstance(state, str) or state.lower() != "open":
        return f"pr_not_open:{state!r}"

    base_obj = pr_data.get("base")
    base_repo_obj = base_obj.get("repo") if isinstance(base_obj, dict) else None
    base_repo = base_repo_obj.get("full_name") if isinstance(base_repo_obj, dict) else None
    if isinstance(base_repo, str) and base_repo and base_repo.lower() != repo_slug.lower():
        return "pr_repo_mismatch"

    head = pr_data.get("head")
    if not isinstance(head, dict):
        return "pr_head_missing"
    if head.get("ref") != expected_branch:
        return "pr_branch_mismatch"
    if head.get("sha") != expected_head:
        return "pr_head_mismatch"

    is_draft = pr_data.get("draft")
    if expected_pr_state == "draft":
        if is_draft is not True:
            return "pr_not_draft"
    else:
        labels = pr_data.get("labels")
        label_names = {
            item.get("name")
            for item in labels
            if isinstance(item, dict) and isinstance(item.get("name"), str)
        } if isinstance(labels, list) else set()
        if "hold" not in label_names or pr_data.get("auto_merge") is not None:
            return "pr_missing_hold_protection"
    return None


def _recorded_account_label(value: Any) -> str | None:
    """A non-blank account label, or ``None`` when the record does not carry one."""
    if not isinstance(value, str):
        return None
    cleaned = value.strip()
    if not cleaned or _has_forbidden_chars(cleaned):
        return None
    return cleaned


def _predecessor_account_label(
    tasks_dir: Path, task_id: str, target: Mapping[str, Any], field: str
) -> str | None:
    """The paused worker's account: pause-target snapshot, else its task record."""
    recorded = _recorded_account_label(target.get(field))
    if recorded is not None:
        return recorded
    record, err = _load_task_record_strict(tasks_dir, task_id)
    if err is not None or not isinstance(record, Mapping):
        return None
    return _recorded_account_label(record.get(field))


def _takeover_account_argv(agent: str, label: str | None) -> tuple[list[str], str | None]:
    """The account flag for a claude or codex takeover, or an error when it cannot be named.

    Other agents carry no account. A missing or unknown label is a typed refusal:
    resume does not dispatch onto the caller's ambient account.
    """
    if agent not in _ACCOUNT_FIELD_BY_AGENT:
        return [], None
    if label is None:
        return [], "missing_predecessor_account"
    if agent == "claude":
        from lu_machinery.agent_runtime.attempt_boundary import (
            ClaudeAccountRefused,
            resolve_claude_account_label,
        )

        try:
            canonical = resolve_claude_account_label(label)
        except ClaudeAccountRefused:
            return [], "predecessor_account_invalid"
        return ["--claude-account", canonical], None
    from lu_machinery.agent_runtime.codex_accounts import CodexAccountRefused, resolve_codex_account_label

    try:
        canonical = resolve_codex_account_label(label)
    except CodexAccountRefused:
        return [], "predecessor_account_invalid"
    return ["--codex-account", canonical], None


def _dispatcher_child_environ(source: Mapping[str, str]) -> dict[str, str]:
    """``source`` without the caller's Claude or Codex account variables."""
    return {key: value for key, value in source.items() if key not in _AMBIENT_ACCOUNT_ENV}


def _default_dispatch_runner(argv: list[str]) -> tuple[int, str, str]:
    try:
        # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
        completed = subprocess.run(
            argv,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
            env=_dispatcher_child_environ(os.environ),
        )
    except subprocess.TimeoutExpired:
        return -1, "", "dispatch_timeout_after_120s"
    except OSError as exc:
        return -1, "", f"dispatch_os_error:{type(exc).__name__}"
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
    terminal = entry.get("terminal") or "merge"
    pr_state = entry.get("pr_state") or "draft"
    added_hold = bool(entry.get("added_hold"))
    chain_skill = "full-stop" if terminal == "ready" else "full-send"
    owned_paths = list(target.get("owned_paths") or [])
    owned_line = ", ".join(owned_paths) if owned_paths else "(inherit from predecessor PR)"

    step3_parts: list[str] = []
    if pr_state == "draft":
        step3_parts.append(
            f'mark draft PR `#{pr}` ready via `"$PY" -m lu_machinery.publish pr-ready --number {pr}`'
        )
    if added_hold and terminal == "merge":
        step3_parts.append(
            f'remove the pause-added `hold` label via `"$PY" -m lu_machinery.publish pr-edit --number {pr} --remove-labels hold`'
        )
    elif terminal == "ready":
        step3_parts.append("keep the `hold` label and never merge or enqueue (`full-stop` terminal is `ready`)")
    else:
        step3_parts.append("do not remove any pre-existing `hold` label that was not added by this pause")
    step3_text = "; ".join(step3_parts)

    return (
        f"# Release-pause takeover: PR #{pr} ({entry['task_id']})\n\n"
        f"Run the `takeover` skill (`takeover #{pr} then {chain_skill}`) to finish the work paused by "
        f"release pause `{pause_id}`.\n\n"
        "## Predecessor hand-off\n"
        f"- Predecessor task: `{entry['task_id']}` (run_nonce `{entry['run_nonce']}`)\n"
        f"- Repository: `{repo}`\n"
        f"- PR: `#{pr}` (recorded state: `{pr_state}`, terminal: `{terminal}`, pause_added_hold: `{added_hold}`)\n"
        f"- Branch (continue in place): `{branch}`\n"
        f"- Verified pushed head at pause: `{head_sha}`\n"
        f"- Hand-off record path: `{entry['handoff_path']}`\n"
        f"- Hand-off record sha256: `{entry['handoff_sha256']}`\n"
        f"- Owned paths: {owned_line}\n\n"
        "## Instructions\n"
        "1. Read the predecessor PR, the hand-off record above (verify its sha256), and confirm "
        f"`origin/{branch}` is at `{head_sha}`.\n"
        "2. Continue in place on the same branch (`--branch`) and preserve original contributor credit.\n"
        f"3. When entering `{chain_skill}` step 4: {step3_text}.\n"
        f"4. Complete `{chain_skill}` cleanly and exit with an empty working tree.\n"
    )


def _extract_proven_start_sha(
    record: Mapping[str, Any] | None,
    load_err: str | None,
    *,
    expected_run_nonce: str | None = None,
) -> tuple[str | None, str | None]:
    """Extract a proven 40-char lowercase start SHA from a launched takeover task record.

    Returns ``(sha, error_reason)``. Fails closed when the record is missing/unreadable, the
    ``run_nonce`` disagrees, neither start-SHA field is present, a field is malformed, or
    ``worktree_start_sha`` and ``worktree_base_sha`` disagree.
    """
    if load_err is not None:
        return None, f"task_record_unreadable:{load_err}"
    if not isinstance(record, Mapping):
        return None, "task_record_missing"
    if expected_run_nonce is not None:
        rec_nonce = record.get("run_nonce")
        if not isinstance(rec_nonce, str) or rec_nonce != expected_run_nonce:
            return None, "run_nonce_mismatch"
    raw_start = record.get("worktree_start_sha")
    raw_base = record.get("worktree_base_sha")
    if raw_start is not None and (not isinstance(raw_start, str) or not _SHA40_RE.fullmatch(raw_start)):
        return None, "start_sha_invalid"
    if raw_base is not None and (not isinstance(raw_base, str) or not _SHA40_RE.fullmatch(raw_base)):
        return None, "base_sha_invalid"
    if raw_start is not None and raw_base is not None and raw_start != raw_base:
        return None, "start_base_sha_disagree"
    proven = raw_start or raw_base
    if proven is None:
        return None, "start_sha_missing"
    return proven, None


def _cancel_launched_takeover(
    runner: DispatchRunner,
    py_exe: str,
    task_id: str,
    run_nonce: str,
) -> tuple[bool, int | None, str]:
    """Best-effort cancel for a takeover that launched with a mismatched or unproven start head."""
    if not isinstance(task_id, str) or not _SLUG_RE.fullmatch(task_id) or ".." in task_id:
        return False, None, "invalid_task_id"
    if not isinstance(run_nonce, str) or not run_nonce.strip() or _has_forbidden_chars(run_nonce):
        return False, None, "invalid_run_nonce"
    cancel_argv = [
        py_exe,
        "-I",
        "-m",
        "lu_machinery.dispatch",
        "cancel",
        task_id,
        "--run-nonce",
        run_nonce,
    ]
    cancel_rc, _cancel_out, cancel_err = runner(cancel_argv)
    return True, cancel_rc, cancel_err.strip()[:400]


def _reconcile_reserved_resume(
    tasks_dir: Path,
    pause_id: str,
    tid: str,
    resumed: dict[str, Any],
) -> tuple[str, dict[str, Any]]:
    """Reconcile an existing ``state=='reserved'`` resume receipt against ``tasks_dir`` before retry."""
    reserved_id = resumed.get("takeover_task_id")
    if not isinstance(reserved_id, str) or not _SLUG_RE.fullmatch(reserved_id):
        raise ReleasePauseError("RESUME_RECEIPT_INVALID", f"corrupt reserved takeover_task_id for {tid!r}")
    expected_head = resumed.get("source_head_sha")
    if not isinstance(expected_head, str) or not _SHA40_RE.fullmatch(expected_head):
        raise ReleasePauseError("RESUME_RECEIPT_INVALID", f"corrupt reserved source_head_sha for {tid!r}")
    existing, err = _load_task_record_strict(tasks_dir, reserved_id)
    if err is not None:
        raise ReleasePauseError("RESUME_RECONCILE_UNREADABLE", f"cannot reconcile reserved task {reserved_id!r}: {err}")
    if existing is not None:
        status_val = existing.get("status")
        nonce_val = existing.get("run_nonce")
        if isinstance(status_val, str) and (status_val in ACTIVE_STATUSES or status_val == "done"):
            observed_start, prove_err = _extract_proven_start_sha(existing, None)
            if prove_err is not None:
                return "reserved_start_unproven", resumed
            if observed_start != expected_head:
                return "reserved_start_sha_mismatch", resumed
            promoted = {
                **resumed,
                "state": "dispatched",
                "takeover_run_nonce": nonce_val if isinstance(nonce_val, str) else resumed.get("takeover_run_nonce"),
                "observed_start_sha": observed_start,
                "reconciled_at": _utc_now(),
            }
            _write_json_anchored(tasks_dir, (PAUSE_DIR_NAME, pause_id, "resumes"), f"{tid}.json", promoted)
            return "already_dispatched", promoted
        is_pre_launch_refusal, refusal_contradiction = classify_never_started_refusal(existing)
        never_started = existing.get("never_started_reason")
        if (
            is_pre_launch_refusal
            and refusal_contradiction is None
            and isinstance(never_started, str)
            and never_started in _KNOWN_START_REFUSALS
        ):
            # Verified pre-launch refusal with no launch evidence (every NEVER_STARTED_LAUNCH_FIELDS value None)
            # and a known StartRefusal cause: proven never started, safe to retry with a fresh ID.
            return "reserved_never_started_retry_fresh", resumed
        return "reserved_failed_needs_operator", resumed
    return "reserved_never_started", resumed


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
    pr_inspector: PRInspector | None = None,
) -> dict[str, Any]:
    """Verify live PR/head, reserve takeover IDs under lock, and dispatch one takeover per hand-off."""
    env = os.environ if environ is None else environ
    _require_cto_caller(env, initiator)
    root = _resolve_tasks_dir(tasks_dir)
    resolved_id = _resolve_pause_id(root, pause_id)
    _load_pause_record(root, resolved_id)

    with _pause_lock(root, resolved_id, "resume.lock"):
        status = pause_status(pause_id=resolved_id, tasks_dir=root)
        pause_record = _load_pause_record(root, resolved_id)
        by_id = {entry["task_id"]: entry for entry in status["tasks"]}

        explicit_ids: list[str] | None = None
        if task_ids:
            explicit_ids = []
            seen_req: set[str] = set()
            for raw_tid in task_ids:
                tid = _validate_slug(raw_tid, field="task_id", code="TASK_ID_INVALID")
                if tid in seen_req:
                    raise ReleasePauseError("DUPLICATE_TARGET", f"duplicate --task-id {tid!r}")
                seen_req.add(tid)
                if tid not in by_id:
                    raise ReleasePauseError("TASK_NOT_IN_PAUSE", f"task {tid!r} is not part of pause {resolved_id!r}")
                explicit_ids.append(tid)
            for tid in explicit_ids:
                entry = by_id[tid]
                if entry["resume_receipt_error"] is not None:
                    raise ReleasePauseError(
                        "RESUME_RECEIPT_INVALID",
                        f"resume receipt for {tid!r} is unreadable ({entry['resume_receipt_error']})",
                    )
                if not entry["handed_off"]:
                    raise ReleasePauseError(
                        "HANDOFF_INCOMPLETE",
                        f"refusing takeover for {tid!r}: did not hand off ({entry['not_handed_off_reason']})",
                        details={"task_id": tid, "not_handed_off_reason": entry["not_handed_off_reason"]},
                    )
                if entry["resumed"] is not None and entry["resumed"].get("state") == "dispatched":
                    raise ReleasePauseError(
                        "ALREADY_RESUMED",
                        f"task {tid!r} was already resumed by {entry['resumed'].get('takeover_task_id')!r}",
                    )

        candidates = [by_id[tid] for tid in explicit_ids] if explicit_ids is not None else status["tasks"]
        runner = dispatch_runner or _default_dispatch_runner
        inspector = pr_inspector or _default_pr_inspector
        py_exe = python_executable or str(project_interpreter())
        if dispatch_runner is None:
            py_path = Path(py_exe)
            if not py_path.is_absolute() or not py_path.is_file() or not os.access(py_path, os.X_OK):
                raise ReleasePauseError("INVALID_PYTHON_EXECUTABLE", f"python executable is not valid: {py_exe!r}")

        dispatched: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        failed: list[dict[str, Any]] = []
        seen_repo_pr: set[tuple[str, int]] = set()

        for entry in candidates:
            tid = entry["task_id"]
            if entry["resume_receipt_error"] is not None:
                failed.append({"task_id": tid, "error": f"resume_receipt_invalid:{entry['resume_receipt_error']}"})
                continue
            if not entry["handed_off"]:
                skipped.append({"task_id": tid, "reason": entry["not_handed_off_reason"]})
                continue

            existing_resume = entry["resumed"]
            reuse_takeover_id: str | None = None
            if existing_resume is not None:
                rstate = existing_resume.get("state")
                if rstate == "dispatched":
                    skipped.append(
                        {
                            "task_id": tid,
                            "reason": "already_resumed",
                            "takeover_task_id": existing_resume.get("takeover_task_id"),
                        }
                    )
                    continue
                if rstate == "reserved":
                    outcome, reconciled = _reconcile_reserved_resume(root, resolved_id, tid, existing_resume)
                    if outcome == "already_dispatched":
                        skipped.append(
                            {
                                "task_id": tid,
                                "reason": "already_resumed",
                                "takeover_task_id": reconciled.get("takeover_task_id"),
                            }
                        )
                        continue
                    if outcome == "reserved_failed_needs_operator":
                        failed.append(
                            {
                                "task_id": tid,
                                "takeover_task_id": reconciled.get("takeover_task_id"),
                                "error": "reserved_takeover_failed_needs_reconciliation",
                            }
                        )
                        continue
                    if outcome == "reserved_start_unproven":
                        failed.append(
                            {
                                "task_id": tid,
                                "takeover_task_id": reconciled.get("takeover_task_id"),
                                "error": "reserved_takeover_start_unproven_needs_reconciliation",
                            }
                        )
                        continue
                    if outcome == "reserved_start_sha_mismatch":
                        failed.append(
                            {
                                "task_id": tid,
                                "takeover_task_id": reconciled.get("takeover_task_id"),
                                "error": "reserved_takeover_start_sha_mismatch_needs_reconciliation",
                            }
                        )
                        continue
                    if outcome == "reserved_never_started_retry_fresh":
                        reuse_takeover_id = None
                    elif outcome == "reserved_never_started":
                        reuse_takeover_id = str(reconciled["takeover_task_id"])
                    else:
                        failed.append(
                            {
                                "task_id": tid,
                                "takeover_task_id": reconciled.get("takeover_task_id"),
                                "error": f"reserved_reconcile_unknown_outcome:{outcome}",
                            }
                        )
                        continue
                elif rstate in {"start_sha_mismatch", "start_unproven"}:
                    failed.append(
                        {
                            "task_id": tid,
                            "takeover_task_id": existing_resume.get("takeover_task_id"),
                            "error": f"previous_takeover_{rstate}_needs_reconciliation",
                        }
                    )
                    continue
                else:
                    failed.append({"task_id": tid, "error": f"resume_receipt_invalid_state:{rstate!r}"})
                    continue

            target = pause_record["targets"][tid]
            use_agent = agent or target.get("agent")
            use_model = model or target.get("model")
            use_effort = effort or target.get("effort") or _takeover_effort()
            use_repo = target.get("repo")
            repo_slug = target.get("repository") or use_repo
            if not all(isinstance(v, str) and v.strip() for v in (use_agent, use_model, use_repo, repo_slug)):
                failed.append({"task_id": tid, "error": "missing_dispatch_metadata (agent, model, or repo)"})
                continue

            repo_pr_key = (str(repo_slug).lower(), int(entry["pr"]))
            if repo_pr_key in seen_repo_pr:
                skipped.append({"task_id": tid, "reason": "duplicate_repo_pr", "pr": entry["pr"]})
                continue
            seen_repo_pr.add(repo_pr_key)

            pr_refusal = _verify_live_pr_for_takeover(
                inspector,
                repo_slug=str(repo_slug),
                pr_number=int(entry["pr"]),
                expected_branch=str(entry["branch"]),
                expected_head=str(entry["pushed_head"]),
                expected_pr_state=str(entry.get("pr_state") or "draft"),
            )
            if pr_refusal is not None:
                if explicit_ids is not None:
                    raise ReleasePauseError(
                        "LIVE_PR_MISMATCH",
                        f"refusing takeover for {tid!r} PR #{entry['pr']}: {pr_refusal}",
                        details={"task_id": tid, "pr": entry["pr"], "reason": pr_refusal},
                    )
                skipped.append({"task_id": tid, "reason": pr_refusal, "pr": entry["pr"]})
                continue

            # Require the predecessor's account only when the takeover seat is that
            # worker's own agent. A cross-agent --agent override has no account to keep;
            # the child still starts without the caller's account variables.
            account_argv: list[str] = []
            predecessor_agent = target.get("agent")
            if (
                isinstance(predecessor_agent, str)
                and predecessor_agent == str(use_agent)
                and str(use_agent) in _ACCOUNT_FIELD_BY_AGENT
            ):
                account_field = _ACCOUNT_FIELD_BY_AGENT[str(use_agent)]
                account_label = _predecessor_account_label(root, tid, target, account_field)
                account_argv, account_error = _takeover_account_argv(str(use_agent), account_label)
                if account_error is not None:
                    failed.append({"task_id": tid, "error": account_error})
                    continue

            takeover_id = reuse_takeover_id or _takeover_task_id(tid)
            brief_text = _build_takeover_brief(pause_id=resolved_id, target=target, entry=entry)
            prompt_path = root / PAUSE_DIR_NAME / resolved_id / "resumes" / f"{tid}.prompt.md"

            argv = [
                py_exe,
                "-I",
                "-m",
                "lu_machinery.dispatch",
                "dispatch",
                "--agent",
                str(use_agent),
                "--model",
                str(use_model),
                "--effort",
                str(use_effort),
                *account_argv,
                "--mode",
                "workspace-write",
                "--worktree",
                "--repo",
                str(use_repo),
                "--branch",
                str(entry["branch"]),
                "--expected-head",
                str(entry["pushed_head"]),
                "--no-queue",  # The task record must prove the start head as soon as dispatch returns.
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
                        "pr_state": entry.get("pr_state"),
                        "terminal": entry.get("terminal"),
                        "branch": entry["branch"],
                        "head_sha": entry["pushed_head"],
                        "dry_run": True,
                        "argv": argv,
                    }
                )
                continue

            # Reserve prompt and durable takeover identity BEFORE invoking dispatcher so retries cannot double-launch.
            brief_bytes = brief_text.encode("utf-8")
            brief_sha256 = hashlib.sha256(brief_bytes).hexdigest()
            _write_bytes_anchored(root, (PAUSE_DIR_NAME, resolved_id, "resumes"), prompt_path.name, brief_bytes)
            reserved_receipt: dict[str, Any] = {
                "schema_version": SCHEMA_VERSION,
                "state": "reserved",
                "pause_id": resolved_id,
                "source_task_id": tid,
                "source_run_nonce": entry["run_nonce"],
                "source_pr": entry["pr"],
                "source_pr_state": entry.get("pr_state"),
                "source_terminal": entry.get("terminal"),
                "source_branch": entry["branch"],
                "source_head_sha": entry["pushed_head"],
                "takeover_task_id": takeover_id,
                "takeover_run_nonce": None,
                "prompt_file": str(prompt_path),
                "prompt_sha256": brief_sha256,
                "reserved_at": _utc_now(),
            }
            _write_json_anchored(root, (PAUSE_DIR_NAME, resolved_id, "resumes"), f"{tid}.json", reserved_receipt)

            rc, stdout, stderr = runner(argv)
            lines = [line.strip() for line in stdout.splitlines() if line.strip()]
            if rc != 0 or len(lines) < 2:
                failed.append(
                    {
                        "task_id": tid,
                        "takeover_task_id": takeover_id,
                        "reserved_state": "reserved",
                        "returncode": rc,
                        "stderr": stderr.strip()[:400],
                    }
                )
                continue
            actual_task_id, run_nonce = lines[0], lines[1]
            # Fail closed unless the launched task record proves an exact matching start head; cancel any
            # launched takeover whose start head is unproven or disagrees with the handed-off head.
            observed_start: str | None
            prove_err: str | None
            if actual_task_id != takeover_id:
                observed_start, prove_err = None, "takeover_task_id_mismatch"
            else:
                launched_rec, launched_err = _load_task_record_strict(root, actual_task_id)
                observed_start, prove_err = _extract_proven_start_sha(
                    launched_rec, launched_err, expected_run_nonce=run_nonce
                )
            if prove_err is not None:
                cancel_attempted, cancel_rc, cancel_stderr = _cancel_launched_takeover(
                    runner, py_exe, actual_task_id, run_nonce
                )
                unproven_receipt = {
                    **reserved_receipt,
                    "state": "start_unproven",
                    "takeover_task_id": actual_task_id,
                    "takeover_run_nonce": run_nonce,
                    "observed_start_sha": None,
                    "unproven_reason": prove_err,
                    "cancel_attempted": cancel_attempted,
                    "cancel_returncode": cancel_rc,
                    "cancel_stderr": cancel_stderr or None,
                    "resumed_at": _utc_now(),
                }
                _write_json_anchored(root, (PAUSE_DIR_NAME, resolved_id, "resumes"), f"{tid}.json", unproven_receipt)
                failed.append(
                    {
                        "task_id": tid,
                        "takeover_task_id": actual_task_id,
                        "error": "takeover_start_unproven",
                        "reason": prove_err,
                        "expected_head": entry["pushed_head"],
                        "cancel_attempted": cancel_attempted,
                        "cancel_returncode": cancel_rc,
                    }
                )
                continue
            if observed_start != entry["pushed_head"]:
                cancel_attempted, cancel_rc, cancel_stderr = _cancel_launched_takeover(
                    runner, py_exe, actual_task_id, run_nonce
                )
                mismatch_receipt = {
                    **reserved_receipt,
                    "state": "start_sha_mismatch",
                    "takeover_task_id": actual_task_id,
                    "takeover_run_nonce": run_nonce,
                    "observed_start_sha": observed_start,
                    "cancel_attempted": cancel_attempted,
                    "cancel_returncode": cancel_rc,
                    "cancel_stderr": cancel_stderr or None,
                    "resumed_at": _utc_now(),
                }
                _write_json_anchored(root, (PAUSE_DIR_NAME, resolved_id, "resumes"), f"{tid}.json", mismatch_receipt)
                failed.append(
                    {
                        "task_id": tid,
                        "takeover_task_id": actual_task_id,
                        "error": "takeover_start_sha_mismatch",
                        "expected_head": entry["pushed_head"],
                        "observed_start_sha": observed_start,
                        "cancel_attempted": cancel_attempted,
                        "cancel_returncode": cancel_rc,
                    }
                )
                continue
            dispatched_receipt = {
                **reserved_receipt,
                "state": "dispatched",
                "takeover_task_id": actual_task_id,
                "takeover_run_nonce": run_nonce,
                "observed_start_sha": observed_start,
                "resumed_at": _utc_now(),
            }
            _write_json_anchored(root, (PAUSE_DIR_NAME, resolved_id, "resumes"), f"{tid}.json", dispatched_receipt)
            dispatched.append(dispatched_receipt)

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
    _write_json_anchored(root, (PAUSE_DIR_NAME, resolved_id), "pause.json", record)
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
            "  $LU_PYTHON -m lu_machinery.orchestration.release_pause send --confirm-owner-go OWNER-GO-1129 --dry-run\n"
            "Outputs: pause.json under <tasks-dir>/release-pauses/<pause-id>/ and Fleet Comms deliveries (or planned JSON on --dry-run).\n"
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
        "--settle-seconds",
        type=int,
        default=None,
        help=(
            "Seconds after send by which workers must hand off "
            f"(default: {ENV_SETTLE_SECONDS} env var, else {DEFAULT_SETTLE_SECONDS}, e.g. 900)"
        ),
    )
    p_send.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the planned pause record and worker messages without writing files or publishing (default: off)",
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
        help="Record a worker's verified pushed head, PR state, terminal, and hand-off digest for a pause",
        description=(
            "Durably record a worker's hand-off receipt after pushing HEAD to its publish branch and updating its PR.\n"
            "Use after verify succeeds and before acking the RELEASE-PAUSE delivery and exiting."
        ),
        epilog=(
            "Examples:\n"
            "  $LU_PYTHON -m lu_machinery.orchestration.release_pause record-handoff --pause-id rp-1 --token <hex> "
            "--task-id worker-1 --branch agy/worker-1 --head <40-hex> --pr 1710 --terminal merge --pr-state draft "
            "--handoff-path /path/worker-1.artifacts/release-pause-handoff.md --handoff-sha256 <64-hex>\n"
            "Outputs: handoffs/<task-id>.json under the pause directory and JSON receipt on stdout.\n"
            "Exit codes: 0 when recorded, 2 on verification or digest mismatch.\n"
            "Related: verify, status."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p_record.add_argument("--pause-id", required=True, help="Verified pause ID (e.g. rp-20261129-a1b2c3)")
    p_record.add_argument("--token", required=True, help="Verified pause hex token")
    p_record.add_argument("--task-id", required=True, help="This worker's dispatch task ID")
    p_record.add_argument("--branch", required=True, help="Designated publish branch name (e.g. agy/cto-1234-task)")
    p_record.add_argument("--head", required=True, help="Exact pushed 40-char lowercase Git commit SHA")
    p_record.add_argument("--pr", required=True, type=int, help="Open PR number (positive integer, e.g. 1710)")
    p_record.add_argument(
        "--terminal",
        choices=sorted(VALID_TERMINALS),
        default="merge",
        help="Predecessor delivery terminal: 'merge' for full-send, 'ready' for full-stop (default: merge)",
    )
    p_record.add_argument(
        "--pr-state",
        choices=sorted(VALID_PR_STATES),
        default="draft",
        help="PR state at hand-off: 'draft' for draft PR, 'ready_held' for existing ready PR protected with hold (default: draft)",
    )
    p_record.add_argument(
        "--added-hold",
        action="store_true",
        help="Record that this pause added the hold label (so a merge-terminal takeover may remove it; default: off)",
    )
    p_record.add_argument(
        "--handoff-path",
        required=True,
        type=Path,
        help="Path inside <tasks-dir>/<task-id>.artifacts/ to the written hand-off markdown file",
    )
    p_record.add_argument("--handoff-sha256", required=True, help="Expected 64-char hex SHA-256 of --handoff-path")
    p_record.add_argument("--repo", default=None, help="Optional repository slug override (default: inherited from task record)")
    p_record.add_argument("--pr-url", default=None, help="Optional PR URL (default: none)")
    p_record.add_argument("--run-nonce", default=None, help="Optional run nonce override (default: read from task record)")
    p_record.add_argument("--tasks-dir", type=Path, default=None, help="Task store directory override (default: configured LU_TASKS_DIR)")

    p_status = subs.add_parser(
        "status",
        help="List targeted workers, positive settlement evidence, PRs, and pushed-head verification",
        description=(
            "Inspect which targeted workers have settled and handed off and whether every pushed head matches.\n"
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
        help="Verify live PRs and heads, then dispatch one takeover worker per verified hand-off",
        description=(
            "Dispatch one takeover worker (preserving full-send vs full-stop terminal) for each verified hand-off.\n"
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
                settle_seconds=args.settle_seconds,
                dry_run=args.dry_run,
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
                terminal=args.terminal,
                pr_state=args.pr_state,
                added_hold=args.added_hold,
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
