"""Unified seat wait: watch durable mail and live CTO workers, filing routine mail.

One process ends at the first event that needs the seat and returns a small
body-free JSON payload:

- ``mail``: a non-routine or unclassifiable delivery (sender, kind, message ID,
  delivery ID), left unacknowledged for the seat to receive and apply;
- ``workers``: one or more CTO workers that reached a terminal status, discovered
  automatically from the task store (including workers started after the wait
  began);
- ``timeout``: the timeout expired with no seat-waking event;
- ``unknown``: the inbox, configuration, or task store could not be verified.

Routine mail rules live in ``fleet_communications.yaml`` under ``seat_wait``.
A single setting (``seat_wait.file_routine_mail: false``) disables automatic
filing. Every doubt (filled ``need``, unknown sender, unknown format, unreadable
body, or failed journal write) wakes the seat without acknowledging the delivery.

A wait started with a seat consumer identity holds a kernel lock for as long as it
waits. ``seat_wait_armed`` reads that lock, so a Stop-time gate can tell that a
wake is armed for exactly that consumer. The kernel drops the lock when the wait
ends, however it ends, so a record can never outlive its wait.
"""

from __future__ import annotations

import argparse
import contextlib
import errno
import fcntl
import functools
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import weakref
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic, sleep
from typing import Any

from filelock import FileLock
from filelock import Timeout as FileLockTimeout

from lu_machinery import cto_safe_mode
from lu_machinery.common import json_depth
from lu_machinery.common.task_store_paths import tasks_dir as default_tasks_dir
from lu_machinery.config_layer.loader import ConfigLayerError, packaged_config_path, read_runtime_yaml
from lu_machinery.dispatcher import store as task_store
from lu_machinery.fleet_comms.artifacts import ArtifactStore, ArtifactStoreError
from lu_machinery.fleet_comms.authority import (
    _SUPERVISORY_CLAIM_PREDICATE,
    _SUPERVISORY_RECIPIENT_RE,
    _SUPERVISORY_REQUEST_KIND,
    DURABLE_CTO_RECIPIENT,
    NOTICE_DIGEST_KIND,
    AuthorityService,
    AuthorityServiceError,
    AuthorityStaleLeaseError,
    _load_recipient_roster,
    new_id,
    pending_delivery_snapshot,
)
from lu_machinery.fleet_comms.paths import PlaneRootAnchorError, default_plane_root, validate_plane_root
from lu_machinery.hygiene.tmp_sweep import _StoreWatch
from lu_machinery.lib.readonly_sqlite import open_readonly
from lu_machinery.orchestration import task_record_store
from lu_machinery.orchestration.dispatch_admission import (
    is_admission_hold_record,
    is_safe_identical_copy,
    orchestrator_stream,
    read_regular_task_record_bytes,
)

_SAFE_SENDER_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")
_UNPRINTABLE_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")
_JOURNAL_HEADLINE_MAX = 140
_JOURNAL_BODY_MAX = 2000
_JOURNAL_TIMEOUT_S = 15.0
_DEFAULT_MAX_ATTEMPTS = 3
_RESUME_ACK_CLOCK_MARGIN_S = 1.0
_MAX_REPORTED_HISTORY = 1000
_WORKER_STATE_DIRNAME = "seat_wait_state"
_WATCHER_LOCK_TIMEOUT_S = 5.0
_ARMED_RECORD_ERROR = "armed_record_io_error"
# The wait and its probe must accept exactly the same state directory, never a symlink to one.
_ARMED_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
DRIVER_STATE_CLI_ENV = "LU_DRIVER_STATE_CLI"
DRIVER_STATE_CLI_DEFAULT = "lu-driver-state"
_TRUSTED_WRAPPER_SYSTEM_PATHS: tuple[Path, ...] = (Path("/usr/local/bin/lu-driver-state"),)
_ALLOWED_JOURNAL_ERROR_RE = re.compile(
    r"^journal_(?:wrapper_missing|wrapper_invalid|authority_unconfigured|"
    r"write_timeout|write_exec_error|write_invalid_entry_id|write_signal|"
    r"write_exit_[1-9][0-9]{0,2})$"
)
_WATCHER_ERROR_CAUSES = frozenset({
    "watcher_lock_timeout",
    "watcher_state_malformed",
    "watcher_state_io_error",
    "task_store_missing",
    "task_store_io_error",
    "task_record_corrupt",
})


class SeatWaitConfigError(ValueError):
    """The seat_wait configuration could not be loaded or validated."""


class JournalWriteError(RuntimeError):
    """Writing a routine mail entry to the project journal failed."""

    def __init__(self, cause: str) -> None:
        super().__init__(cause)
        self.cause = cause


class WorkerWatcherError(RuntimeError):
    """Hot-task worker watching failed with a bounded privacy-safe cause."""

    def __init__(self, cause: str) -> None:
        safe = cause if cause in _WATCHER_ERROR_CAUSES else "task_store_io_error"
        super().__init__(safe)
        self.cause = safe


@dataclass(frozen=True)
class RoutineMailRule:
    """One declarative routine-mail rule loaded from fleet_communications.yaml."""

    name: str
    senders: tuple[str, ...]
    sender_prefixes: tuple[str, ...]
    known_sender: str
    kinds: tuple[str, ...]
    correlation_ids: tuple[str, ...]
    body_format: str
    body_prefix: str | None
    json_exact_keys: frozenset[str]
    json_string_fields: tuple[str, ...]
    json_string_or_list_fields: tuple[str, ...]
    json_equals: tuple[tuple[str, str], ...]
    json_empty_fields: tuple[str, ...]
    journal_project: str
    journal_type: str
    correlation_id_prefixes: tuple[str, ...] = ()
    body_first_line_any_contains: tuple[str, ...] = ()
    body_exclude_substrings: tuple[str, ...] = ()


@dataclass(frozen=True)
class SeatWaitConfig:
    """Validated seat_wait configuration."""

    file_routine_mail: bool
    min_ack_delay_seconds: float
    poll_interval_seconds: float
    max_body_bytes: int
    lease_seconds: int
    journal_project: str
    journal_type: str
    routine_mail_rules: tuple[RoutineMailRule, ...]


@dataclass(frozen=True)
class JournalRecord:
    """Sanitized project journal entry for one filed routine delivery."""

    project: str
    entry_type: str
    headline: str
    body: str
    source_key: str
    author_seat: str


@dataclass(frozen=True)
class CandidateDelivery:
    """One open authority delivery row read without claiming."""

    delivery_id: str
    message_id: str
    sender: str
    kind: str
    correlation_id: str | None
    body_artifact_id: str
    content_sha256: str
    state: str
    lease_owner: str | None
    lease_expires_at: str | None
    attempt_count: int
    fence_token: int
    attempt_started_at: str | None
    cto_effect_sha256: str | None
    seat_wait_effect_sha256: str | None = None


@dataclass
class PendingAck:
    """A filed routine delivery waiting for its minimum claim-to-ack delay."""

    delivery_id: str
    message_id: str
    fence_token: int
    worker_id: str
    ack_not_before: float
    lease_expires_at_mono: float
    rule_name: str
    journal_entry_id: int | None


JournalWriter = Callable[[JournalRecord], int]
ClockFn = Callable[[], float]
SleepFn = Callable[[float], None]
UtcNowFn = Callable[[], datetime]


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _iso_utc(value: datetime) -> str:
    return value.astimezone(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse_iso_utc(raw: str | None) -> datetime | None:
    if not raw or not isinstance(raw, str):
        return None
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _unique_json_keys(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("duplicate JSON key")
    return result


def _clean_single_line(text: str, limit: int) -> str:
    cleaned = _UNPRINTABLE_RE.sub(" ", text).strip()
    cleaned = " ".join(cleaned.split())
    return cleaned[:limit] if cleaned else "Routine mail"


def _clean_multiline(text: str, limit: int) -> str:
    lines = []
    for raw_line in text.splitlines():
        line = _UNPRINTABLE_RE.sub(" ", raw_line).strip()
        if line:
            lines.append(line)
    joined = "\n".join(lines).strip()
    return joined[:limit]


def load_seat_wait_config() -> SeatWaitConfig:
    """Load and parse the ``seat_wait`` section from ``fleet_communications.yaml``."""
    try:
        raw = read_runtime_yaml(packaged_config_path("fleet_communications.yaml"))
    except (ConfigLayerError, OSError, ValueError) as exc:
        raise SeatWaitConfigError(f"seat_wait_config_unavailable: {type(exc).__name__}") from exc
    if not isinstance(raw, dict) or not isinstance(raw.get("seat_wait"), dict):
        raise SeatWaitConfigError("seat_wait_config_missing")
    section = raw["seat_wait"]
    journal = section["journal"]
    default_project = str(journal["project"])
    default_type = str(journal["type"])
    rules: list[RoutineMailRule] = []
    for item in section["routine_mail_rules"]:
        equals_raw = item.get("json_equals") or {}
        rules.append(
            RoutineMailRule(
                name=str(item["name"]),
                senders=tuple(str(s) for s in (item.get("senders") or ())),
                sender_prefixes=tuple(str(p) for p in (item.get("sender_prefixes") or ())),
                known_sender=str(item["known_sender"]),
                kinds=tuple(str(k) for k in item["kinds"]),
                correlation_ids=tuple(str(c) for c in (item.get("correlation_ids") or ())),
                correlation_id_prefixes=tuple(str(c) for c in (item.get("correlation_id_prefixes") or ())),
                body_format=str(item["body_format"]),
                body_prefix=str(item["body_prefix"]) if item.get("body_prefix") is not None else None,
                body_first_line_any_contains=tuple(
                    str(token) for token in (item.get("body_first_line_any_contains") or ())
                ),
                body_exclude_substrings=tuple(
                    str(token) for token in (item.get("body_exclude_substrings") or ())
                ),
                json_exact_keys=frozenset(str(k) for k in (item.get("json_exact_keys") or ())),
                json_string_fields=tuple(str(f) for f in (item.get("json_string_fields") or ())),
                json_string_or_list_fields=tuple(str(f) for f in (item.get("json_string_or_list_fields") or ())),
                json_equals=tuple((str(k), str(v)) for k, v in equals_raw.items()),
                json_empty_fields=tuple(str(f) for f in (item.get("json_empty_fields") or ())),
                journal_project=str(item.get("journal_project") or default_project),
                journal_type=str(item.get("journal_type") or default_type),
            )
        )
    return SeatWaitConfig(
        file_routine_mail=bool(section["file_routine_mail"]),
        min_ack_delay_seconds=float(section["min_ack_delay_seconds"]),
        poll_interval_seconds=float(section.get("poll_interval_seconds", 1.0)),
        max_body_bytes=int(section.get("max_body_bytes", 16384)),
        lease_seconds=int(section.get("lease_seconds", 300)),
        journal_project=default_project,
        journal_type=default_type,
        routine_mail_rules=tuple(rules),
    )


def _trusted_wrapper_candidates(env: Mapping[str, str]) -> tuple[Path, ...]:
    candidates: list[Path] = []
    home_raw = env.get("HOME")
    if isinstance(home_raw, str) and home_raw.strip() and home_raw == home_raw.strip():
        home_path = Path(home_raw)
        if home_path.is_absolute():
            candidates.append(home_path / ".local" / "bin" / DRIVER_STATE_CLI_DEFAULT)
    else:
        with contextlib.suppress(RuntimeError, OSError):
            home_path = Path.home()
            if home_path.is_absolute():
                candidates.append(home_path / ".local" / "bin" / DRIVER_STATE_CLI_DEFAULT)
    candidates.extend(_TRUSTED_WRAPPER_SYSTEM_PATHS)
    return tuple(candidates)


def resolve_driver_state_cli(
    *,
    env: Mapping[str, str] | None = None,
    trusted_wrappers: tuple[Path, ...] | None = None,
) -> str:
    """Resolve the host-configured ``lu-driver-state`` wrapper without injecting credentials."""
    source_env = os.environ if env is None else env
    path_env = source_env.get("PATH")
    if DRIVER_STATE_CLI_ENV in source_env:
        raw = source_env[DRIVER_STATE_CLI_ENV]
        if not raw or raw != raw.strip() or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
            raise JournalWriteError("journal_wrapper_invalid")
        resolved = shutil.which(raw, path=path_env)
        if not resolved:
            raise JournalWriteError("journal_wrapper_missing")
        return resolved
    resolved = shutil.which(DRIVER_STATE_CLI_DEFAULT, path=path_env)
    if resolved:
        return resolved
    candidates = _trusted_wrapper_candidates(source_env) if trusted_wrappers is None else trusted_wrappers
    for candidate in candidates:
        if candidate.is_absolute() and candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    raise JournalWriteError("journal_wrapper_missing")


def _safe_journal_filing_error(exc: Exception) -> str:
    """Map a journal write exception to a bounded privacy-safe token with no raw stderr/secrets."""
    if isinstance(exc, JournalWriteError) and _ALLOWED_JOURNAL_ERROR_RE.fullmatch(exc.cause):
        return exc.cause
    return "journal_write_failed"


def default_journal_writer(record: JournalRecord) -> int:
    """Append one idempotent entry through the host-configured ``lu-driver-state`` wrapper."""
    cli = resolve_driver_state_cli()
    cmd = [
        cli,
        "journal",
        "add",
        "--project",
        record.project,
        "--type",
        record.entry_type,
        f"--headline={record.headline}",
        f"--body={record.body}",
        "--source-key",
        record.source_key,
    ]
    env = {**os.environ, "LU_INBOX_WORKER": record.author_seat}
    try:
        completed = subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit
            cmd,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_JOURNAL_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise JournalWriteError("journal_write_timeout") from exc
    except (OSError, ValueError) as exc:
        raise JournalWriteError("journal_write_exec_error") from exc
    if completed.returncode != 0:
        if "DRIVER_STATE_DSN_UNSET" in (completed.stderr or ""):
            raise JournalWriteError("journal_authority_unconfigured")
        if 1 <= completed.returncode <= 255:
            raise JournalWriteError(f"journal_write_exit_{completed.returncode}")
        raise JournalWriteError("journal_write_signal")
    text = completed.stdout.strip()
    if not text.isdigit() or int(text) < 1:
        raise JournalWriteError("journal_write_invalid_entry_id")
    return int(text)


def _resolve_plane_root(root: Path | None) -> Path:
    if root is not None:
        if not root.is_absolute():
            raise PlaneRootAnchorError("plane_root_not_absolute")
        return validate_plane_root(root)
    return validate_plane_root(default_plane_root())


def _is_known_sender(
    sender: str,
    rule: RoutineMailRule,
    *,
    tasks_dir: Path,
) -> bool:
    if not _SAFE_SENDER_RE.fullmatch(sender):
        return False
    if rule.senders and sender not in rule.senders:
        return False
    if rule.sender_prefixes and not any(sender.startswith(prefix) for prefix in rule.sender_prefixes):
        return False
    if rule.known_sender == "exact":
        return sender in rule.senders
    if rule.known_sender == "orchestrator_task":
        try:
            record = task_store.read(sender, missing_ok=True, tasks_root=tasks_dir)
            if not isinstance(record, dict) or record.get("task_id") != sender:
                return False
            return orchestrator_stream(record) is not None
        except (OSError, ValueError):
            return False
    if rule.known_sender == "registered_slot":
        try:
            roster = _load_recipient_roster()
        except Exception:
            return False
        return roster.complete and sender in roster.registered
    if rule.known_sender == "task_or_registered_slot":
        try:
            record = task_store.read(sender, missing_ok=True, tasks_root=tasks_dir)
            if isinstance(record, dict) and record.get("task_id") == sender:
                return True
        except (OSError, ValueError):
            pass
        try:
            roster = _load_recipient_roster()
        except Exception:
            return False
        return roster.complete and sender in roster.registered
    return False


def _match_routine_rule(
    candidate: CandidateDelivery,
    body_text: str,
    rules: tuple[RoutineMailRule, ...],
    *,
    tasks_dir: Path,
) -> tuple[RoutineMailRule, dict[str, Any] | None] | None:
    """Return the first matching routine rule (and parsed JSON if json format), else None."""
    if candidate.kind == "stop":
        return None
    for rule in rules:
        if candidate.kind not in rule.kinds:
            continue
        if rule.correlation_ids and candidate.correlation_id not in rule.correlation_ids:
            continue
        if rule.correlation_id_prefixes and (
            candidate.correlation_id is None
            or not any(candidate.correlation_id.startswith(prefix) for prefix in rule.correlation_id_prefixes)
        ):
            continue
        if not _is_known_sender(candidate.sender, rule, tasks_dir=tasks_dir):
            continue
        if rule.body_format == "json":
            try:
                parsed = json_depth.loads(body_text, max_depth=8, object_pairs_hook=_unique_json_keys)
            except (ValueError, RecursionError):
                continue
            if not isinstance(parsed, dict):
                continue
            if set(parsed.keys()) != rule.json_exact_keys:
                continue
            if any(not isinstance(parsed.get(field), str) for field in rule.json_string_fields):
                continue
            if any(
                not (
                    isinstance(parsed.get(field), str)
                    or (
                        isinstance(parsed.get(field), list)
                        and all(isinstance(elem, str) for elem in parsed[field])
                    )
                )
                for field in rule.json_string_or_list_fields
            ):
                continue
            if any(not isinstance(parsed.get(key), str) or parsed.get(key) != expected for key, expected in rule.json_equals):
                continue
            if any(
                not (
                    (isinstance(parsed.get(field), str) and parsed.get(field) == "")
                    or (isinstance(parsed.get(field), list) and len(parsed[field]) == 0)
                )
                for field in rule.json_empty_fields
            ):
                continue
            return rule, parsed
        if rule.body_format == "text":
            if not body_text.strip():
                continue
            if rule.body_prefix is not None and not body_text.startswith(rule.body_prefix):
                continue
            if rule.body_first_line_any_contains:
                first_line = body_text.splitlines()[0] if body_text.splitlines() else ""
                if not any(token in first_line for token in rule.body_first_line_any_contains):
                    continue
            if rule.body_exclude_substrings:
                folded = body_text.casefold()
                if any(sub.casefold() in folded for sub in rule.body_exclude_substrings):
                    continue
            return rule, None
    return None


def _build_journal_record(
    candidate: CandidateDelivery,
    rule: RoutineMailRule,
    body_text: str,
    parsed_json: dict[str, Any] | None,
    *,
    author_seat: str,
) -> JournalRecord:
    source_key = f"seat-wait:{candidate.message_id}"
    if rule.body_format == "json" and parsed_json is not None:
        headline = _clean_single_line(
            f"Routine {rule.name.replace('_', ' ')} from {candidate.sender}",
            _JOURNAL_HEADLINE_MAX,
        )
        parts = [f"sender: {candidate.sender}", f"message_id: {candidate.message_id}"]
        for key in sorted(parsed_json):
            raw_val = parsed_json[key]
            if key == "schema" or raw_val in ("", []):
                continue
            if isinstance(raw_val, list):
                items = [_clean_single_line(str(elem), 200) for elem in raw_val if str(elem).strip()]
                val = _clean_single_line("; ".join(items), 400) if items else ""
            else:
                val = _clean_single_line(str(raw_val), 400) if str(raw_val).strip() else ""
            if val:
                parts.append(f"{key}: {val}")
        body = _clean_multiline("\n".join(parts), _JOURNAL_BODY_MAX)
    else:
        first_line = body_text.splitlines()[0] if body_text.splitlines() else rule.name
        headline = _clean_single_line(
            f"{candidate.sender}: {first_line}",
            _JOURNAL_HEADLINE_MAX,
        )
        body = _clean_multiline(
            f"sender: {candidate.sender}\nmessage_id: {candidate.message_id}\n{body_text}",
            _JOURNAL_BODY_MAX,
        )
    if not body:
        body = f"sender: {candidate.sender} message_id: {candidate.message_id}"
    return JournalRecord(
        project=rule.journal_project,
        entry_type=rule.journal_type,
        headline=headline,
        body=body,
        source_key=source_key,
        author_seat=author_seat,
    )


def _effect_digest(
    *,
    message_id: str,
    rule_name: str,
    source_key: str,
    journal_entry_id: int,
) -> str:
    payload = json.dumps(
        {
            "journal_entry_id": journal_entry_id,
            "message_id": message_id,
            "rule": rule_name,
            "source_key": source_key,
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def _read_candidate_body(
    plane_root: Path,
    candidate: CandidateDelivery,
    *,
    max_body_bytes: int,
) -> str | None:
    """Read and integrity-check a candidate's message body read-only. Returns None on any doubt."""
    try:
        with ArtifactStore.open_readonly(plane_root) as artifacts:
            row = artifacts.connection.execute(
                "SELECT bytes FROM artifacts WHERE artifact_id = ?",
                (candidate.body_artifact_id,),
            ).fetchone()
            if row is None or int(row["bytes"]) > max_body_bytes:
                return None
            raw = artifacts.read_bytes(candidate.body_artifact_id)
    except (ArtifactStoreError, OSError, sqlite3.Error, ValueError):
        return None
    if len(raw) > max_body_bytes:
        return None
    if hashlib.sha256(raw).hexdigest() != candidate.content_sha256:
        return None
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _list_open_deliveries(
    plane_root: Path,
    recipient: str,
    *,
    now_iso: str,
) -> list[CandidateDelivery]:
    db_path = plane_root / "comms.sqlite3"
    supervisory = bool(_SUPERVISORY_RECIPIENT_RE.fullmatch(recipient))
    with contextlib.closing(open_readonly(db_path, timeout=1.0)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        rows = conn.execute(
            """SELECT d.delivery_id, d.message_id, d.state, d.lease_owner, d.lease_expires_at,
                      d.attempt_count, d.fence_token,
                      m.sender, m.kind, m.body_artifact_id, m.content_sha256,
                      meta.correlation_id,
                      (SELECT a.started_at FROM authority_delivery_attempts a
                       WHERE a.delivery_id = d.delivery_id AND a.fence_token = d.fence_token
                       LIMIT 1) AS attempt_started_at,
                      (SELECT i.subject_id FROM authority_idempotency i
                       WHERE i.namespace = 'cto-effect' AND i.idempotency_key = d.delivery_id
                       LIMIT 1) AS cto_effect_sha256,
                      (SELECT i.subject_id FROM authority_idempotency i
                       WHERE i.namespace = 'seat-wait-effect' AND i.idempotency_key = d.delivery_id
                       LIMIT 1) AS seat_wait_effect_sha256
               FROM authority_deliveries d
               JOIN comms_messages m USING (message_id)
               JOIN authority_message_metadata meta USING (message_id)
               WHERE d.recipient = ?
                 AND d.state IN ('queued', 'running')
                 AND (m.kind = 'stop' OR d.deadline_at IS NULL OR d.deadline_at > ?)
                 AND NOT EXISTS (SELECT 1 FROM authority_idempotency i
                     WHERE i.namespace = 'supervisory-consumption:' || d.delivery_id)
                 AND """
            + _SUPERVISORY_CLAIM_PREDICATE
            + " ORDER BY m.kind <> 'stop', d.created_at ASC, d.delivery_id ASC",
            (recipient, now_iso, supervisory, _SUPERVISORY_REQUEST_KIND),
        ).fetchall()
    return [
        CandidateDelivery(
            delivery_id=str(row["delivery_id"]),
            message_id=str(row["message_id"]),
            sender=str(row["sender"]),
            kind=str(row["kind"]),
            correlation_id=str(row["correlation_id"]) if row["correlation_id"] is not None else None,
            body_artifact_id=str(row["body_artifact_id"]),
            content_sha256=str(row["content_sha256"]),
            state=str(row["state"]),
            lease_owner=str(row["lease_owner"]) if row["lease_owner"] is not None else None,
            lease_expires_at=str(row["lease_expires_at"]) if row["lease_expires_at"] is not None else None,
            attempt_count=int(row["attempt_count"]),
            fence_token=int(row["fence_token"]),
            attempt_started_at=str(row["attempt_started_at"]) if row["attempt_started_at"] is not None else None,
            cto_effect_sha256=str(row["cto_effect_sha256"]) if row["cto_effect_sha256"] is not None else None,
            seat_wait_effect_sha256=(
                str(row["seat_wait_effect_sha256"]) if row["seat_wait_effect_sha256"] is not None else None
            ),
        )
        for row in rows
        if row["kind"] != NOTICE_DIGEST_KIND  # never due within the hour: it wakes nobody and waits for the next drain
    ]


def _flush_pending_acks(
    pending_acks: list[PendingAck],
    *,
    plane_root: Path,
    clock: ClockFn,
) -> int:
    """Acknowledge filed routine deliveries whose minimum claim-to-ack delay has elapsed."""
    if not pending_acks:
        return 0
    now_mono = clock()
    due = [item for item in pending_acks if now_mono >= item.ack_not_before]
    if not due:
        return 0
    acked = 0
    remaining: list[PendingAck] = [item for item in pending_acks if now_mono < item.ack_not_before]
    try:
        with AuthorityService(root=plane_root) as service:
            for item in due:
                if clock() >= item.lease_expires_at_mono:
                    continue
                try:
                    service.acknowledge_delivery(
                        item.delivery_id,
                        worker_id=item.worker_id,
                        fence_token=item.fence_token,
                    )
                    acked += 1
                except (AuthorityStaleLeaseError, AuthorityServiceError):
                    # Leave unacknowledged without counting it as acked.
                    continue
    except (AuthorityServiceError, ArtifactStoreError, OSError, sqlite3.Error):
        # Store temporarily unavailable: retain unacknowledged items for the next tick.
        remaining.extend(due)
    pending_acks[:] = remaining
    return acked


def _is_seat_worker(record: dict[str, Any]) -> bool:
    if record.get("status") == "spawning" and is_admission_hold_record(record):
        return False
    if record.get("parent_task_id"):
        return False
    return cto_safe_mode.is_cto_caller({}, record.get("initiator"))


def _is_initiator_worker(record: dict[str, Any], initiator: str) -> bool:
    """Match direct tasks launched by a lead seat (exact initiator or ``<seat>-<session>``)."""
    if record.get("status") == "spawning" and is_admission_hold_record(record):
        return False
    if record.get("parent_task_id"):
        return False
    rec_init = record.get("initiator")
    if not isinstance(rec_init, str) or not rec_init:
        return False
    return rec_init == initiator or rec_init.startswith(f"{initiator}-")


def _is_child_worker(record: dict[str, Any], parent_task_id: str) -> bool:
    """Match direct child tasks of a dispatched orchestrator turn."""
    if record.get("status") == "spawning" and is_admission_hold_record(record):
        return False
    return record.get("parent_task_id") == parent_task_id


def _worker_state_path(
    plane_root: Path,
    recipient: str,
    tasks_dir: Path,
    *,
    scope: str | None = None,
) -> Path:
    safe_recipient = re.sub(r"[^A-Za-z0-9._-]", "_", recipient)[:64] or "seat"
    try:
        resolved_tasks = str(tasks_dir.resolve())
    except (OSError, RuntimeError) as exc:
        raise WorkerWatcherError("task_store_io_error") from exc
    tasks_digest = hashlib.sha256(resolved_tasks.encode("utf-8")).hexdigest()[:16]
    if scope:
        scope_digest = hashlib.sha256(scope.encode("utf-8")).hexdigest()[:12]
        return plane_root / _WORKER_STATE_DIRNAME / f"{safe_recipient}-{tasks_digest}-{scope_digest}.json"
    return plane_root / _WORKER_STATE_DIRNAME / f"{safe_recipient}-{tasks_digest}.json"


def _armed_wait_path(plane_root: Path, recipient: str, worker_id: str) -> Path:
    safe_recipient = re.sub(r"[^A-Za-z0-9._-]", "_", recipient)[:64] or "seat"
    worker_digest = hashlib.sha256(worker_id.encode("utf-8")).hexdigest()[:16]
    return plane_root / _WORKER_STATE_DIRNAME / f"{safe_recipient}-{worker_digest}.armed"


@contextlib.contextmanager
def _armed_wait(plane_root: Path, recipient: str, worker_id: str) -> Iterator[None]:
    """Hold the shared armed lock of one seat consumer for the life of its wait.

    Shared, so two waits of the same consumer both count. The file is empty and
    is never removed: only the lock carries state, and the kernel releases it on
    any exit, a kill included.
    """
    path = _armed_wait_path(plane_root, recipient, worker_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    directory_fd = os.open(path.parent, _ARMED_DIRECTORY_FLAGS)
    try:
        fd = os.open(path.name, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600, dir_fd=directory_fd)
    finally:
        os.close(directory_fd)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(errno.EINVAL, "armed wait record is not a regular file")
        # A probe holds its exclusive test lock for microseconds, so this never waits long.
        fcntl.flock(fd, fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)


def seat_wait_armed(*, recipient: str, worker_id: str, root: Path | None = None) -> bool | None:
    """Whether a live seat-wait of this exact seat consumer is waiting on ``recipient``.

    True: such a wait holds its armed lock now. False: none does. None: unknown
    (the store root or the record cannot be read), which a caller must not treat
    as armed. Read-only: it creates nothing.
    """
    if not worker_id:
        return False
    try:
        path = _armed_wait_path(_resolve_plane_root(root), recipient, worker_id)
    except PlaneRootAnchorError:
        return None
    try:
        directory_fd = os.open(path.parent, _ARMED_DIRECTORY_FLAGS)
    except FileNotFoundError:
        return False
    except OSError:
        return None
    try:
        # One probe at a time: a second probe must never mistake the first one's test lock for a wait.
        fcntl.flock(directory_fd, fcntl.LOCK_EX)
        try:
            fd = os.open(path.name, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory_fd)
        except FileNotFoundError:
            return False
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                return None
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return True
            return False
        finally:
            os.close(fd)
    except OSError:
        return None
    finally:
        os.close(directory_fd)


def _is_valid_task_id(value: object) -> bool:
    return isinstance(value, str) and bool(value) and all(ch.isprintable() and not ch.isspace() for ch in value)


def _read_strict_task_file(path: Path) -> tuple[dict[str, Any] | None, bool]:
    """Read and strictly validate one task file; returns ``(record_or_none, existed)``."""
    try:
        raw = read_regular_task_record_bytes(path)
    except FileNotFoundError:
        return None, False
    except OSError as exc:
        raise WorkerWatcherError("task_store_io_error") from exc
    except ValueError as exc:
        raise WorkerWatcherError("task_record_corrupt") from exc
    try:
        parsed = task_record_store.parse_task_record(path, raw)
    except task_record_store.TaskIdentityMismatch as exc:
        if is_safe_identical_copy(exc):
            return None, True
        raise WorkerWatcherError("task_record_corrupt") from None
    except (ValueError, RecursionError) as exc:
        raise WorkerWatcherError("task_record_corrupt") from exc
    if parsed is None:
        return None, True
    if not _is_valid_task_id(parsed.get("task_id")):
        raise WorkerWatcherError("task_record_corrupt")
    status = parsed.get("status")
    if status is not None and not isinstance(status, str):
        raise WorkerWatcherError("task_record_corrupt")
    return parsed, True


class _WorkerWatcher:
    """Track direct CTO workers in ``tasks_dir`` durably across consecutive seat-wait runs.

    Scans ``tasks_dir`` outside the state file lock and caches verified fingerprints for
    unchanged foreign, non-seat, and already-reported terminal records while preserving the
    fail-closed gate on missing directories, I/O errors, non-regular entries, and corrupt files.
    """

    def __init__(
        self,
        tasks_dir: Path,
        *,
        state_path: Path,
        lock_timeout_seconds: float = _WATCHER_LOCK_TIMEOUT_S,
        record_matcher: Callable[[dict[str, Any]], bool] = _is_seat_worker,
    ) -> None:
        self._tasks_dir = tasks_dir
        self._state_path = state_path
        self._lock_path = state_path.with_suffix(".lock")
        self._lock_timeout_s = max(0.01, float(lock_timeout_seconds))
        self._record_matcher = record_matcher
        self._reported: list[tuple[str, str]] = []
        self._reported_set: set[tuple[str, str]] = set()
        self._watched: set[tuple[str, str]] = set()
        self._settled_fingerprints: dict[str, tuple[int, int, int]] = {}
        self._state_identity: tuple[int, ...] | None = None
        self._watch: _StoreWatch | None = None
        self._full_scan_due: float | None = None
        self._active_files: dict[str, tuple[int, int, int]] = {}
        self._initialize()
        # Start before the first poll, which always scans (startup can leave
        # unreported terminal workers). Without events use the normal scan.
        with contextlib.suppress(AttributeError, OSError):
            self._watch = _StoreWatch(tasks_dir)
            self._close_watch = weakref.finalize(self, self._watch.close)

    def _stop_watch(self) -> None:
        if self._watch is not None:
            self._watch = None
            self._close_watch()

    def _changed_files(self) -> set[str] | None:
        """Return names to recheck, or None when a full pass is needed."""
        # A directory timestamp alone misses in-place updates. Drain events
        # BEFORE scanning so writes during the scan invalidate the next tick.
        if self._watch is None:
            return None
        try:
            changed = self._watch.poll()
            st = self._tasks_dir.stat()
            if changed is None or self._watch.identity != (st.st_dev, st.st_ino):
                self._stop_watch()
                return None
            if self._full_scan_due is None or monotonic() >= self._full_scan_due:
                return None
            if not changed:
                if self._scanned_dir != (st.st_mtime_ns, st.st_ctime_ns):
                    return None
                for name, fp in self._active_files.items():
                    info = (self._tasks_dir / name).stat()
                    if fp != (info.st_ino, info.st_mtime_ns, info.st_size):
                        return None
            return changed
        except FileNotFoundError:
            # A watched run can move into the archive between poll and stat.
            return None
        except OSError:
            self._stop_watch()
            return None

    @contextlib.contextmanager
    def _state_lock(self) -> Iterator[None]:
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise WorkerWatcherError("watcher_state_io_error") from exc
        lock = FileLock(str(self._lock_path), timeout=self._lock_timeout_s)
        try:
            with lock:
                yield
        except FileLockTimeout as exc:
            raise WorkerWatcherError("watcher_lock_timeout") from exc
        except OSError as exc:
            raise WorkerWatcherError("watcher_state_io_error") from exc

    def _scan_hot(
        self,
        *,
        watched_task_ids: set[str],
        reported_set: set[tuple[str, str]],
        known_settled: Mapping[str, tuple[int, int, int]],
        changed_files: set[str] | None = None,
    ) -> tuple[list[tuple[str, tuple[int, int, int], dict[str, Any]]], dict[str, tuple[int, int, int]], set[str]]:
        """Scan hot records without holding the watcher state lock."""
        try:
            dir_stat = self._tasks_dir.stat()
        except FileNotFoundError as exc:
            raise WorkerWatcherError("task_store_missing") from exc
        except OSError as exc:
            raise WorkerWatcherError("task_store_io_error") from exc
        if not stat.S_ISDIR(dir_stat.st_mode):
            raise WorkerWatcherError("task_store_missing")

        seat_records: list[tuple[str, tuple[int, int, int], dict[str, Any]]] = []
        next_settled: dict[str, tuple[int, int, int]] = {}
        present_files: set[str] = set()
        linked = False
        try:
            with os.scandir(self._tasks_dir) as entries:
                for entry in entries:
                    name = entry.name
                    if not name.endswith(".json") or name.endswith(task_record_store._DISPATCHER_SIDECAR_SUFFIXES):
                        continue
                    # Inode alone misses in-place writes and rapid inode reuse.
                    # Only reuse a validated hint if no event named this file.
                    if changed_files is not None and name not in changed_files:
                        known = known_settled.get(name)
                        if known is not None and known[0] == entry.inode() and name[:-5] not in watched_task_ids:
                            next_settled[name] = known
                            present_files.add(name)
                            continue
                    try:
                        lst = entry.stat(follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    except OSError as exc:
                        raise WorkerWatcherError("task_store_io_error") from exc
                    if stat.S_ISLNK(lst.st_mode):
                        linked = True  # Target writes can originate outside this directory.
                        try:
                            st = os.stat(entry.path)
                        except FileNotFoundError as exc:
                            # Dangling symlink in hot task store must fail closed.
                            raise WorkerWatcherError("task_record_corrupt") from exc
                        except OSError as exc:
                            raise WorkerWatcherError("task_store_io_error") from exc
                    else:
                        st = lst
                    if not stat.S_ISREG(st.st_mode):
                        raise WorkerWatcherError("task_record_corrupt")
                    if st.st_nlink != 1:
                        linked = True
                    present_files.add(name)
                    fp = (int(st.st_ino), int(st.st_mtime_ns), int(st.st_size))
                    stem = name[:-5]
                    if stem not in watched_task_ids and known_settled.get(name) == fp:
                        next_settled[name] = fp
                        continue
                    parsed, existed = _read_strict_task_file(Path(entry.path))
                    if not existed:
                        present_files.discard(name)
                        continue
                    if parsed is None or not self._record_matcher(parsed):
                        next_settled[name] = fp
                        continue
                    seat_records.append((name, fp, parsed))
                    key = self._task_key(parsed)
                    if key is not None and parsed.get("status") in task_store.TERMINAL and key in reported_set:
                        next_settled[name] = fp
        except FileNotFoundError as exc:
            raise WorkerWatcherError("task_store_missing") from exc
        except OSError as exc:
            raise WorkerWatcherError("task_store_io_error") from exc
        # Exclusive publication briefly links the staged file. Require a full
        # pass while links exist, then allow reuse after a clean scan.
        self._scanned_dir = None if linked else (dir_stat.st_mtime_ns, dir_stat.st_ctime_ns)
        return seat_records, next_settled, present_files

    @staticmethod
    def _parse_pairs(raw: Any, *, field: str) -> list[tuple[str, str]]:
        if not isinstance(raw, list):
            raise WorkerWatcherError("watcher_state_malformed")
        pairs: list[tuple[str, str]] = []
        for item in raw:
            if (
                not isinstance(item, list)
                or len(item) != 2
                or not isinstance(item[0], str)
                or not item[0]
                or not isinstance(item[1], str)
                or not item[1]
            ):
                raise WorkerWatcherError("watcher_state_malformed")
            pairs.append((item[0], item[1]))
        return pairs

    @staticmethod
    def _parse_fingerprints(raw: Any) -> dict[str, tuple[int, int, int]]:
        if raw is None:
            return {}
        if not isinstance(raw, dict):
            raise WorkerWatcherError("watcher_state_malformed")
        parsed: dict[str, tuple[int, int, int]] = {}
        for name, values in raw.items():
            if (
                not isinstance(name, str)
                or not name.endswith(".json")
                or not isinstance(values, list)
                or len(values) != 3
                or any(type(v) is not int or v < 0 for v in values)
            ):
                raise WorkerWatcherError("watcher_state_malformed")
            parsed[name] = (values[0], values[1], values[2])
        return parsed

    def _state_file_identity(self) -> tuple[int, ...]:
        st = self._state_path.stat()
        return st.st_dev, st.st_ino, st.st_mtime_ns, st.st_ctime_ns, st.st_size

    def _load_persisted(self) -> bool:
        # Both lock acquisitions must notice a peer's commit, including during a scan.
        try:
            identity = self._state_file_identity()
        except FileNotFoundError:
            self._state_identity = None
            self._reported = []
            self._reported_set = set()
            self._watched = set()
            self._settled_fingerprints = {}
            return False
        if identity == self._state_identity:
            return True
        self._state_identity = None
        try:
            raw = self._state_path.read_text(encoding="utf-8")
        except OSError as exc:
            raise WorkerWatcherError("watcher_state_io_error") from exc
        try:
            data = json_depth.loads(raw, max_depth=8)
        except (ValueError, RecursionError) as exc:
            raise WorkerWatcherError("watcher_state_malformed") from exc
        if not isinstance(data, dict) or data.get("version") not in (1, 2):
            raise WorkerWatcherError("watcher_state_malformed")
        self._reported = self._parse_pairs(data.get("reported"), field="reported")
        self._reported_set = set(self._reported)
        self._watched = set(self._parse_pairs(data.get("watched"), field="watched")) - self._reported_set
        self._settled_fingerprints = (
            self._parse_fingerprints(data.get("settled_fingerprints")) if data.get("version") == 2 else {}
        )
        self._state_identity = identity
        return True

    def _save_persisted(
        self, hot_keys: set[tuple[str, str]], present_files: set[str], *, history_only: bool = False
    ) -> None:
        # Keep every reported entry still present in hot tasks plus the most recent historical entries.
        in_hot = [
            pair for pair in self._reported if pair in hot_keys or f"{pair[0]}.json" in present_files
        ]
        historical = [
            pair for pair in self._reported if pair not in hot_keys and f"{pair[0]}.json" not in present_files
        ][-_MAX_REPORTED_HISTORY:]
        reported = list(dict.fromkeys([*historical, *in_hot]))
        if history_only and reported == self._reported:
            return
        # A failed write must never make an uncommitted report suppress a retry.
        self._state_identity = None
        self._reported = reported
        self._reported_set = set(self._reported)
        pruned_fps = {name: fp for name, fp in self._settled_fingerprints.items() if name in present_files}
        self._settled_fingerprints = pruned_fps
        payload = {
            "version": 2,
            "reported": [[task_id, nonce] for task_id, nonce in self._reported],
            "watched": [[task_id, nonce] for task_id, nonce in sorted(self._watched)],
            "settled_fingerprints": {name: [fp[0], fp[1], fp[2]] for name, fp in sorted(pruned_fps.items())},
        }
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = self._state_path.with_name(f".{self._state_path.name}.{os.getpid()}.tmp")
            tmp_path.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
            os.replace(tmp_path, self._state_path)
            with contextlib.suppress(OSError):
                self._state_identity = self._state_file_identity()
        except OSError as exc:
            raise WorkerWatcherError("watcher_state_io_error") from exc

    def _initialize(self) -> None:
        with self._state_lock():
            existed = self._load_persisted()
            watched_ids = {task_id for task_id, _ in self._watched}
            reported_snapshot = set(self._reported_set)
            settled_snapshot = dict(self._settled_fingerprints)

        seat_records, next_settled, present_files = self._scan_hot(
            watched_task_ids=watched_ids,
            reported_set=reported_snapshot,
            known_settled=settled_snapshot,
        )

        with self._state_lock():
            existed_now = self._load_persisted()
            hot_keys: set[tuple[str, str]] = set()
            changed = (not existed) or (not existed_now)
            for name, fp, rec in seat_records:
                key = self._task_key(rec)
                if key is None:
                    continue
                hot_keys.add(key)
                status = rec.get("status")
                if not existed_now and status in task_store.TERMINAL:
                    if key not in self._reported_set:
                        self._reported.append(key)
                        self._reported_set.add(key)
                        next_settled[name] = fp
                        changed = True
                elif status in task_store.ACTIVE and key not in self._reported_set and key not in self._watched:
                    self._watched.add(key)
                    changed = True
            if next_settled != self._settled_fingerprints:
                self._settled_fingerprints = next_settled
                changed = True
            if changed:
                self._save_persisted(hot_keys, present_files)

    @staticmethod
    def _task_key(record: dict[str, Any]) -> tuple[str, str] | None:
        task_id = record.get("task_id")
        nonce = record.get("run_nonce")
        if not isinstance(task_id, str) or not task_id or not isinstance(nonce, str) or not nonce:
            return None
        return (task_id, nonce)

    def _lookup_disappeared(self, task_id: str, run_nonce: str) -> str:
        """Resolve a previously watched task without scanning the entire archive directory."""
        try:
            rec = task_store.read(task_id, run_nonce, missing_ok=True, tasks_root=self._tasks_dir)
            if isinstance(rec, dict) and isinstance(rec.get("status"), str):
                return str(rec["status"])
        except task_store.TaskRecordError as exc:
            if exc.code == "TASK_RECORD_DAMAGED":
                raise WorkerWatcherError("task_record_corrupt") from exc
            if not isinstance(exc.__cause__, FileNotFoundError):
                raise WorkerWatcherError("task_store_io_error") from exc
        except ValueError as exc:
            if str(exc) != "run nonce mismatch":
                raise WorkerWatcherError("task_record_corrupt") from exc
        except OSError as exc:
            if not isinstance(exc, FileNotFoundError):
                raise WorkerWatcherError("task_store_io_error") from exc

        # Bounded prefix lookup for superseded/stamped runs in hot and archive directories.
        directories = [self._tasks_dir, self._tasks_dir / task_record_store.ARCHIVE_DIR_NAME]
        for directory in directories:
            try:
                with os.scandir(directory) as entries:
                    names = [entry.name for entry in entries if entry.name.startswith(f"{task_id}.")]
            except FileNotFoundError:
                continue
            except OSError as exc:
                raise WorkerWatcherError("task_store_io_error") from exc
            for candidate_name in task_record_store.candidate_task_record_names(task_id, names):
                parsed, existed = _read_strict_task_file(directory / candidate_name)
                if not existed or parsed is None:
                    continue
                if parsed.get("task_id") == task_id and parsed.get("run_nonce") == run_nonce:
                    status = parsed.get("status")
                    if isinstance(status, str):
                        return status
        return "missing"

    def poll_ended(self) -> list[dict[str, str]]:
        """Discover new active workers and return unreported terminal workers, persisting reported ones."""
        changed_files = self._changed_files()
        # Once events are consumed, even a lock timeout must force a fresh pass.
        deadline = self._full_scan_due
        self._full_scan_due = None
        with self._state_lock():
            previous = self._state_identity
            self._load_persisted()
            snapshot = self._state_identity
            if snapshot is None or snapshot != previous:
                changed_files = None
            if changed_files is not None and not changed_files:
                self._full_scan_due = deadline
                return []
            watched_snapshot = set(self._watched)
            reported_snapshot = set(self._reported_set)
            settled_snapshot = self._settled_fingerprints

        watched_ids = {task_id for task_id, _ in watched_snapshot}
        seat_records, next_settled, present_files = self._scan_hot(
            watched_task_ids=watched_ids,
            reported_set=reported_snapshot,
            known_settled=settled_snapshot,
            changed_files=changed_files,
        )

        hot_by_key: dict[tuple[str, str], tuple[str, tuple[int, int, int], dict[str, Any]]] = {}
        for name, fp, rec in seat_records:
            key = self._task_key(rec)
            if key is not None:
                hot_by_key[key] = (name, fp, rec)

        disappeared_statuses: dict[tuple[str, str], str] = {}
        for key in watched_snapshot:
            if key in hot_by_key or key in reported_snapshot:
                continue
            disappeared_statuses[key] = self._lookup_disappeared(key[0], key[1])

        with self._state_lock():
            existed = self._load_persisted()
            # A peer can add watched keys during the scan. An archived run
            # can also advance without producing any hot-directory event.
            can_reuse = self._state_identity == snapshot and not disappeared_statuses
            ended: dict[tuple[str, str], str] = {}
            changed = not existed
            for key, (name, fp, rec) in hot_by_key.items():
                status = rec.get("status")
                if status in task_store.ACTIVE:
                    if key not in self._reported_set and key not in self._watched:
                        self._watched.add(key)
                        changed = True
                elif status in task_store.TERMINAL and key not in self._reported_set:
                    ended[key] = str(status)
                    next_settled[name] = fp
            for key, status in disappeared_statuses.items():
                if key in self._reported_set or key in ended:
                    continue
                if status not in task_store.ACTIVE:
                    ended[key] = status
            if ended:
                for key in sorted(ended):
                    self._watched.discard(key)
                    if key not in self._reported_set:
                        self._reported.append(key)
                        self._reported_set.add(key)
                changed = True
            # A restart validates stale fingerprints. Only the order and
            # eviction of historical reports can make a cache change durable.
            check_history = bool(self._reported) and next_settled != self._settled_fingerprints
            self._settled_fingerprints = next_settled
            if changed or check_history:
                self._save_persisted(set(hot_by_key), present_files, history_only=not changed)
            if can_reuse and self._scanned_dir is not None:
                self._active_files = {name: fp for key, (name, fp, _) in hot_by_key.items() if key in self._watched}
                self._full_scan_due = monotonic() + 60.0 if changed_files is None else deadline
            return [
                {"task_id": task_id, "run_nonce": run_nonce, "status": status}
                for (task_id, run_nonce), status in sorted(ended.items())
            ]


def _mail_event_payload(
    recipient: str,
    candidate: CandidateDelivery,
    *,
    filed_count: int,
    filing_error: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "content_included": False,
        "event": "mail",
        "filed_count": filed_count,
        "mail": {
            "delivery_id": candidate.delivery_id,
            "kind": candidate.kind,
            "message_id": candidate.message_id,
            "sender": candidate.sender,
        },
        "recipient": recipient,
    }
    if filing_error is not None:
        payload["filing_error"] = filing_error
    return payload


def _resume_seat_wait_pending_acks(
    open_rows: list[CandidateDelivery],
    pending_acks: list[PendingAck],
    *,
    recipient: str,
    seat_wait_worker_id: str,
    now_dt: datetime,
    now_mono: float,
    cfg: SeatWaitConfig,
) -> None:
    """Adopt in-flight leases owned by an earlier seat-wait invocation whose effect was recorded."""
    tracked_ids = {item.delivery_id for item in pending_acks}
    for row in open_rows:
        if (
            row.state != "running"
            or row.lease_owner != seat_wait_worker_id
            or row.delivery_id in tracked_ids
        ):
            continue
        expires_dt = _parse_iso_utc(row.lease_expires_at)
        if expires_dt is None or expires_dt <= now_dt:
            continue
        # Resume automatic ack only when durable effect binding proves filing completed.
        if recipient == DURABLE_CTO_RECIPIENT:
            if not row.cto_effect_sha256:
                continue
        elif not row.seat_wait_effect_sha256:
            continue
        started_dt = _parse_iso_utc(row.attempt_started_at)
        if started_dt is None:
            wait_s = cfg.min_ack_delay_seconds + (_RESUME_ACK_CLOCK_MARGIN_S if cfg.min_ack_delay_seconds > 0 else 0.0)
        else:
            elapsed = max(0.0, (now_dt - started_dt).total_seconds())
            margin = _RESUME_ACK_CLOCK_MARGIN_S if cfg.min_ack_delay_seconds > 0 else 0.0
            wait_s = max(0.0, cfg.min_ack_delay_seconds + margin - elapsed)
        lease_left = max(0.0, (expires_dt - now_dt).total_seconds())
        pending_acks.append(
            PendingAck(
                delivery_id=row.delivery_id,
                message_id=row.message_id,
                fence_token=row.fence_token,
                worker_id=seat_wait_worker_id,
                ack_not_before=now_mono + wait_s,
                lease_expires_at_mono=now_mono + lease_left,
                rule_name="resumed",
                journal_entry_id=None,
            )
        )
        tracked_ids.add(row.delivery_id)


def _claim_exact_routine_delivery(
    *,
    plane_root: Path,
    recipient: str,
    candidate: CandidateDelivery,
    seat_wait_worker_id: str,
    lease_seconds: int,
    effect_digest: str,
    now_dt: datetime,
) -> int | None:
    """Atomically claim ONLY ``candidate.delivery_id``, verify its body hash, and bind ``cto_effect``.

    Never reclaims or modifies any other delivery of ``recipient`` (such as an older
    delivery held by the seat whose lease expired during the journal write). If body
    verification or effect binding fails, the transaction rolls back cleanly with no
    stranded lease. Returns the new fence token, or ``None`` if the candidate was
    already claimed/changed concurrently.
    """
    now_iso = _iso_utc(now_dt)
    lease_until = _iso_utc(now_dt + timedelta(seconds=lease_seconds))
    with AuthorityService(root=plane_root) as service, service._write_transaction():
        row = service._conn.execute(
            "SELECT * FROM authority_deliveries WHERE delivery_id = ?",
            (candidate.delivery_id,),
        ).fetchone()
        if row is None or str(row["recipient"]) != recipient:
            return None
        if service._stored_kimi_delivery(row):
            return None
        if int(row["attempt_count"]) >= _DEFAULT_MAX_ATTEMPTS:
            return None
        if row["deadline_at"] is not None and str(row["deadline_at"]) <= now_iso:
            return None
        current_state = str(row["state"])
        current_fence = int(row["fence_token"])
        if current_fence != candidate.fence_token:
            return None
        if current_state == "queued":
            pass
        elif (
            current_state == "running"
            and candidate.state == "running"
            and str(row["lease_owner"] or "") == (candidate.lease_owner or "")
            and row["lease_expires_at"] is not None
            and str(row["lease_expires_at"]) <= now_iso
        ):
            # Explicitly inspected expired predecessor lease: mark its prior attempt expired before reclaiming.
            service._conn.execute(
                """UPDATE authority_delivery_attempts
                   SET state = 'expired', finished_at = ?
                   WHERE delivery_id = ? AND fence_token = ? AND state = 'running'""",
                (now_iso, candidate.delivery_id, current_fence),
            )
        else:
            return None

        # Verify body integrity BEFORE mutating the delivery row so any corruption rolls back cleanly.
        body = service.read_message_body(str(row["message_id"]))
        if hashlib.sha256(body.encode("utf-8")).hexdigest() != candidate.content_sha256:
            raise AuthorityServiceError("routine_body_digest_mismatch")

        new_fence = current_fence + 1
        cursor = service._conn.execute(
            """UPDATE authority_deliveries
               SET state = 'running', lease_owner = ?, lease_expires_at = ?,
                   fence_token = ?, attempt_count = attempt_count + 1, updated_at = ?
               WHERE delivery_id = ? AND state = ? AND fence_token = ?""",
            (
                seat_wait_worker_id,
                lease_until,
                new_fence,
                now_iso,
                candidate.delivery_id,
                current_state,
                current_fence,
            ),
        )
        if cursor.rowcount != 1:
            return None
        service._conn.execute(
            """INSERT INTO authority_delivery_attempts(
                attempt_id, delivery_id, fence_token, state, started_at
            ) VALUES (?, ?, ?, 'running', ?)""",
            (new_id("authority-delivery-attempt"), candidate.delivery_id, new_fence, now_iso),
        )
        service._record_wake_receipt_tx(
            candidate.delivery_id, recipient, new_fence, state="received", now=now_iso,
        )
        effect_namespace = "cto-effect" if recipient == DURABLE_CTO_RECIPIENT else "seat-wait-effect"
        if service._check_idempotency_tx(effect_namespace, candidate.delivery_id, effect_digest) is None:
            service._insert_idempotency_tx(
                effect_namespace, candidate.delivery_id, effect_digest, effect_digest,
            )
        return new_fence


def _claim_exact_seat_delivery(
    *,
    plane_root: Path,
    recipient: str,
    candidate: CandidateDelivery,
    seat_worker_id: str,
    lease_seconds: int,
    now_dt: datetime,
) -> dict[str, Any] | None:
    """Atomically claim ONLY ``candidate.delivery_id`` for the live seat and return its body and fence.

    Never touches any other delivery (held leases or routine mail leased to seat-wait).
    Verifies body SHA-256 before mutating the delivery row so any corruption rolls back cleanly.
    """
    now_iso = _iso_utc(now_dt)
    lease_until = _iso_utc(now_dt + timedelta(seconds=lease_seconds))
    with AuthorityService(root=plane_root) as service, service._write_transaction():
        row = service._conn.execute(
            "SELECT * FROM authority_deliveries WHERE delivery_id = ?",
            (candidate.delivery_id,),
        ).fetchone()
        if row is None or str(row["recipient"]) != recipient:
            return None
        if service._stored_kimi_delivery(row):
            return None
        if candidate.kind != "stop":
            if int(row["attempt_count"]) >= _DEFAULT_MAX_ATTEMPTS:
                return None
            if row["deadline_at"] is not None and str(row["deadline_at"]) <= now_iso:
                return None
        current_state = str(row["state"])
        current_fence = int(row["fence_token"])
        if current_fence != candidate.fence_token:
            return None
        if current_state == "queued":
            pass
        elif (
            current_state == "running"
            and candidate.state == "running"
            and str(row["lease_owner"] or "") == (candidate.lease_owner or "")
            and row["lease_expires_at"] is not None
            and str(row["lease_expires_at"]) <= now_iso
        ):
            service._conn.execute(
                """UPDATE authority_delivery_attempts
                   SET state = 'expired', finished_at = ?
                   WHERE delivery_id = ? AND fence_token = ? AND state = 'running'""",
                (now_iso, candidate.delivery_id, current_fence),
            )
        else:
            return None

        body = service.read_message_body(str(row["message_id"]))
        if hashlib.sha256(body.encode("utf-8")).hexdigest() != candidate.content_sha256:
            raise AuthorityServiceError("seat_delivery_body_digest_mismatch")

        new_fence = current_fence + 1
        cursor = service._conn.execute(
            """UPDATE authority_deliveries
               SET state = 'running', lease_owner = ?, lease_expires_at = ?,
                   fence_token = ?, attempt_count = attempt_count + 1, updated_at = ?
               WHERE delivery_id = ? AND state = ? AND fence_token = ?""",
            (
                seat_worker_id,
                lease_until,
                new_fence,
                now_iso,
                candidate.delivery_id,
                current_state,
                current_fence,
            ),
        )
        if cursor.rowcount != 1:
            return None
        service._conn.execute(
            """INSERT INTO authority_delivery_attempts(
                attempt_id, delivery_id, fence_token, state, started_at
            ) VALUES (?, ?, ?, 'running', ?)""",
            (new_id("authority-delivery-attempt"), candidate.delivery_id, new_fence, now_iso),
        )
        service._record_wake_receipt_tx(
            candidate.delivery_id, recipient, new_fence, state="received", now=now_iso,
        )
        delivered: dict[str, Any] = {
            "delivery_id": candidate.delivery_id,
            "message_id": candidate.message_id,
            "sender": candidate.sender,
            "kind": candidate.kind,
            "fence_token": new_fence,
            "lease_expires_at": lease_until,
            "body": body,
        }
        if recipient == DURABLE_CTO_RECIPIENT and candidate.cto_effect_sha256:
            delivered["effect_sha256"] = candidate.cto_effect_sha256
        return delivered


def _delivered_mail_payload(
    *,
    recipient: str,
    plane_root: Path,
    seat_worker_id: str,
    cfg: SeatWaitConfig,
    wake_candidates: list[tuple[CandidateDelivery, bool, str | None]],
    filed_count: int,
    utc_now: UtcNowFn,
) -> dict[str, Any] | None:
    """Claim readable wake candidates under ``seat_worker_id`` and build one combined mail payload."""
    deliveries: list[dict[str, Any]] = []
    first_filing_error: str | None = None
    for candidate, body_readable, filing_error in wake_candidates:
        if first_filing_error is None and filing_error is not None:
            first_filing_error = filing_error
        if not body_readable:
            deliveries.append({
                "delivery_id": candidate.delivery_id,
                "message_id": candidate.message_id,
                "sender": candidate.sender,
                "kind": candidate.kind,
                "error": "delivery_body_unavailable",
            })
            continue
        try:
            claimed = _claim_exact_seat_delivery(
                plane_root=plane_root,
                recipient=recipient,
                candidate=candidate,
                seat_worker_id=seat_worker_id,
                lease_seconds=cfg.lease_seconds,
                now_dt=utc_now(),
            )
        except (AuthorityServiceError, ArtifactStoreError, OSError, sqlite3.Error):
            entry: dict[str, Any] = {
                "delivery_id": candidate.delivery_id,
                "message_id": candidate.message_id,
                "sender": candidate.sender,
                "kind": candidate.kind,
                "error": "delivery_claim_failed",
            }
            if filing_error is not None:
                entry["filing_error"] = filing_error
            deliveries.append(entry)
            continue
        if claimed is None:
            continue
        if filing_error is not None:
            claimed["filing_error"] = filing_error
        deliveries.append(claimed)

    if not deliveries:
        return None
    first = deliveries[0]
    mail_summary: dict[str, Any] = {
        "delivery_id": first["delivery_id"],
        "kind": first["kind"],
        "message_id": first["message_id"],
        "sender": first["sender"],
    }
    if "fence_token" in first:
        mail_summary["fence_token"] = first["fence_token"]
    if "body" in first:
        mail_summary["body"] = first["body"]
    payload: dict[str, Any] = {
        "content_included": any("body" in item for item in deliveries),
        "event": "mail",
        "filed_count": filed_count,
        "mail": mail_summary,
        "deliveries": deliveries,
        "recipient": recipient,
    }
    if first_filing_error is not None:
        payload["filing_error"] = first_filing_error
    return payload


def _process_inbox_tick(
    *,
    recipient: str,
    plane_root: Path,
    tasks_dir: Path,
    seat_worker_id: str | None,
    seat_wait_worker_id: str,
    cfg: SeatWaitConfig,
    pending_acks: list[PendingAck],
    filed_count: int,
    journal_writer: JournalWriter,
    clock: ClockFn,
    utc_now: UtcNowFn,
    deliver_mail: bool = False,
) -> tuple[dict[str, Any] | None, int]:
    """Check inbox once, file eligible routine mail, flush due acks, or return a wake/unknown payload."""
    snapshot = pending_delivery_snapshot(recipient, root=plane_root, limit=1)
    if snapshot["probe"] != "ok":
        return (
            {
                "content_included": False,
                "event": "unknown",
                "filed_count": filed_count,
                "reason": snapshot.get("reason") or "pending_delivery_store_unavailable",
                "recipient": recipient,
            },
            filed_count,
        )

    now_dt = utc_now()
    now_iso = _iso_utc(now_dt)
    now_mono = clock()
    try:
        open_rows = _list_open_deliveries(plane_root, recipient, now_iso=now_iso)
    except (OSError, sqlite3.Error, ValueError):
        return (
            {
                "content_included": False,
                "event": "unknown",
                "filed_count": filed_count,
                "reason": "pending_delivery_store_unavailable",
                "recipient": recipient,
            },
            filed_count,
        )

    _resume_seat_wait_pending_acks(
        open_rows,
        pending_acks,
        recipient=recipient,
        seat_wait_worker_id=seat_wait_worker_id,
        now_dt=now_dt,
        now_mono=now_mono,
        cfg=cfg,
    )

    # Flush any pending acks that are already due before scanning new mail.
    filed_count += _flush_pending_acks(pending_acks, plane_root=plane_root, clock=clock)

    eligible: list[CandidateDelivery] = []
    for row in open_rows:
        if row.state == "running":
            expires_dt = _parse_iso_utc(row.lease_expires_at)
            if expires_dt is not None and expires_dt > now_dt:
                # Actively held delivery (by the seat, seat-wait, or another consumer): never wake.
                continue
            if seat_worker_id and row.lease_owner == seat_worker_id:
                # Held by the current live seat session past lease expiry: do not loop-wake and do not reclaim.
                continue
            if row.kind != "stop" and row.attempt_count >= _DEFAULT_MAX_ATTEMPTS:
                continue
            eligible.append(row)
        elif row.state == "queued" and (row.kind == "stop" or row.attempt_count < _DEFAULT_MAX_ATTEMPTS):
            eligible.append(row)

    wake_candidates: list[tuple[CandidateDelivery, bool, str | None]] = []
    for candidate in eligible:
        if not cfg.file_routine_mail:
            if deliver_mail:
                readable = _read_candidate_body(plane_root, candidate, max_body_bytes=cfg.max_body_bytes) is not None
                wake_candidates.append((candidate, readable, None))
                continue
            filed_count += _flush_pending_acks(pending_acks, plane_root=plane_root, clock=clock)
            return _mail_event_payload(recipient, candidate, filed_count=filed_count), filed_count

        body_text = _read_candidate_body(plane_root, candidate, max_body_bytes=cfg.max_body_bytes)
        if body_text is None:
            if deliver_mail:
                wake_candidates.append((candidate, False, None))
                continue
            filed_count += _flush_pending_acks(pending_acks, plane_root=plane_root, clock=clock)
            return _mail_event_payload(recipient, candidate, filed_count=filed_count), filed_count

        matched = _match_routine_rule(candidate, body_text, cfg.routine_mail_rules, tasks_dir=tasks_dir)
        if matched is None:
            if deliver_mail:
                wake_candidates.append((candidate, True, None))
                continue
            filed_count += _flush_pending_acks(pending_acks, plane_root=plane_root, clock=clock)
            return _mail_event_payload(recipient, candidate, filed_count=filed_count), filed_count

        rule, parsed_json = matched
        author_seat = seat_worker_id or seat_wait_worker_id
        journal_record = _build_journal_record(
            candidate,
            rule,
            body_text,
            parsed_json,
            author_seat=author_seat,
        )
        try:
            entry_id = journal_writer(journal_record)
            if isinstance(entry_id, bool) or not isinstance(entry_id, int) or entry_id < 1:
                raise JournalWriteError("journal_write_invalid_entry_id")
        except Exception as exc:
            # Never claim or acknowledge when the journal write failed (AC-04).
            if deliver_mail:
                wake_candidates.append((candidate, True, _safe_journal_filing_error(exc)))
                continue
            filed_count += _flush_pending_acks(pending_acks, plane_root=plane_root, clock=clock)
            return (
                _mail_event_payload(
                    recipient,
                    candidate,
                    filed_count=filed_count,
                    filing_error=_safe_journal_filing_error(exc),
                ),
                filed_count,
            )

        digest = _effect_digest(
            message_id=candidate.message_id,
            rule_name=rule.name,
            source_key=journal_record.source_key,
            journal_entry_id=entry_id,
        )
        try:
            claimed_fence = _claim_exact_routine_delivery(
                plane_root=plane_root,
                recipient=recipient,
                candidate=candidate,
                seat_wait_worker_id=seat_wait_worker_id,
                lease_seconds=cfg.lease_seconds,
                effect_digest=digest,
                now_dt=utc_now(),
            )
        except (AuthorityServiceError, ArtifactStoreError, OSError, sqlite3.Error):
            if deliver_mail:
                wake_candidates.append((candidate, True, "delivery_claim_or_effect_failed"))
                continue
            filed_count += _flush_pending_acks(pending_acks, plane_root=plane_root, clock=clock)
            return (
                _mail_event_payload(
                    recipient,
                    candidate,
                    filed_count=filed_count,
                    filing_error="delivery_claim_or_effect_failed",
                ),
                filed_count,
            )
        if claimed_fence is None:
            continue

        claimed_mono = clock()
        pending_acks.append(
            PendingAck(
                delivery_id=candidate.delivery_id,
                message_id=candidate.message_id,
                fence_token=claimed_fence,
                worker_id=seat_wait_worker_id,
                ack_not_before=claimed_mono + cfg.min_ack_delay_seconds,
                lease_expires_at_mono=claimed_mono + cfg.lease_seconds,
                rule_name=rule.name,
                journal_entry_id=entry_id,
            )
        )
        if cfg.min_ack_delay_seconds == 0:
            filed_count += _flush_pending_acks(pending_acks, plane_root=plane_root, clock=clock)

    # Flush immediately if min_ack_delay_seconds == 0 (or any ack became due during processing).
    filed_count += _flush_pending_acks(pending_acks, plane_root=plane_root, clock=clock)
    if deliver_mail and wake_candidates and seat_worker_id is not None:
        delivered_payload = _delivered_mail_payload(
            recipient=recipient,
            plane_root=plane_root,
            seat_worker_id=seat_worker_id,
            cfg=cfg,
            wake_candidates=wake_candidates,
            filed_count=filed_count,
            utc_now=utc_now,
        )
        if delivered_payload is not None:
            return delivered_payload, filed_count
    return None, filed_count


def sweep_routine_mail(
    *,
    recipient: str,
    plane_root: Path,
    tasks_dir: Path,
    apply: bool = True,
    seat_worker_id: str | None = None,
    config: SeatWaitConfig | None = None,
    journal_writer: JournalWriter = default_journal_writer,
    clock: ClockFn = monotonic,
    utc_now: UtcNowFn = _utc_now,
) -> dict[str, Any]:
    """Single-pass deterministic routine-mail sweep reusing seat-wait's exact filing and ack rules.

    Classifies all open eligible deliveries for ``recipient``:
    - Routine deliveries matching ``fleet_communications.yaml`` are summarized and (when ``apply=True``)
      filed via ``journal_writer``, claimed with their effect digest, and acknowledged once due.
    - Non-routine, ambiguous, unreadable, or failed-journal deliveries are left untouched in the
      exact recipient's inbox and returned under ``decisions`` for wake handling.
    """
    try:
        cfg = config if config is not None else load_seat_wait_config()
    except SeatWaitConfigError as exc:
        return {
            "ok": False,
            "reason": str(exc),
            "recipient": recipient,
            "filed": [],
            "decisions": [],
            "acked_count": 0,
        }

    snapshot = pending_delivery_snapshot(recipient, root=plane_root, limit=1)
    if snapshot["probe"] != "ok":
        return {
            "ok": False,
            "reason": snapshot.get("reason") or "pending_delivery_store_unavailable",
            "recipient": recipient,
            "filed": [],
            "decisions": [],
            "acked_count": 0,
        }

    now_dt = utc_now()
    now_iso = _iso_utc(now_dt)
    now_mono = clock()
    try:
        open_rows = _list_open_deliveries(plane_root, recipient, now_iso=now_iso)
    except (OSError, sqlite3.Error, ValueError):
        return {
            "ok": False,
            "reason": "pending_delivery_store_unavailable",
            "recipient": recipient,
            "filed": [],
            "decisions": [],
            "acked_count": 0,
        }

    seat_wait_worker_id = f"{recipient}-seat-wait"
    pending_acks: list[PendingAck] = []
    acked_count = 0
    if apply:
        _resume_seat_wait_pending_acks(
            open_rows,
            pending_acks,
            recipient=recipient,
            seat_wait_worker_id=seat_wait_worker_id,
            now_dt=now_dt,
            now_mono=now_mono,
            cfg=cfg,
        )
        acked_count += _flush_pending_acks(pending_acks, plane_root=plane_root, clock=clock)

    eligible: list[CandidateDelivery] = []
    for row in open_rows:
        if row.state == "running":
            expires_dt = _parse_iso_utc(row.lease_expires_at)
            if expires_dt is not None and expires_dt > now_dt:
                continue
            if seat_worker_id and row.lease_owner == seat_worker_id:
                continue
            if row.kind != "stop" and row.attempt_count >= _DEFAULT_MAX_ATTEMPTS:
                continue
            eligible.append(row)
        elif row.state == "queued" and (row.kind == "stop" or row.attempt_count < _DEFAULT_MAX_ATTEMPTS):
            eligible.append(row)

    filed: list[dict[str, Any]] = []
    decisions: list[dict[str, Any]] = []
    for candidate in eligible:
        if not cfg.file_routine_mail:
            decisions.append({
                "delivery_id": candidate.delivery_id,
                "message_id": candidate.message_id,
                "sender": candidate.sender,
                "kind": candidate.kind,
                "reason": "routine_filing_disabled",
            })
            continue
        body_text = _read_candidate_body(plane_root, candidate, max_body_bytes=cfg.max_body_bytes)
        if body_text is None:
            decisions.append({
                "delivery_id": candidate.delivery_id,
                "message_id": candidate.message_id,
                "sender": candidate.sender,
                "kind": candidate.kind,
                "reason": "unreadable_body",
            })
            continue
        matched = _match_routine_rule(candidate, body_text, cfg.routine_mail_rules, tasks_dir=tasks_dir)
        if matched is None:
            decisions.append({
                "delivery_id": candidate.delivery_id,
                "message_id": candidate.message_id,
                "sender": candidate.sender,
                "kind": candidate.kind,
                "reason": "decision_or_unclassified",
            })
            continue
        rule, parsed_json = matched
        author_seat = seat_worker_id or seat_wait_worker_id
        journal_record = _build_journal_record(
            candidate,
            rule,
            body_text,
            parsed_json,
            author_seat=author_seat,
        )
        if not apply:
            filed.append({
                "delivery_id": candidate.delivery_id,
                "message_id": candidate.message_id,
                "sender": candidate.sender,
                "kind": candidate.kind,
                "rule": rule.name,
                "headline": journal_record.headline,
                "journal_entry_id": None,
                "state": "planned",
            })
            continue
        try:
            entry_id = journal_writer(journal_record)
            if isinstance(entry_id, bool) or not isinstance(entry_id, int) or entry_id < 1:
                raise JournalWriteError("journal_write_invalid_entry_id")
        except Exception as exc:
            decisions.append({
                "delivery_id": candidate.delivery_id,
                "message_id": candidate.message_id,
                "sender": candidate.sender,
                "kind": candidate.kind,
                "reason": "filing_failed",
                "filing_error": _safe_journal_filing_error(exc),
            })
            continue
        digest = _effect_digest(
            message_id=candidate.message_id,
            rule_name=rule.name,
            source_key=journal_record.source_key,
            journal_entry_id=entry_id,
        )
        try:
            claimed_fence = _claim_exact_routine_delivery(
                plane_root=plane_root,
                recipient=recipient,
                candidate=candidate,
                seat_wait_worker_id=seat_wait_worker_id,
                lease_seconds=cfg.lease_seconds,
                effect_digest=digest,
                now_dt=utc_now(),
            )
        except (AuthorityServiceError, ArtifactStoreError, OSError, sqlite3.Error):
            decisions.append({
                "delivery_id": candidate.delivery_id,
                "message_id": candidate.message_id,
                "sender": candidate.sender,
                "kind": candidate.kind,
                "reason": "filing_failed",
                "filing_error": "delivery_claim_or_effect_failed",
            })
            continue
        if claimed_fence is None:
            continue
        claimed_mono = clock()
        pending_acks.append(
            PendingAck(
                delivery_id=candidate.delivery_id,
                message_id=candidate.message_id,
                fence_token=claimed_fence,
                worker_id=seat_wait_worker_id,
                ack_not_before=claimed_mono + cfg.min_ack_delay_seconds,
                lease_expires_at_mono=claimed_mono + cfg.lease_seconds,
                rule_name=rule.name,
                journal_entry_id=entry_id,
            )
        )
        acked_now = 0
        if cfg.min_ack_delay_seconds == 0:
            acked_now = _flush_pending_acks(pending_acks, plane_root=plane_root, clock=clock)
            acked_count += acked_now
        filed.append({
            "delivery_id": candidate.delivery_id,
            "message_id": candidate.message_id,
            "sender": candidate.sender,
            "kind": candidate.kind,
            "rule": rule.name,
            "headline": journal_record.headline,
            "journal_entry_id": entry_id,
            "state": "acknowledged" if acked_now else "pending_ack",
        })

    if apply:
        acked_count += _flush_pending_acks(pending_acks, plane_root=plane_root, clock=clock)
    return {
        "ok": True,
        "reason": None,
        "recipient": recipient,
        "filed": filed,
        "decisions": decisions,
        "acked_count": acked_count,
    }


def run_seat_wait(
    *,
    recipient: str,
    timeout: float,
    watch_cto_tasks: bool = False,
    watch_initiator: str | None = None,
    watch_parent_task_id: str | None = None,
    deliver_mail: bool = False,
    root: Path | None = None,
    tasks_dir: Path | None = None,
    worker_id: str | None = None,
    config: SeatWaitConfig | None = None,
    journal_writer: JournalWriter = default_journal_writer,
    clock: ClockFn = monotonic,
    sleep_fn: SleepFn = sleep,
    utc_now: UtcNowFn = _utc_now,
    watcher_lock_timeout: float = _WATCHER_LOCK_TIMEOUT_S,
) -> tuple[dict[str, Any], bool]:
    """Wait until seat-waking mail arrives, a watched worker ends, or timeout expires.

    When ``deliver_mail`` is True, real (non-routine) deliveries are claimed under
    ``worker_id`` and returned with their body and fence token in the same wake while
    routine deliveries are filed and settled silently.

    Returns ``(payload, ok)`` where ``ok`` is True for ``mail``, ``workers``, and ``timeout``,
    and False for ``unknown``.
    """
    try:
        cfg = config if config is not None else load_seat_wait_config()
    except SeatWaitConfigError as exc:
        return (
            {
                "content_included": False,
                "event": "unknown",
                "filed_count": 0,
                "reason": str(exc),
                "recipient": recipient,
            },
            False,
        )

    try:
        plane_root = _resolve_plane_root(root)
    except PlaneRootAnchorError as exc:
        return (
            {
                "content_included": False,
                "event": "unknown",
                "filed_count": 0,
                "reason": str(exc),
                "recipient": recipient,
            },
            False,
        )

    resolved_tasks_dir = tasks_dir if tasks_dir is not None else default_tasks_dir()
    seat_worker_id = (worker_id or os.environ.get("LU_INBOX_WORKER") or "").strip() or None
    seat_wait_worker_id = f"{recipient}-seat-wait"

    if deliver_mail and seat_worker_id is None:
        return (
            {
                "content_included": False,
                "event": "unknown",
                "filed_count": 0,
                "reason": "worker_id_required",
                "recipient": recipient,
            },
            False,
        )

    watch_modes = sum(
        bool(flag) for flag in (watch_cto_tasks, watch_initiator, watch_parent_task_id)
    )
    if watch_modes > 1:
        return (
            {
                "content_included": False,
                "event": "unknown",
                "filed_count": 0,
                "reason": "ambiguous_worker_watch_scope",
                "recipient": recipient,
            },
            False,
        )

    # Verify the plane store read-only before creating any worker-watcher state directory.
    initial_probe = pending_delivery_snapshot(recipient, root=plane_root, limit=1)
    if initial_probe["probe"] != "ok":
        return (
            {
                "content_included": False,
                "event": "unknown",
                "filed_count": 0,
                "reason": initial_probe.get("reason") or "pending_delivery_store_unavailable",
                "recipient": recipient,
            },
            False,
        )

    watcher: _WorkerWatcher | None = None
    if watch_modes == 1:
        if watch_cto_tasks:
            scope: str | None = None
            matcher: Callable[[dict[str, Any]], bool] = _is_seat_worker
        elif watch_initiator:
            init_name = watch_initiator.strip()
            scope = f"initiator:{init_name}"
            matcher = functools.partial(_is_initiator_worker, initiator=init_name)
        else:
            parent_id = (watch_parent_task_id or "").strip()
            scope = f"parent:{parent_id}"
            matcher = functools.partial(_is_child_worker, parent_task_id=parent_id)
        try:
            watcher = _WorkerWatcher(
                resolved_tasks_dir,
                state_path=_worker_state_path(plane_root, recipient, resolved_tasks_dir, scope=scope),
                lock_timeout_seconds=watcher_lock_timeout,
                record_matcher=matcher,
            )
        except WorkerWatcherError as exc:
            return (
                {
                    "content_included": False,
                    "event": "unknown",
                    "filed_count": 0,
                    "reason": exc.cause,
                    "recipient": recipient,
                },
                False,
            )

    pending_acks: list[PendingAck] = []
    filed_count = 0
    deadline = clock() + timeout

    with contextlib.ExitStack() as armed:
        if seat_worker_id is not None:
            try:
                armed.enter_context(_armed_wait(plane_root, recipient, seat_worker_id))
            except OSError:
                # A wait the Stop gate cannot see would be refused as missing: say why instead.
                return (
                    {
                        "content_included": False,
                        "event": "unknown",
                        "filed_count": 0,
                        "reason": _ARMED_RECORD_ERROR,
                        "recipient": recipient,
                    },
                    False,
                )

        while True:
            event_payload, filed_count = _process_inbox_tick(
                recipient=recipient,
                plane_root=plane_root,
                tasks_dir=resolved_tasks_dir,
                seat_worker_id=seat_worker_id,
                seat_wait_worker_id=seat_wait_worker_id,
                cfg=cfg,
                pending_acks=pending_acks,
                filed_count=filed_count,
                journal_writer=journal_writer,
                clock=clock,
                utc_now=utc_now,
                deliver_mail=deliver_mail,
            )
            if event_payload is not None:
                return event_payload, event_payload["event"] != "unknown"

            if watcher is not None:
                try:
                    ended = watcher.poll_ended()
                except WorkerWatcherError as exc:
                    return (
                        {
                            "content_included": False,
                            "event": "unknown",
                            "filed_count": filed_count,
                            "reason": exc.cause,
                            "recipient": recipient,
                        },
                        False,
                    )
                if ended:
                    return (
                        {
                            "content_included": False,
                            "event": "workers",
                            "filed_count": filed_count,
                            "recipient": recipient,
                            "workers": ended,
                        },
                        True,
                    )

            now_mono = clock()
            remaining = deadline - now_mono
            if remaining <= 0:
                filed_count += _flush_pending_acks(pending_acks, plane_root=plane_root, clock=clock)
                return (
                    {
                        "content_included": False,
                        "event": "timeout",
                        "filed_count": filed_count,
                        "recipient": recipient,
                    },
                    True,
                )
            sleep_s = min(cfg.poll_interval_seconds, remaining)
            if pending_acks:
                next_ack = min(item.ack_not_before for item in pending_acks)
                if next_ack > now_mono:
                    sleep_s = min(sleep_s, next_ack - now_mono)
            sleep_fn(max(0.0, sleep_s))


def _cli_wait_timeout(value: str) -> float:
    try:
        seconds = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"invalid timeout: {value!r}") from exc
    if not math.isfinite(seconds) or seconds < 0:
        raise argparse.ArgumentTypeError("timeout must be a non-negative finite number")
    return seconds


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI parser for ``python -I -m lu_machinery.fleet_comms.seat_wait``."""
    parser = argparse.ArgumentParser(
        prog="python -I -m lu_machinery.fleet_comms.seat_wait",
        description=(
            "Wait for seat-waking mail and watched workers while filing routine mail to the project journal.\n"
            "Use for CTO and lead seats (with --deliver to receive real mail with body and fence in the same wake). "
            "Not for PR/CI waits (use lu_machinery.orchestration.pr_wait)."
        ),
        epilog=(
            "Examples:\n"
            "  .venv/bin/python -I -m lu_machinery.fleet_comms.seat_wait --recipient <seat-slot> "
            "--worker-id <seat-worker-id> --deliver --watch-initiator <seat-slot> --timeout 2700\n"
            "  .venv/bin/python -I -m lu_machinery.fleet_comms.seat_wait --recipient <seat-slot> "
            "--worker-id <seat-worker-id> --deliver --watch-parent <turn-task-id> --timeout 2700\n"
            "Outputs: JSON with event (mail, workers, timeout, or unknown), filed_count, and either "
            "claimed real deliveries (with --deliver) or body-free mail metadata, or ended workers.\n"
            "Exit codes: 0 mail/workers/timeout; 2 usage error; 3 unknown store/config or refused.\n"
            "Related: lu_machinery.fleet_comms seat-wait; lu_machinery.orchestration.pr_wait; #3909."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--recipient", required=True, help="Exact recipient identity, e.g. <seat-slot>")
    parser.add_argument(
        "--timeout",
        type=_cli_wait_timeout,
        required=True,
        help="Seconds to wait before returning timeout, e.g. 2700 (0 probes once)",
    )
    parser.add_argument(
        "--worker-id",
        default=None,
        help="Live seat consumer identity (default: LU_INBOX_WORKER env var; required with --deliver)",
    )
    parser.add_argument(
        "--deliver",
        action="store_true",
        help="Claim and return real (non-routine) mail with body and fence token in the same wake (default: false)",
    )
    watch_group = parser.add_mutually_exclusive_group()
    watch_group.add_argument(
        "--watch-cto-tasks",
        action="store_true",
        help="Watch all direct CTO tasks in the task store",
    )
    watch_group.add_argument(
        "--watch-initiator",
        default=None,
        help="Watch direct tasks launched by this lead seat initiator, e.g. <seat-slot>",
    )
    watch_group.add_argument(
        "--watch-parent",
        default=None,
        help="Watch child tasks of this orchestrator turn task ID, e.g. turn-lane-1",
    )
    parser.add_argument(
        "--root",
        default=None,
        help="Absolute local Fleet authority directory (default: configured Fleet store)",
    )
    parser.add_argument(
        "--tasks-dir",
        default=None,
        help="Task-state directory override (default: configured batch_state/tasks)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entry point for ``python -I -m lu_machinery.fleet_comms.seat_wait``."""
    parser = build_parser()
    args = parser.parse_args(argv)
    if os.environ.get("LU_WRITE_BOUNDARY_BROKER"):
        sys.stderr.write("Error: read-only workers may only receive and ack their own deliveries without --root\n")
        return 3
    root = Path(args.root).expanduser() if args.root else None
    tasks_dir = Path(args.tasks_dir).expanduser() if args.tasks_dir else None
    payload, ok = run_seat_wait(
        recipient=args.recipient,
        timeout=args.timeout,
        watch_cto_tasks=bool(args.watch_cto_tasks),
        watch_initiator=args.watch_initiator,
        watch_parent_task_id=args.watch_parent,
        deliver_mail=bool(args.deliver),
        root=root,
        tasks_dir=tasks_dir,
        worker_id=args.worker_id,
    )
    sys.stdout.write(json.dumps(payload, indent=2, sort_keys=True) + "\n")
    return 0 if ok else 3


if __name__ == "__main__":
    raise SystemExit(main())
