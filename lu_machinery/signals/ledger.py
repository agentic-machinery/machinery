"""Append-only PostgreSQL action ledger and owner-raised problem gate (#3112).

All state transitions (observed, decided, intent, acted, verified, resolved, escalated,
notified, acknowledged, accepted, reopened, refused, ambiguous, circuit_tripped,
circuit_reset) are appended to ``driver_state.signal_action``. Current case state and
circuit breaker state are reconstructed exclusively from that log.
"""

from __future__ import annotations

import json
import math
import re
import secrets
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

from lu_machinery.api.opsec_scan import scan_text
from lu_machinery.control_plane.driver_tracker import connect as _driver_state_connect
from lu_machinery.secret_redactor import redact_text
from lu_machinery.signals.registry import registered_owner_lanes, resolve_callable
from lu_machinery.signals.types import (
    LEDGER_EVENTS,
    MAX_KNOWN_BUG_REVIEW_DAYS,
    PROBLEM_GAP_CLASSES,
    CaseState,
    ClosureGateError,
    KnownBugRefusedError,
    LedgerUnavailableError,
    OpsecRejectionError,
    SignalRegistry,
    SignalSpec,
)

if TYPE_CHECKING:
    import psycopg
    from psycopg.rows import DictRow

SCHEMA_SQL_PATH = Path(__file__).resolve().parent / "schema.sql"
_REASON_CODE_RE = re.compile(r"^[a-z][a-z0-9_:-]{1,95}\Z")
_EVIDENCE_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/#@+=,-]{0,511}\Z")
_STRUCTURED_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/#@-]{2,255}\Z")
# Advisory lock namespace key for single-flight signal ticks in PostgreSQL.
TICK_ADVISORY_LOCK_ID = 0x5349474E414C5301


def new_case_ref() -> str:
    """Return a random, non-sequential opaque external case reference (grants no access)."""
    return f"SIG-{secrets.token_hex(6).upper()}"


def new_problem_ref() -> str:
    """Return a random, non-sequential opaque external problem reference."""
    return f"PRB-{secrets.token_hex(6).upper()}"


def new_occurrence_id() -> str:
    """Return a unique occurrence identifier so distinct incidents never collide."""
    return f"occ-{secrets.token_hex(8)}"


def new_case_id(signal_id: str, occurrence_id: str) -> str:
    """Build an internal case identifier bound to one signal and one occurrence."""
    return f"{signal_id}:{occurrence_id}"


def connect_ledger() -> psycopg.Connection[DictRow]:
    """Open a short-transaction PostgreSQL connection using LU_DRIVER_STATE_DSN."""
    try:
        return _driver_state_connect()
    except Exception as exc:
        raise LedgerUnavailableError("signal action ledger database is unavailable") from exc


def assert_opsec_clean(text: str, *, field_name: str, canaries: object = ()) -> str:
    """Verify ``text`` passes both opsec_scan and secret_redactor without modification."""
    if not isinstance(text, str) or not text.strip():
        raise OpsecRejectionError(f"{field_name} must be non-empty plain text")
    cleaned = " ".join(text.split())
    try:
        findings = scan_text(cleaned, field_path=field_name, canaries=canaries)
        redacted = redact_text(cleaned)
    except Exception as exc:
        raise OpsecRejectionError(f"{field_name} failed OPSEC/secret scan") from exc
    if findings or redacted != cleaned:
        raise OpsecRejectionError(
            f"{field_name} rejected by OPSEC/secret scanner (do not store secrets, paths, IPs, or host details)"
        )
    return cleaned


def _validate_reason_code(reason_code: str) -> str:
    if not isinstance(reason_code, str) or not _REASON_CODE_RE.fullmatch(reason_code):
        raise ValueError(f"invalid reason_code: {reason_code!r}")
    return reason_code


def _validate_evidence_ref(evidence_ref: str | None) -> str | None:
    if evidence_ref is None:
        return None
    if not isinstance(evidence_ref, str) or not _EVIDENCE_REF_RE.fullmatch(evidence_ref):
        raise ValueError(f"invalid evidence_ref: {evidence_ref!r}")
    return evidence_ref


def _utc(value: datetime | None) -> datetime:
    dt = value if value is not None else datetime.now(UTC)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def append_action(
    conn: psycopg.Connection[DictRow],
    *,
    case_id: str,
    case_ref: str,
    signal_id: str,
    subject: str,
    occurrence_id: str,
    event: str,
    actor: str,
    registry_version: str,
    reason_code: str,
    operation_key: str | None = None,
    evidence_ref: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    occurred_at: datetime | None = None,
) -> int:
    """Append one immutable row to ``driver_state.signal_action`` and return its ID."""
    if event not in LEDGER_EVENTS:
        raise ValueError(f"unsupported ledger event: {event!r}")
    if not actor or not actor.strip():
        raise ValueError("actor must be non-empty")
    _validate_reason_code(reason_code)
    _validate_evidence_ref(evidence_ref)
    ts = _utc(occurred_at)
    meta_json = json.dumps(dict(metadata or {}), sort_keys=True)
    try:
        row = conn.execute(
            """
            INSERT INTO driver_state.signal_action (
                case_id, case_ref, signal_id, subject, occurrence_id,
                event, actor, registry_version, reason_code, operation_key,
                evidence_ref, metadata, occurred_at
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)
            RETURNING id
            """,
            (
                case_id,
                case_ref,
                signal_id,
                subject,
                occurrence_id,
                event,
                actor.strip(),
                registry_version,
                reason_code,
                operation_key,
                evidence_ref,
                meta_json,
                ts,
            ),
        ).fetchone()
    except Exception as exc:
        raise LedgerUnavailableError(f"failed to append signal_action row ({event})") from exc
    if row is None:
        raise LedgerUnavailableError("signal_action insert returned no id")
    return cast(int, row["id"])


def claim_operation_intent(
    conn: psycopg.Connection[DictRow],
    *,
    case_id: str,
    case_ref: str,
    signal_id: str,
    subject: str,
    occurrence_id: str,
    actor: str,
    registry_version: str,
    reason_code: str,
    operation_key: str,
    evidence_ref: str | None = None,
    metadata: Mapping[str, Any] | None = None,
    occurred_at: datetime | None = None,
) -> int | None:
    """Atomically claim ``operation_key`` via an ``intent`` row.

    Returns the new row ID if this caller won the claim, or ``None`` if another runner
    or prior attempt already claimed ``operation_key`` (preventing duplicate execution).
    """
    if not operation_key or not operation_key.strip():
        raise ValueError("operation_key is required to claim an intent")
    _validate_reason_code(reason_code)
    _validate_evidence_ref(evidence_ref)
    ts = _utc(occurred_at)
    meta_json = json.dumps(dict(metadata or {}), sort_keys=True)
    try:
        row = conn.execute(
            """
            INSERT INTO driver_state.signal_action (
                case_id, case_ref, signal_id, subject, occurrence_id,
                event, actor, registry_version, reason_code, operation_key,
                evidence_ref, metadata, occurred_at
            )
            VALUES (%s, %s, %s, %s, %s, 'intent', %s, %s, %s, %s, %s, %s::jsonb, %s)
            ON CONFLICT (operation_key) DO NOTHING
            RETURNING id
            """,
            (
                case_id,
                case_ref,
                signal_id,
                subject,
                occurrence_id,
                actor.strip(),
                registry_version,
                reason_code,
                operation_key,
                evidence_ref,
                meta_json,
                ts,
            ),
        ).fetchone()
    except Exception as exc:
        raise LedgerUnavailableError("failed to claim operation intent") from exc
    return cast(int, row["id"]) if row is not None else None


def fetch_action_rows(
    conn: psycopg.Connection[DictRow],
    *,
    signal_id: str | None = None,
    case_id: str | None = None,
    subject: str | None = None,
) -> list[dict[str, Any]]:
    """Read action ledger rows in deterministic append order."""
    clauses: list[str] = []
    params: list[Any] = []
    if signal_id is not None:
        clauses.append("signal_id = %s")
        params.append(signal_id)
    if case_id is not None:
        clauses.append("case_id = %s")
        params.append(case_id)
    if subject is not None:
        clauses.append("subject = %s")
        params.append(subject)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    try:
        rows = conn.execute(
            f"""
            SELECT id, case_id, case_ref, signal_id, subject, occurrence_id,
                   event, actor, registry_version, reason_code, operation_key,
                   evidence_ref, metadata, occurred_at
            FROM driver_state.signal_action
            {where}
            ORDER BY id ASC
            """,
            params,
        ).fetchall()
    except Exception as exc:
        raise LedgerUnavailableError("failed to read signal_action ledger") from exc
    return [dict(r) for r in rows]


def reconstruct_cases_from_rows(rows: Sequence[Mapping[str, Any]]) -> dict[str, CaseState]:
    """Derive current case states solely from append-only ``signal_action`` rows."""
    by_case: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        by_case.setdefault(str(row["case_id"]), []).append(row)

    result: dict[str, CaseState] = {}
    for case_id, case_rows in by_case.items():
        first = case_rows[0]
        status = "open"
        first_observed_at = _utc(first["occurred_at"])
        owner: str | None = None
        ack_by: str | None = None
        ack_deadline: datetime | None = None
        acc_review_by: date | None = None
        acc_metric: str | None = None
        acc_threshold: float | None = None
        escalation_stage = 0
        failed_escalation_attempts = 0
        failed_by_stage: dict[int, int] = {}
        failed_events: list[tuple[int, datetime]] = []
        post_ack_escalated = False
        reopen_cycle_id = 0
        action_attempts = 0
        admission_holds = 0
        failed_verifications = 0
        last_acted_at: datetime | None = None
        last_attempt_at: datetime | None = None
        last_notified_at: datetime | None = None
        pending_intent_key: str | None = None
        observed_metric_name: str | None = None

        for row in case_rows:
            ev = str(row["event"])
            ts = _utc(row["occurred_at"])
            raw_meta = row.get("metadata")
            meta: Mapping[str, Any] = raw_meta if isinstance(raw_meta, Mapping) else {}
            if isinstance(meta.get("owner"), str):
                owner = meta["owner"]
            if ev == "observed":
                if status == "resolved":
                    status = "open"
                if isinstance(meta.get("metric_name"), str) and meta["metric_name"].strip():
                    observed_metric_name = meta["metric_name"].strip()
            elif ev == "intent":
                op_key = row.get("operation_key")
                if isinstance(op_key, str) and op_key.strip():
                    pending_intent_key = op_key
            elif ev == "reopened":
                status = "open"
                ack_by = None
                ack_deadline = None
                acc_review_by = None
                acc_metric = None
                acc_threshold = None
                escalation_stage = 0
                failed_escalation_attempts = 0
                failed_by_stage = {}
                failed_events = []
                post_ack_escalated = False
                row_id = row.get("id")
                reopen_cycle_id = int(row_id) if isinstance(row_id, int) and row_id > 0 else reopen_cycle_id + 1
            elif ev == "acknowledged":
                status = "acknowledged"
                ack_by = str(row["actor"])
                post_ack_escalated = False
                if isinstance(meta.get("follow_through_deadline_at"), str):
                    ack_deadline = _utc(datetime.fromisoformat(meta["follow_through_deadline_at"]))
            elif ev == "accepted":
                status = "accepted"
                if isinstance(meta.get("review_by"), str):
                    acc_review_by = date.fromisoformat(meta["review_by"])
                if isinstance(meta.get("return_metric"), str):
                    acc_metric = meta["return_metric"]
                if isinstance(meta.get("return_threshold"), (int, float)):
                    acc_threshold = float(meta["return_threshold"])
            elif ev == "resolved":
                status = "resolved"
                pending_intent_key = None
            elif ev == "acted":
                action_attempts += 1
                last_acted_at = ts
                last_attempt_at = ts
                pending_intent_key = None
            elif ev == "refused":
                # A confirmed admission hold did not start a repair. Keep its cooldown and
                # operation number, but reserve the attempt budget for actual work or failures.
                if first["signal_id"] == "green-checks" and row.get("reason_code") == "admission_held":
                    admission_holds += 1
                else:
                    action_attempts += 1
                last_attempt_at = ts
                pending_intent_key = None
            elif ev == "ambiguous":
                pending_intent_key = None
            elif ev == "verified":
                if meta.get("verified_ok") is False:
                    failed_verifications += 1
            elif ev == "escalated":
                # F10: only advance escalation_stage on accepted delivery; track failed attempts per stage & timestamp.
                stage = meta.get("stage")
                if meta.get("delivery_ok") is False:
                    failed_escalation_attempts += 1
                    if isinstance(stage, int):
                        failed_by_stage[stage] = failed_by_stage.get(stage, 0) + 1
                        failed_events.append((stage, ts))
                else:
                    if isinstance(stage, int):
                        escalation_stage = max(escalation_stage, stage)
                        failed_by_stage.pop(stage, None)
                        failed_events = [entry for entry in failed_events if entry[0] != stage]
                    else:
                        escalation_stage += 1
                    failed_escalation_attempts = 0
                    if str(row.get("reason_code") or "") == "ack_follow_through_expired":
                        post_ack_escalated = True
            elif ev == "notified":
                last_notified_at = ts

        last = case_rows[-1]
        result[case_id] = CaseState(
            case_id=case_id,
            case_ref=str(first["case_ref"]),
            signal_id=str(first["signal_id"]),
            subject=str(first["subject"]),
            occurrence_id=str(first["occurrence_id"]),
            status=status,
            first_observed_at=first_observed_at,
            last_event=str(last["event"]),
            last_event_at=_utc(last["occurred_at"]),
            owner=owner,
            acknowledged_by=ack_by,
            follow_through_deadline_at=ack_deadline,
            accepted_review_by=acc_review_by,
            accepted_return_metric=acc_metric,
            accepted_return_threshold=acc_threshold,
            escalation_stage=escalation_stage,
            failed_escalation_attempts=failed_escalation_attempts,
            failed_escalation_attempts_by_stage=tuple(sorted(failed_by_stage.items())),
            failed_escalation_events=tuple(failed_events),
            post_ack_escalated=post_ack_escalated,
            reopen_cycle_id=reopen_cycle_id,
            action_attempts=action_attempts,
            admission_holds=admission_holds,
            failed_verifications=failed_verifications,
            last_acted_at=last_acted_at,
            last_attempt_at=last_attempt_at,
            last_notified_at=last_notified_at,
            last_reason_code=str(last["reason_code"]) if last.get("reason_code") is not None else None,
            pending_intent_key=pending_intent_key,
            observed_metric_name=observed_metric_name,
        )
    return result


def active_case_for_subject(
    conn: psycopg.Connection[DictRow],
    *,
    signal_id: str,
    subject: str,
) -> CaseState | None:
    """Return the newest non-resolved case for ``(signal_id, subject)``, or None."""
    cases = reconstruct_cases_from_rows(fetch_action_rows(conn, signal_id=signal_id, subject=subject))
    active = [c for c in cases.values() if c.status != "resolved"]
    if not active:
        return None
    active.sort(key=lambda c: c.first_observed_at)
    return active[-1]


def list_open_cases(conn: psycopg.Connection[DictRow], *, signal_id: str | None = None) -> list[CaseState]:
    """Return all non-resolved cases reconstructed from the ledger."""
    cases = reconstruct_cases_from_rows(fetch_action_rows(conn, signal_id=signal_id))
    return sorted((c for c in cases.values() if c.status != "resolved"), key=lambda c: c.first_observed_at)


def is_circuit_tripped(conn: psycopg.Connection[DictRow], signal_id: str) -> bool:
    """Return True if the newest circuit event for ``signal_id`` is ``circuit_tripped``."""
    try:
        row = conn.execute(
            """
            SELECT event
            FROM driver_state.signal_action
            WHERE signal_id = %s AND event IN ('circuit_tripped', 'circuit_reset')
            ORDER BY id DESC
            LIMIT 1
            """,
            (signal_id,),
        ).fetchone()
    except Exception as exc:
        raise LedgerUnavailableError("failed to query circuit state") from exc
    return row is not None and str(row["event"]) == "circuit_tripped"


def count_actions_in_last_hour(
    conn: psycopg.Connection[DictRow],
    *,
    signal_id: str,
    now: datetime,
) -> int:
    """Count ``acted`` events for ``signal_id`` within the trailing 3600 seconds."""
    since = _utc(now) - timedelta(hours=1)
    try:
        row = conn.execute(
            """
            SELECT count(*) AS cnt
            FROM driver_state.signal_action
            WHERE signal_id = %s AND event = 'acted' AND occurred_at >= %s
            """,
            (signal_id, since),
        ).fetchone()
    except Exception as exc:
        raise LedgerUnavailableError("failed to count recent signal actions") from exc
    return int(row["cnt"]) if row is not None else 0


def trip_circuit(
    conn: psycopg.Connection[DictRow],
    *,
    case: CaseState,
    actor: str,
    registry_version: str,
    reason_code: str,
    evidence_ref: str | None = None,
    occurred_at: datetime | None = None,
) -> int:
    """Append a ``circuit_tripped`` event that demotes the signal to propose-only."""
    return append_action(
        conn,
        case_id=case.case_id,
        case_ref=case.case_ref,
        signal_id=case.signal_id,
        subject=case.subject,
        occurrence_id=case.occurrence_id,
        event="circuit_tripped",
        actor=actor,
        registry_version=registry_version,
        reason_code=reason_code,
        evidence_ref=evidence_ref,
        metadata={"demoted_to": "propose"},
        occurred_at=occurred_at,
    )


def reset_circuit(
    conn: psycopg.Connection[DictRow],
    *,
    spec: SignalSpec,
    actor: str,
    registry_version: str,
    reason_code: str = "owner_circuit_reset",
    evidence_ref: str | None = None,
    occurred_at: datetime | None = None,
) -> int:
    """Reset a tripped circuit breaker for ``spec``."""
    occ = new_occurrence_id()
    return append_action(
        conn,
        case_id=new_case_id(spec.id, occ),
        case_ref=new_case_ref(),
        signal_id=spec.id,
        subject="_circuit",
        occurrence_id=occ,
        event="circuit_reset",
        actor=actor,
        registry_version=registry_version,
        reason_code=reason_code,
        evidence_ref=evidence_ref,
        metadata={"owner": spec.owner},
        occurred_at=occurred_at,
    )


def acknowledge_case(
    conn: psycopg.Connection[DictRow],
    *,
    case_id: str,
    actor: str,
    follow_through_deadline_at: datetime,
    registry_version: str,
    reason_code: str = "operator_ack",
    evidence_ref: str | None = None,
    now: datetime | None = None,
) -> int:
    """Write an authenticated, case-bound ``acknowledged`` event with a follow-through deadline.

    Provider acceptance and ordinary email replies never stand in for this path.
    """
    current_time = _utc(now)
    deadline = _utc(follow_through_deadline_at)
    if not actor or not actor.strip():
        raise ValueError("authenticated actor is required for acknowledgement")
    if deadline <= current_time:
        raise ValueError("follow_through_deadline_at must be in the future")
    if deadline > current_time + timedelta(days=MAX_KNOWN_BUG_REVIEW_DAYS):
        raise ValueError(f"follow_through_deadline_at cannot exceed {MAX_KNOWN_BUG_REVIEW_DAYS} days")

    rows = fetch_action_rows(conn, case_id=case_id)
    cases = reconstruct_cases_from_rows(rows)
    case = cases.get(case_id)
    if case is None:
        raise ValueError(f"case not found: {case_id}")
    if case.status == "resolved":
        raise ValueError(f"cannot acknowledge already resolved case: {case_id}")

    return append_action(
        conn,
        case_id=case.case_id,
        case_ref=case.case_ref,
        signal_id=case.signal_id,
        subject=case.subject,
        occurrence_id=case.occurrence_id,
        event="acknowledged",
        actor=actor.strip(),
        registry_version=registry_version,
        reason_code=reason_code,
        evidence_ref=evidence_ref,
        metadata={
            "ack_actor": actor.strip(),
            "follow_through_deadline_at": deadline.isoformat(),
        },
        occurred_at=current_time,
    )


def accept_known_bug(
    conn: psycopg.Connection[DictRow],
    *,
    case_id: str,
    spec: SignalSpec,
    actor: str,
    owner: str,
    workaround: str,
    review_by: date,
    return_metric: str,
    return_threshold: float,
    registry_version: str,
    reason_code: str = "known_bug_accepted",
    evidence_ref: str | None = None,
    allowed_owners: frozenset[str] | None = None,
    today: date | None = None,
    now: datetime | None = None,
) -> int:
    """Record a #2897 Rules 4 & 5 ``accepted`` (known-bug) decision in the action ledger.

    Refuses learner-visible, security-sensitive, and lost-data signals unconditionally.
    Requires a workaround, registered owner, review_by <= 90 days, and return threshold.
    """
    if not spec.allows_known_bug_acceptance:
        raise KnownBugRefusedError(
            f"signal {spec.id!r} cannot be accepted as a known bug (#2897 Rule 5: "
            "learner-visible, security, and lost-data signals must always be fixed)"
        )
    owners = allowed_owners if allowed_owners is not None else registered_owner_lanes()
    if owner not in owners:
        raise KnownBugRefusedError(f"owner {owner!r} is not a registered lane")
    ref_day = today if today is not None else _utc(now).date()
    delta_days = (review_by - ref_day).days
    if delta_days < 1 or delta_days > MAX_KNOWN_BUG_REVIEW_DAYS:
        raise KnownBugRefusedError(
            f"review_by must be between 1 and {MAX_KNOWN_BUG_REVIEW_DAYS} days from {ref_day.isoformat()}"
        )
    if not return_metric or not return_metric.strip():
        raise KnownBugRefusedError("return_metric is required (#2897 Rule 4)")
    if isinstance(return_threshold, bool) or not isinstance(return_threshold, (int, float)) or not math.isfinite(return_threshold):
        raise KnownBugRefusedError("return_threshold must be a finite number (#2897 Rule 4)")
    clean_workaround = assert_opsec_clean(workaround, field_name="workaround")

    rows = fetch_action_rows(conn, case_id=case_id)
    cases = reconstruct_cases_from_rows(rows)
    case = cases.get(case_id)
    if case is None:
        raise ValueError(f"case not found: {case_id}")
    if case.signal_id != spec.id:
        raise ValueError(f"case {case_id} belongs to signal {case.signal_id!r}, not {spec.id!r}")
    if case.status == "resolved":
        raise ValueError(f"cannot accept already resolved case: {case_id}")
    # F15: bind return_metric to the numeric metric actually emitted by the case's detector.
    if case.observed_metric_name is None:
        raise KnownBugRefusedError(
            f"case {case_id} has no measured numeric metric; cannot bind automatic return_threshold (#2897 Rule 4)"
        )
    if return_metric.strip() != case.observed_metric_name:
        raise KnownBugRefusedError(
            f"return_metric {return_metric.strip()!r} does not match case metric {case.observed_metric_name!r}"
        )

    return append_action(
        conn,
        case_id=case.case_id,
        case_ref=case.case_ref,
        signal_id=case.signal_id,
        subject=case.subject,
        occurrence_id=case.occurrence_id,
        event="accepted",
        actor=actor.strip(),
        registry_version=registry_version,
        reason_code=reason_code,
        evidence_ref=evidence_ref,
        metadata={
            "owner": owner,
            "workaround": clean_workaround,
            "review_by": review_by.isoformat(),
            "return_metric": return_metric.strip(),
            "return_threshold": float(return_threshold),
        },
        occurred_at=_utc(now),
    )


def open_problem(
    conn: psycopg.Connection[DictRow],
    *,
    summary: str,
    owner_lane: str,
    gap_class: str,
    actor: str,
    signal_id: str | None = None,
    allowed_owners: frozenset[str] | None = None,
    occurred_at: datetime | None = None,
) -> tuple[str, str, int]:
    """Open an owner-raised problem in ``driver_state.signal_problem_event``."""
    clean_summary = assert_opsec_clean(summary, field_name="summary")
    if len(clean_summary) > 240:
        raise ValueError("problem summary must be at most 240 characters")
    owners = allowed_owners if allowed_owners is not None else registered_owner_lanes()
    if owner_lane not in owners:
        raise ValueError(f"owner_lane {owner_lane!r} is not a registered lane")
    if gap_class not in PROBLEM_GAP_CLASSES:
        raise ValueError(f"gap_class must be one of {sorted(PROBLEM_GAP_CLASSES)}")
    if not actor or not actor.strip():
        raise ValueError("actor must be non-empty")

    problem_id = f"prob-{secrets.token_hex(6)}"
    problem_ref = new_problem_ref()
    ts = _utc(occurred_at)
    try:
        row = conn.execute(
            """
            INSERT INTO driver_state.signal_problem_event (
                problem_id, problem_ref, event, summary, owner_lane,
                gap_class, signal_id, actor, occurred_at
            )
            VALUES (%s, %s, 'opened', %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (problem_id, problem_ref, clean_summary, owner_lane, gap_class, signal_id, actor.strip(), ts),
        ).fetchone()
    except Exception as exc:
        raise LedgerUnavailableError("failed to open owner-raised problem") from exc
    if row is None:
        raise LedgerUnavailableError("signal_problem_event insert returned no id")
    return problem_id, problem_ref, cast(int, row["id"])


def close_problem(
    conn: psycopg.Connection[DictRow],
    *,
    problem_id: str,
    registry: SignalRegistry,
    signal_id: str,
    cause_fix_ref: str,
    replay_test_ref: str,
    control_check_ref: str,
    action_ledger_id: int,
    actor: str,
    occurred_at: datetime | None = None,
) -> int:
    """Enforce the no-exception owner-problem closure gate (AC-06, Council Astra Condition 1).

    Requires ALL of:
    - Existing open problem in ``driver_state.signal_problem_event``
    - Verified cause fix reference at the affected surface
    - Registered signal in ``signals.yaml`` with a real importable detector and coded (non-manual) handler
    - Replay test reference proving the missed state triggers the detector
    - Healthy control check reference proving clean state does not trigger
    - An actual ``driver_state.signal_action`` row for ``signal_id`` demonstrating handler outcome/verification
    """
    if not actor or not actor.strip():
        raise ClosureGateError("actor is required to close a problem")
    for label, ref in (
        ("cause_fix_ref", cause_fix_ref),
        ("replay_test_ref", replay_test_ref),
        ("control_check_ref", control_check_ref),
    ):
        if not isinstance(ref, str) or not _STRUCTURED_REF_RE.fullmatch(ref.strip()):
            raise ClosureGateError(f"missing or malformed {label}: closure requires structured proof reference")

    spec = registry.by_id(signal_id)
    if spec is None:
        raise ClosureGateError(f"signal {signal_id!r} is not registered in signals.yaml")
    if spec.manual_handler or not spec.detector:
        raise ClosureGateError(
            f"signal {signal_id!r} uses a manual placeholder; closure requires a registered detector and coded handler"
        )
    # Verify both detector and handler actually import and are callable.
    try:
        resolve_callable(spec.detector)
        resolve_callable(spec.handler)
    except Exception as exc:
        raise ClosureGateError(f"signal {signal_id!r} detector/handler is not executable: {exc}") from exc

    # Verify the problem exists and is not already closed.
    try:
        prob_rows = conn.execute(
            """
            SELECT id, problem_ref, event, summary, owner_lane, gap_class, signal_id
            FROM driver_state.signal_problem_event
            WHERE problem_id = %s
            ORDER BY id ASC
            """,
            (problem_id,),
        ).fetchall()
    except Exception as exc:
        raise LedgerUnavailableError("failed to query signal_problem_event") from exc
    if not prob_rows:
        raise ClosureGateError(f"problem not found: {problem_id}")
    if str(prob_rows[-1]["event"]) == "closed":
        raise ClosureGateError(f"problem {problem_id} is already closed")
    # F14: if a signal was attached when opening the problem, closure evidence MUST match it.
    recorded_signals = [
        str(r["signal_id"]).strip()
        for r in prob_rows
        if r.get("signal_id") is not None and str(r["signal_id"]).strip()
    ]
    if recorded_signals and recorded_signals[0] != signal_id:
        raise ClosureGateError(
            f"problem {problem_id} is bound to signal {recorded_signals[0]!r}; "
            f"cannot close with signal {signal_id!r}"
        )

    # Verify the referenced action_ledger_id exists, matches signal_id, and proves handler execution + verification.
    try:
        action_row = conn.execute(
            """
            SELECT id, case_id, signal_id, occurrence_id, event, metadata
            FROM driver_state.signal_action
            WHERE id = %s
            """,
            (action_ledger_id,),
        ).fetchone()
    except Exception as exc:
        raise LedgerUnavailableError("failed to verify action_ledger_id") from exc
    if action_row is None:
        raise ClosureGateError(f"action_ledger_id {action_ledger_id} does not exist in driver_state.signal_action")
    if str(action_row["signal_id"]) != signal_id:
        raise ClosureGateError(
            f"action_ledger_id {action_ledger_id} belongs to signal {action_row['signal_id']!r}, not {signal_id!r}"
        )
    if str(action_row["event"]) not in {"acted", "verified", "resolved"}:
        raise ClosureGateError(
            f"action_ledger_id {action_ledger_id} has event {action_row['event']!r}; "
            "closure requires a verified handler outcome (acted, verified, or resolved)"
        )
    # F14: require an actual handler execution ('acted') on the same case & occurrence,
    # followed by an explicit successful verification ('verified' with verified_ok=true or 'resolved').
    try:
        acted_row = conn.execute(
            """
            SELECT id
            FROM driver_state.signal_action
            WHERE case_id = %s AND signal_id = %s AND occurrence_id = %s AND event = 'acted'
            ORDER BY id ASC
            LIMIT 1
            """,
            (action_row["case_id"], signal_id, action_row["occurrence_id"]),
        ).fetchone()
    except Exception as exc:
        raise LedgerUnavailableError("failed to verify handler execution evidence") from exc
    if acted_row is None:
        raise ClosureGateError(
            f"case {action_row['case_id']} has no handler execution ('acted') row in driver_state.signal_action; "
            "observe-only clearance cannot close an owner-raised problem"
        )
    try:
        verified_row = conn.execute(
            """
            SELECT id
            FROM driver_state.signal_action
            WHERE case_id = %s AND signal_id = %s AND occurrence_id = %s
              AND id > %s
              AND event IN ('verified', 'resolved')
              AND COALESCE((metadata->>'verified_ok')::boolean, true) = true
            LIMIT 1
            """,
            (action_row["case_id"], signal_id, action_row["occurrence_id"], acted_row["id"]),
        ).fetchone()
    except Exception as exc:
        raise LedgerUnavailableError("failed to verify case verification evidence") from exc
    if verified_row is None:
        raise ClosureGateError(
            f"case {action_row['case_id']} has no post-action verified outcome row in driver_state.signal_action; "
            "acknowledgement, accepted risk, or unverified action cannot close a problem"
        )

    first_prob = prob_rows[0]
    ts = _utc(occurred_at)
    try:
        row = conn.execute(
            """
            INSERT INTO driver_state.signal_problem_event (
                problem_id, problem_ref, event, summary, owner_lane, gap_class,
                signal_id, cause_fix_ref, replay_test_ref, control_check_ref,
                action_ledger_id, actor, occurred_at
            )
            VALUES (%s, %s, 'closed', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (
                problem_id,
                str(first_prob["problem_ref"]),
                str(first_prob["summary"]),
                str(first_prob["owner_lane"]),
                first_prob["gap_class"],
                signal_id,
                cause_fix_ref.strip(),
                replay_test_ref.strip(),
                control_check_ref.strip(),
                action_ledger_id,
                actor.strip(),
                ts,
            ),
        ).fetchone()
    except Exception as exc:
        raise LedgerUnavailableError("failed to record problem closure") from exc
    if row is None:
        raise LedgerUnavailableError("signal_problem_event close insert returned no id")
    return cast(int, row["id"])


def list_problems(conn: psycopg.Connection[DictRow]) -> list[dict[str, Any]]:
    """Return latest state per owner-raised problem reconstructed from ``signal_problem_event``."""
    try:
        rows = conn.execute(
            """
            SELECT id, problem_id, problem_ref, event, summary, owner_lane, gap_class,
                   signal_id, cause_fix_ref, replay_test_ref, control_check_ref,
                   action_ledger_id, actor, occurred_at
            FROM driver_state.signal_problem_event
            ORDER BY id ASC
            """
        ).fetchall()
    except Exception as exc:
        raise LedgerUnavailableError("failed to list owner-raised problems") from exc
    latest: dict[str, dict[str, Any]] = {}
    for row in rows:
        latest[str(row["problem_id"])] = dict(row)
    return list(latest.values())
