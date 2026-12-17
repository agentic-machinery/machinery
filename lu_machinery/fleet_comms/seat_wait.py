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
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
from collections.abc import Callable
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
    AuthorityService,
    AuthorityServiceError,
    AuthorityStaleLeaseError,
    _load_recipient_roster,
    new_id,
    pending_delivery_snapshot,
)
from lu_machinery.fleet_comms.paths import PlaneRootAnchorError, default_plane_root, validate_plane_root
from lu_machinery.lib.readonly_sqlite import open_readonly
from lu_machinery.orchestration.dispatch_admission import (
    is_admission_hold_record,
    orchestrator_stream,
    strict_task_inventory_in,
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


class SeatWaitConfigError(ValueError):
    """The seat_wait configuration could not be loaded or validated."""


class JournalWriteError(RuntimeError):
    """Writing a routine mail entry to the project journal failed."""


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
                body_format=str(item["body_format"]),
                body_prefix=str(item["body_prefix"]) if item.get("body_prefix") is not None else None,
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


def default_journal_writer(record: JournalRecord) -> int:
    """Append one idempotent entry through the project journal module."""
    cmd = [
        sys.executable,
        "-I",
        "-m",
        "lu_machinery.control_plane.driver_tracker",
        "journal",
        "add",
        "--project",
        record.project,
        "--type",
        record.entry_type,
        "--headline",
        record.headline,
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
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise JournalWriteError(f"journal_write_{type(exc).__name__}") from exc
    if completed.returncode != 0:
        raise JournalWriteError(f"journal_write_exit_{completed.returncode}")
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
    for rule in rules:
        if candidate.kind not in rule.kinds:
            continue
        if rule.correlation_ids and candidate.correlation_id not in rule.correlation_ids:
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
                       LIMIT 1) AS cto_effect_sha256
               FROM authority_deliveries d
               JOIN comms_messages m USING (message_id)
               JOIN authority_message_metadata meta USING (message_id)
               WHERE d.recipient = ?
                 AND d.state IN ('queued', 'running')
                 AND (d.deadline_at IS NULL OR d.deadline_at > ?)
                 AND NOT EXISTS (SELECT 1 FROM authority_idempotency i
                     WHERE i.namespace = 'supervisory-consumption:' || d.delivery_id)
                 AND """
            + _SUPERVISORY_CLAIM_PREDICATE
            + " ORDER BY d.created_at ASC, d.delivery_id ASC",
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
        )
        for row in rows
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


def _worker_state_path(plane_root: Path, recipient: str, tasks_dir: Path) -> Path:
    safe_recipient = re.sub(r"[^A-Za-z0-9._-]", "_", recipient)[:64] or "seat"
    tasks_digest = hashlib.sha256(str(tasks_dir.resolve()).encode("utf-8")).hexdigest()[:16]
    return plane_root / _WORKER_STATE_DIRNAME / f"{safe_recipient}-{tasks_digest}.json"


class _WorkerWatcher:
    """Track direct CTO workers in ``tasks_dir`` durably across consecutive seat-wait runs."""

    def __init__(self, tasks_dir: Path, *, state_path: Path) -> None:
        self._tasks_dir = tasks_dir
        self._state_path = state_path
        self._lock_path = state_path.with_suffix(".lock")
        self._reported: list[tuple[str, str]] = []
        self._reported_set: set[tuple[str, str]] = set()
        self._watched: set[tuple[str, str]] = set()
        self._initialize()

    def _scan_hot(self) -> list[dict[str, Any]]:
        if not self._tasks_dir.is_dir():
            raise OSError("task_store_missing")
        records = strict_task_inventory_in(self._tasks_dir, include_archive=False)
        return [rec for rec in records if _is_seat_worker(rec)]

    @staticmethod
    def _parse_pairs(raw: Any, *, field: str) -> list[tuple[str, str]]:
        if not isinstance(raw, list):
            raise ValueError(f"invalid worker state {field}")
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
                raise ValueError(f"invalid worker state entry in {field}")
            pairs.append((item[0], item[1]))
        return pairs

    def _load_persisted(self) -> bool:
        if not self._state_path.exists():
            return False
        raw = self._state_path.read_text(encoding="utf-8")
        data = json_depth.loads(raw, max_depth=8)
        if not isinstance(data, dict) or data.get("version") != 1:
            raise ValueError("invalid worker state file")
        self._reported = self._parse_pairs(data.get("reported"), field="reported")
        self._reported_set = set(self._reported)
        self._watched = set(self._parse_pairs(data.get("watched"), field="watched")) - self._reported_set
        return True

    def _save_persisted(self, hot_keys: set[tuple[str, str]]) -> None:
        # Keep every reported entry still present in hot tasks plus the most recent historical entries.
        in_hot = [pair for pair in self._reported if pair in hot_keys]
        historical = [pair for pair in self._reported if pair not in hot_keys][-_MAX_REPORTED_HISTORY:]
        self._reported = list(dict.fromkeys([*historical, *in_hot]))
        self._reported_set = set(self._reported)
        payload = {
            "version": 1,
            "reported": [[task_id, nonce] for task_id, nonce in self._reported],
            "watched": [[task_id, nonce] for task_id, nonce in sorted(self._watched)],
        }
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._state_path.with_name(f".{self._state_path.name}.{os.getpid()}.tmp")
        tmp_path.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp_path, self._state_path)

    def _initialize(self) -> None:
        self._state_path.parent.mkdir(parents=True, exist_ok=True)
        with FileLock(str(self._lock_path), timeout=5.0):
            existed = self._load_persisted()
            hot_records = self._scan_hot()
            hot_keys: set[tuple[str, str]] = set()
            changed = not existed
            for rec in hot_records:
                key = self._task_key(rec)
                if key is None:
                    continue
                hot_keys.add(key)
                status = rec.get("status")
                if not existed and status in task_store.TERMINAL:
                    if key not in self._reported_set:
                        self._reported.append(key)
                        self._reported_set.add(key)
                        changed = True
                elif status in task_store.ACTIVE and key not in self._reported_set and key not in self._watched:
                    self._watched.add(key)
                    changed = True
            if changed:
                self._save_persisted(hot_keys)

    @staticmethod
    def _task_key(record: dict[str, Any]) -> tuple[str, str] | None:
        task_id = record.get("task_id")
        nonce = record.get("run_nonce")
        if not isinstance(task_id, str) or not task_id or not isinstance(nonce, str) or not nonce:
            return None
        return (task_id, nonce)

    def _lookup_disappeared(self, task_id: str, run_nonce: str) -> str:
        try:
            rec = task_store.read(task_id, run_nonce, missing_ok=True, tasks_root=self._tasks_dir)
            if isinstance(rec, dict) and isinstance(rec.get("status"), str):
                return str(rec["status"])
        except (OSError, ValueError):
            pass
        try:
            for rec in strict_task_inventory_in(self._tasks_dir, include_archive=True):
                if rec.get("task_id") == task_id and rec.get("run_nonce") == run_nonce:
                    status = rec.get("status")
                    if isinstance(status, str):
                        return status
        except (OSError, ValueError):
            pass
        return "missing"

    def poll_ended(self) -> list[dict[str, str]]:
        """Discover new active workers and return unreported terminal workers, persisting reported ones."""
        with FileLock(str(self._lock_path), timeout=5.0):
            self._load_persisted()
            hot_records = self._scan_hot()
            hot_by_key: dict[tuple[str, str], dict[str, Any]] = {}
            ended: dict[tuple[str, str], str] = {}
            watched_changed = False
            for rec in hot_records:
                key = self._task_key(rec)
                if key is None:
                    continue
                hot_by_key[key] = rec
                status = rec.get("status")
                if status in task_store.ACTIVE:
                    if key not in self._reported_set and key not in self._watched:
                        self._watched.add(key)
                        watched_changed = True
                elif status in task_store.TERMINAL and key not in self._reported_set:
                    ended[key] = str(status)
            for key in list(self._watched):
                if key in hot_by_key or key in ended or key in self._reported_set:
                    continue
                status = self._lookup_disappeared(key[0], key[1])
                if status not in task_store.ACTIVE:
                    ended[key] = status
            if ended:
                for key in sorted(ended):
                    self._watched.discard(key)
                    if key not in self._reported_set:
                        self._reported.append(key)
                        self._reported_set.add(key)
                self._save_persisted(set(hot_by_key))
            elif watched_changed:
                self._save_persisted(set(hot_by_key))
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
        if recipient == DURABLE_CTO_RECIPIENT and not row.cto_effect_sha256:
            continue
        if recipient != DURABLE_CTO_RECIPIENT:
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
        if recipient == DURABLE_CTO_RECIPIENT and (
            service._check_idempotency_tx("cto-effect", candidate.delivery_id, effect_digest) is None
        ):
            service._insert_idempotency_tx(
                "cto-effect", candidate.delivery_id, effect_digest, effect_digest,
            )
        return new_fence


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
            if row.attempt_count >= _DEFAULT_MAX_ATTEMPTS:
                continue
            eligible.append(row)
        elif row.state == "queued" and row.attempt_count < _DEFAULT_MAX_ATTEMPTS:
            eligible.append(row)

    for candidate in eligible:
        if not cfg.file_routine_mail:
            filed_count += _flush_pending_acks(pending_acks, plane_root=plane_root, clock=clock)
            return _mail_event_payload(recipient, candidate, filed_count=filed_count), filed_count

        body_text = _read_candidate_body(plane_root, candidate, max_body_bytes=cfg.max_body_bytes)
        if body_text is None:
            filed_count += _flush_pending_acks(pending_acks, plane_root=plane_root, clock=clock)
            return _mail_event_payload(recipient, candidate, filed_count=filed_count), filed_count

        matched = _match_routine_rule(candidate, body_text, cfg.routine_mail_rules, tasks_dir=tasks_dir)
        if matched is None:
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
        except Exception:
            # Never claim or acknowledge when the journal write failed (AC-04).
            filed_count += _flush_pending_acks(pending_acks, plane_root=plane_root, clock=clock)
            return (
                _mail_event_payload(
                    recipient,
                    candidate,
                    filed_count=filed_count,
                    filing_error="journal_write_failed",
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
    return None, filed_count


def run_seat_wait(
    *,
    recipient: str,
    timeout: float,
    watch_cto_tasks: bool = False,
    root: Path | None = None,
    tasks_dir: Path | None = None,
    worker_id: str | None = None,
    config: SeatWaitConfig | None = None,
    journal_writer: JournalWriter = default_journal_writer,
    clock: ClockFn = monotonic,
    sleep_fn: SleepFn = sleep,
    utc_now: UtcNowFn = _utc_now,
) -> tuple[dict[str, Any], bool]:
    """Wait until seat-waking mail arrives, a watched CTO worker ends, or timeout expires.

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
    if watch_cto_tasks:
        try:
            watcher = _WorkerWatcher(
                resolved_tasks_dir,
                state_path=_worker_state_path(plane_root, recipient, resolved_tasks_dir),
            )
        except (OSError, ValueError, FileLockTimeout):
            return (
                {
                    "content_included": False,
                    "event": "unknown",
                    "filed_count": 0,
                    "reason": "task_store_unavailable",
                    "recipient": recipient,
                },
                False,
            )

    pending_acks: list[PendingAck] = []
    filed_count = 0
    deadline = clock() + timeout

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
        )
        if event_payload is not None:
            return event_payload, event_payload["event"] != "unknown"

        if watcher is not None:
            try:
                ended = watcher.poll_ended()
            except (OSError, ValueError, FileLockTimeout):
                return (
                    {
                        "content_included": False,
                        "event": "unknown",
                        "filed_count": filed_count,
                        "reason": "task_store_unavailable",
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
