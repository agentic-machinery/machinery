"""Deterministic, non-LLM 5-minute signal handler loop (AC-02, AC-03, AC-05, AC-07).

Safety controls enforced on every tick:
- Single-flight host FileLock plus PostgreSQL ``pg_try_advisory_lock``.
- Hard wall-clock tick deadline (< 5 minutes) and per-detector execution deadline.
- Consecutive-tick hysteresis before opening a case; ``UNKNOWN`` never clears an open case.
- Parent notification inhibition (tracking continues; children reassess when parent clears).
- Atomic ``operation_key`` intent fencing committed before handler execution.
- Per-signal circuit breaking on handler exceptions, timeouts, or verification failures.
- Global observe-only kill switch and per-tick / per-hour action caps.
- Fail-closed Postgres-unavailable path with bounded local cooldown emergency notice.
- External empty HEAD/GET dead-man heartbeat pinged only after a clean tick.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import TimeoutError as FuturesTimeoutError
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any

from filelock import FileLock
from filelock import Timeout as FileLockTimeout

from lu_machinery.common import json_depth
from lu_machinery.fleet_comms.authority import DURABLE_CTO_RECIPIENT
from lu_machinery.signals.ledger import (
    TICK_ADVISORY_LOCK_ID,
    active_case_for_subject,
    append_action,
    claim_operation_intent,
    connect_ledger,
    count_actions_in_last_hour,
    is_circuit_tripped,
    list_open_cases,
    new_case_id,
    new_case_ref,
    new_occurrence_id,
    trip_circuit,
)
from lu_machinery.signals.notify import (
    HEARTBEAT_TIMEOUT_S,
    BotGatewayNotifier,
    DeliveryReceipt,
    EscalationDecision,
    FleetCommsNotifier,
    FleetNotifier,
    HelperNotifier,
    OwnerNotifier,
    StandaloneEmailNotifier,
    evaluate_escalation,
    evaluate_stall,
    ping_external_heartbeat,
    render_opaque_external_alert,
    resolve_lane_recipient,
)
from lu_machinery.signals.registry import resolve_callable
from lu_machinery.signals.types import (
    ALLOWED_ACT_HANDLERS,
    CHECK_HANDLER,
    SLICE1_FORBIDDEN_ACT_PREFIXES,
    SLICE1_FORBIDDEN_ACT_SIGNALS,
    CaseState,
    DetectorOutput,
    HandlerOutcome,
    LedgerUnavailableError,
    ReadingStatus,
    SignalReading,
    SignalRegistry,
    SignalSpec,
    StallLadder,
)
from lu_machinery.state_paths import state_root

if TYPE_CHECKING:
    import psycopg
    from psycopg.rows import DictRow

OBSERVE_ONLY_ENV = "LU_SIGNALS_OBSERVE_ONLY"
STATE_DIR_ENV = "LU_SIGNALS_STATE_DIR"
_JSON_MAX_DEPTH = 16


@dataclass(frozen=True)
class TickSummary:
    """Structured outcome of one ``signals tick`` invocation."""

    status: str  # "ok" | "already_running" | "ledger_unavailable" | "deadline_exceeded"
    started_at: str
    finished_at: str
    evaluated_signals: int = 0
    cases_opened: int = 0
    cases_resolved: int = 0
    cases_reopened: int = 0
    actions_executed: int = 0
    escalations_sent: int = 0
    circuits_tripped: int = 0
    unknown_sources: int = 0
    heartbeat_ok: bool | None = None
    heartbeat_detail: str | None = None
    emergency_alert_sent: bool = False
    notes: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "evaluated_signals": self.evaluated_signals,
            "cases_opened": self.cases_opened,
            "cases_resolved": self.cases_resolved,
            "cases_reopened": self.cases_reopened,
            "actions_executed": self.actions_executed,
            "escalations_sent": self.escalations_sent,
            "circuits_tripped": self.circuits_tripped,
            "unknown_sources": self.unknown_sources,
            "heartbeat_ok": self.heartbeat_ok,
            "heartbeat_detail": self.heartbeat_detail,
            "emergency_alert_sent": self.emergency_alert_sent,
            "notes": list(self.notes),
        }


def default_state_dir() -> Path:
    override = os.environ.get(STATE_DIR_ENV, "").strip()
    if override:
        return Path(override)
    return state_root() / "signals"


def _atomic_write_json(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, sort_keys=True)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _read_json_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        parsed = json_depth.loads(path.read_text(encoding="utf-8"), max_depth=_JSON_MAX_DEPTH)
    except Exception:
        return {}
    return dict(parsed) if isinstance(parsed, Mapping) else {}


def _send_ledger_unavailable_emergency(
    *,
    state_dir: Path,
    cooldown_s: int,
    now: datetime,
    owner_notifier: OwnerNotifier,
) -> bool:
    """Rate-limited opaque emergency notice when PostgreSQL ledger is unreachable (Neon C3)."""
    cooldown_file = state_dir / "direct_alert_cooldown.json"
    state = _read_json_dict(cooldown_file)
    last_raw = state.get("last_sent_ts")
    if isinstance(last_raw, (int, float)) and (now.timestamp() - float(last_raw)) < cooldown_s:
        return False

    case_ref = new_case_ref()
    alert = render_opaque_external_alert(
        level="act-now",
        opaque_category="availability",
        case_ref=case_ref,
        occurred_at=now,
    )
    receipt = owner_notifier.send(
        alert=alert,
        case_ref=case_ref,
        idempotency_key=f"ledger-down:{int(now.timestamp()) // max(cooldown_s, 1)}",
    )
    if receipt.ok:
        _atomic_write_json(
            cooldown_file,
            {"last_sent_ts": now.timestamp(), "last_case_ref": case_ref, "receipt": receipt.receipt_id},
        )
        return True
    return False


def _topological_signals(specs: tuple[SignalSpec, ...]) -> list[SignalSpec]:
    """Order parent signals before child signals so parent inhibition sees current state."""
    by_id = {s.id: s for s in specs}
    ordered: list[SignalSpec] = []
    visited: set[str] = set()

    def visit(spec: SignalSpec) -> None:
        if spec.id in visited:
            return
        if spec.parent and spec.parent in by_id:
            visit(by_id[spec.parent])
        visited.add(spec.id)
        ordered.append(spec)

    for s in specs:
        visit(s)
    return ordered


def _run_with_timeout(fn: Callable[[], Any], timeout_s: float) -> Any:
    """Run ``fn`` in a daemon thread with a real non-blocking wall-clock deadline."""
    if timeout_s <= 0:
        raise FuturesTimeoutError("signal callable exceeded deadline")
    result_box: list[Any] = []
    error_box: list[BaseException] = []

    def _target() -> None:
        try:
            result_box.append(fn())
        except BaseException as exc:
            error_box.append(exc)

    worker = threading.Thread(target=_target, daemon=True)
    worker.start()
    worker.join(timeout=timeout_s)
    if worker.is_alive():
        raise FuturesTimeoutError("signal callable exceeded deadline")
    if error_box:
        raise error_box[0]
    return result_box[0]


def _is_observe_only(registry: SignalRegistry, *, observe_only: bool) -> bool:
    if observe_only or registry.global_mode == "observe":
        return True
    env_flag = os.environ.get(OBSERVE_ONLY_ENV, "").strip().lower()
    return env_flag in {"1", "true", "yes", "on"}


def _effective_mode(spec: SignalSpec, *, global_observe: bool, circuit_open: bool) -> str:
    if global_observe or spec.manual_handler:
        return "observe"
    if circuit_open:
        # F9: an open circuit demotes 'act' to 'propose' and suppresses 'propose' handler calls
        # (detection and escalation remain active until circuit-reset).
        return "propose" if spec.mode == "act" else "observe"
    if spec.mode == "act" and (
        spec.id in SLICE1_FORBIDDEN_ACT_SIGNALS
        or any(spec.handler.startswith(p) for p in SLICE1_FORBIDDEN_ACT_PREFIXES)
        or spec.handler not in ALLOWED_ACT_HANDLERS
    ):
        return "propose"
    return spec.mode


def _send_escalation(
    *,
    conn: psycopg.Connection[DictRow],
    spec: SignalSpec,
    case: CaseState,
    decision_stage: int,
    decision_target: str,
    decision_reason: str,
    missed_target: bool,
    registry_version: str,
    now: datetime,
    fleet_notifier: FleetNotifier,
    owner_notifier: OwnerNotifier,
    timeout_s: float,
) -> bool:
    """Deliver one bounded escalation step and append ``escalated`` + ``notified`` rows."""
    # F18: include the durable reopened event ID so reopened cases get a fresh key, while keeping
    # the key stable across retries for the same stage within that cycle so Fleet Comms deduplicates.
    cycle_part = f":ro{case.reopen_cycle_id}" if case.reopen_cycle_id > 0 else ""
    idempotency_key = f"signal-esc:{case.case_id}{cycle_part}:s{decision_stage}"
    # F7: end any open read transaction before blocking network delivery.
    conn.commit()

    def _deliver() -> DeliveryReceipt:
        if decision_target == "owner_channel":
            alert = render_opaque_external_alert(
                level=spec.level,
                opaque_category=spec.opaque_category,
                case_ref=case.case_ref,
                occurred_at=now,
            )
            return owner_notifier.send(
                alert=alert,
                case_ref=case.case_ref,
                idempotency_key=idempotency_key,
            )
        channel, recipient = (
            ("cto", "claude-cto") if decision_target == "cto" else resolve_lane_recipient(spec.owner)
        )
        body = (
            f"[signal-escalation:{spec.id}] case={case.case_ref} stage={decision_stage} "
            f"level={spec.level} owner={spec.owner} subject={case.subject} reason={decision_reason}\n"
            f"Runbook: {spec.runbook}\n"
            f"Acknowledge: .venv/bin/python -I -m lu_machinery.signals ack --case-id {case.case_id} "
            "--actor <lane> --deadline <ISO-UTC> --reason escalation_ack"
        )
        return fleet_notifier.send(
            recipient=recipient,
            channel=channel,
            body=body,
            idempotency_key=idempotency_key,
            correlation_id=f"signal:{case.case_id}",
        )

    delivery_outcome = "failed"
    try:
        receipt = _run_with_timeout(_deliver, timeout_s)
        delivery_outcome = "accepted" if receipt.ok else "failed"
    except FuturesTimeoutError:
        delivery_outcome = "unknown"
        receipt = DeliveryReceipt(
            ok=False,
            channel="owner-email" if decision_target == "owner_channel" else "fleet-comms",
            recipient="owner" if decision_target == "owner_channel" else spec.owner,
            receipt_id=None,
            error="escalation_delivery_timeout",
        )
    except Exception as exc:
        delivery_outcome = "failed"
        receipt = DeliveryReceipt(
            ok=False,
            channel="owner-email" if decision_target == "owner_channel" else "fleet-comms",
            recipient="owner" if decision_target == "owner_channel" else spec.owner,
            receipt_id=None,
            error=f"escalation_delivery_error:{type(exc).__name__}",
        )

    append_action(
        conn,
        case_id=case.case_id,
        case_ref=case.case_ref,
        signal_id=spec.id,
        subject=case.subject,
        occurrence_id=case.occurrence_id,
        event="escalated",
        actor="signal-loop",
        registry_version=registry_version,
        reason_code=decision_reason,
        evidence_ref=receipt.receipt_id or receipt.error,
        metadata={
            "stage": decision_stage,
            "target": decision_target,
            "missed_target": missed_target,
            "delivery_ok": receipt.ok,
            "delivery_outcome": delivery_outcome,
            "idempotency_key": idempotency_key,
        },
        occurred_at=now,
    )
    if receipt.ok:
        append_action(
            conn,
            case_id=case.case_id,
            case_ref=case.case_ref,
            signal_id=spec.id,
            subject=case.subject,
            occurrence_id=case.occurrence_id,
            event="notified",
            actor="signal-loop",
            registry_version=registry_version,
            reason_code="provider_accepted",
            evidence_ref=receipt.receipt_id,
            metadata={
                "channel": receipt.channel,
                "recipient": receipt.recipient,
                "stage": decision_stage,
                "failed_closed": receipt.failed_closed,
            },
            occurred_at=now,
        )
    conn.commit()
    return bool(receipt.ok)


@dataclass(frozen=True)
class _DueStall:
    """One stalled case whose next ladder step is due, and the seat that step goes to."""

    case: CaseState
    decision: EscalationDecision
    channel: str
    recipient: str


def _due_stall(
    spec: SignalSpec, case: CaseState, detail: Mapping[str, Any], ladder: StallLadder, now: datetime,
) -> _DueStall | None:
    decision = evaluate_stall(spec=spec, case=case, ladder=ladder, now=now)
    if not decision.should_notify:
        return None
    if decision.target in {"helper", "owner_channel"}:
        return _DueStall(case, decision, decision.target, decision.target)
    owner = detail.get("owner") or resolve_lane_recipient(spec.owner)[1]
    recipient = owner
    if decision.target == "deputy":
        # The deputy is never the seat the owner step already told.
        lanes = (resolve_lane_recipient(ladder.deputy)[1], resolve_lane_recipient(ladder.cto_deputy)[1])
        recipient = next((seat for seat in (detail.get("deputy"), *lanes) if seat and seat != owner), owner)
    channel = "cto" if recipient == DURABLE_CTO_RECIPIENT else "fleet-comms"  # not-a-parameter: Fleet channel names
    return _DueStall(case, decision, channel, recipient)


def _send_stall_steps(
    *,
    conn: psycopg.Connection[DictRow],
    spec: SignalSpec,
    due: list[_DueStall],
    ladder: StallLadder,
    registry: SignalRegistry,
    now: datetime,
    fleet_notifier: FleetNotifier,
    helper_notifier: HelperNotifier,
    owner_notifier: OwnerNotifier,
    remaining_s: Callable[[], float],
) -> tuple[int, bool]:
    """Send one message per step and recipient, whatever the number of stalls, and record it on every case.

    Returns the accepted deliveries and whether the tick deadline left some unsent.
    """
    groups: dict[tuple[int, str, str], list[_DueStall]] = {}
    for item in due:
        groups.setdefault((item.decision.stage, item.channel, item.recipient), []).append(item)
    sent = 0
    for (stage, channel, recipient), items in sorted(groups.items()):
        budget = min(registry.detector_deadline_s, remaining_s())
        if budget <= 0:
            return sent, True
        cases = [item.case for item in items]
        decision = items[0].decision
        batch = ",".join(f"{case.case_id}:{case.reopen_cycle_id}" for case in cases)
        key = f"signal-stall:{spec.id}:s{stage}:{hashlib.sha256(batch.encode()).hexdigest()[:32]}"
        ack = (
            ".venv/bin/python -I -m lu_machinery.signals ack --case-id <case> --actor <lane> "
            "--deadline <ISO-UTC> --reason lane_triage"
        )
        lines = [
            f"[signal-stall:{spec.id}] {len(cases)} stalled, step {decision.target}. Runbook: {spec.runbook}",
            "Move each one, or acknowledge it with the time you will have moved it:",
            ack,
            *(f"- {case.subject} | since {case.first_observed_at:%Y-%m-%dT%H:%MZ} | case {case.case_id}" for case in cases),
        ]

        def deliver(
            target: str = decision.target, channel: str = channel, recipient: str = recipient,
            first: CaseState = cases[0], body: str = "\n".join(lines), key: str = key, budget: float = budget,
        ) -> DeliveryReceipt:
            if target == "helper":
                return helper_notifier.send(bot=ladder.helper, body=body, idempotency_key=key, timeout_s=budget)
            if target == "owner_channel":
                alert = render_opaque_external_alert(
                    level=spec.level, opaque_category=spec.opaque_category, case_ref=first.case_ref, occurred_at=now,
                )
                return owner_notifier.send(alert=alert, case_ref=first.case_ref, idempotency_key=key)
            return fleet_notifier.send(
                recipient=recipient, channel=channel, body=body, idempotency_key=key, correlation_id=f"signal:{spec.id}",
            )

        # End any open read transaction before blocking network delivery.
        conn.commit()
        try:
            receipt = _run_with_timeout(deliver, budget)
        except FuturesTimeoutError:  # every sender turns its own errors into a failed receipt
            receipt = DeliveryReceipt(False, channel, recipient, None, error="stall_delivery_timeout")
        for case in cases:
            append = partial(
                append_action, conn, case_id=case.case_id, case_ref=case.case_ref, signal_id=spec.id,
                subject=case.subject, occurrence_id=case.occurrence_id, actor="signal-loop",
                registry_version=registry.version_sha256, evidence_ref=receipt.receipt_id or receipt.error,
                occurred_at=now,
            )
            append(event="escalated", reason_code=decision.reason_code, metadata={
                "stage": stage, "target": decision.target, "recipient": receipt.recipient, "delivery_ok": receipt.ok,
                "idempotency_key": key,
            })
            if receipt.ok:
                append(event="notified", reason_code="provider_accepted", metadata={
                    "channel": receipt.channel, "recipient": receipt.recipient, "stage": stage,
                })
        conn.commit()
        sent += bool(receipt.ok)
    return sent, False


def _with_unreadable_source(output: DetectorOutput, open_cases: list[CaseState]) -> DetectorOutput:
    """An alarm that cannot see is itself a stall: open a case for the source and leave the others as they are."""
    return replace(
        output,
        source_unknown=False,
        readings=(
            *(
                SignalReading(case.subject, ReadingStatus.UNKNOWN, "source_unreadable")
                for case in open_cases if case.subject != "_source"
            ),
            SignalReading(
                "_source", ReadingStatus.BREACHED, "source_unreadable",
                evidence_ref=output.readings[0].evidence_ref or output.unknown_reason,
            ),
        ),
    )


def run_tick(
    registry: SignalRegistry,
    *,
    conn_factory: Callable[[], psycopg.Connection[DictRow]] = connect_ledger,
    state_dir: Path | None = None,
    observe_only: bool = False,
    fleet_notifier: FleetNotifier | None = None,
    owner_notifier: OwnerNotifier | None = None,
    helper_notifier: HelperNotifier | None = None,
    heartbeat_fn: Callable[[], tuple[bool, str]] | None = None,
    detector_overrides: Mapping[str, Callable[..., DetectorOutput]] | None = None,
    handler_overrides: Mapping[str, Callable[..., HandlerOutcome]] | None = None,
    now_fn: Callable[[], datetime] = lambda: datetime.now(UTC),
    monotonic_fn: Callable[[], float] = time.monotonic,
) -> TickSummary:
    """Execute one bounded, single-flight signal handling tick."""
    started = now_fn().astimezone(UTC)
    t0 = monotonic_fn()
    sdir = state_dir if state_dir is not None else default_state_dir()
    sdir.mkdir(parents=True, exist_ok=True)
    lock_path = sdir / "tick.lock"
    hysteresis_path = sdir / "hysteresis.json"

    fleet = fleet_notifier if fleet_notifier is not None else FleetCommsNotifier()
    owner_channel = owner_notifier if owner_notifier is not None else StandaloneEmailNotifier()
    helper = helper_notifier if helper_notifier is not None else BotGatewayNotifier()

    file_lock = FileLock(str(lock_path), timeout=0)
    try:
        file_lock.acquire(blocking=False)
    except FileLockTimeout:
        return TickSummary(
            status="already_running",
            started_at=started.isoformat(),
            finished_at=now_fn().astimezone(UTC).isoformat(),
            notes=("host_file_lock_held",),
        )

    try:
        try:
            conn = conn_factory()
        except Exception:
            sent = _send_ledger_unavailable_emergency(
                state_dir=sdir,
                cooldown_s=registry.direct_alert_cooldown_s,
                now=now_fn().astimezone(UTC),
                owner_notifier=owner_channel,
            )
            return TickSummary(
                status="ledger_unavailable",
                started_at=started.isoformat(),
                finished_at=now_fn().astimezone(UTC).isoformat(),
                emergency_alert_sent=sent,
                notes=("ledger_connect_failed_no_actions_taken",),
            )

        advisory_acquired = False
        try:
            lock_row = conn.execute(
                "SELECT pg_try_advisory_lock(%s) AS locked",
                (TICK_ADVISORY_LOCK_ID,),
            ).fetchone()
            # F7: commit immediately so the session-scoped advisory lock stays held
            # without leaving an idle transaction open across detector/notifier waits.
            conn.commit()
            advisory_acquired = bool(lock_row and lock_row["locked"])
            if not advisory_acquired:
                return TickSummary(
                    status="already_running",
                    started_at=started.isoformat(),
                    finished_at=now_fn().astimezone(UTC).isoformat(),
                    notes=("pg_advisory_lock_held",),
                )

            hysteresis_state = _read_json_dict(hysteresis_path)
            global_observe = _is_observe_only(registry, observe_only=observe_only)
            evaluated = 0
            opened = 0
            resolved = 0
            reopened = 0
            actions_executed = 0
            escalations_sent = 0
            circuits_tripped = 0
            unknown_sources = 0
            notes: list[str] = []
            breached_signal_ids: set[str] = set()
            deadline_hit = False

            def _remaining_s() -> float:
                return registry.tick_deadline_s - (monotonic_fn() - t0)

            for spec in _topological_signals(registry.signals):
                remaining = _remaining_s()
                if remaining <= 0:
                    deadline_hit = True
                    notes.append(f"tick_deadline_exceeded_before:{spec.id}")
                    break

                if spec.detector is None:
                    continue

                evaluated += 1
                # F7: ensure no read transaction from the prior signal stays open
                # across module import (resolve_callable) or detector I/O.
                conn.commit()
                detector_fn = (
                    detector_overrides[spec.id]
                    if detector_overrides and spec.id in detector_overrides
                    else resolve_callable(spec.detector)
                )
                det_timeout = min(registry.detector_deadline_s, remaining)
                try:
                    det_call: Callable[[], DetectorOutput] = partial(
                        detector_fn,
                        spec,
                        now=now_fn().astimezone(UTC),
                        thresholds=registry.thresholds,
                    )
                    output: DetectorOutput = _run_with_timeout(det_call, det_timeout)
                except FuturesTimeoutError:
                    output = DetectorOutput(
                        signal_id=spec.id,
                        readings=(
                            SignalReading(
                                subject="_source",
                                status=ReadingStatus.UNKNOWN,
                                reason_code="detector_timeout",
                                observed_at=now_fn().astimezone(UTC),
                            ),
                        ),
                        source_unknown=True,
                        unknown_reason="detector_timeout",
                    )
                except Exception:
                    output = DetectorOutput(
                        signal_id=spec.id,
                        readings=(
                            SignalReading(
                                subject="_source",
                                status=ReadingStatus.UNKNOWN,
                                reason_code="detector_error",
                                observed_at=now_fn().astimezone(UTC),
                            ),
                        ),
                        source_unknown=True,
                        unknown_reason="detector_error",
                    )

                now = now_fn().astimezone(UTC)
                open_cases = list_open_cases(conn, signal_id=spec.id)
                open_subjects = {c.subject for c in open_cases}
                prefix = f"{spec.id}::"
                ladder = registry.stall_ladder if spec.level == "stalled" else None
                due_stalls: list[_DueStall] = []
                if spec.handler == CHECK_HANDLER:
                    for reading in output.readings:
                        if cover := reading.detail.get("cover"):
                            primary, worker = cover
                            run = [reading.detail["run"], reading.detail["attempt"]]
                            append_action(
                                conn, case_id=primary.case_id, case_ref=primary.case_ref, signal_id=spec.id,
                                subject=primary.subject, occurrence_id=primary.occurrence_id, event="verified",
                                actor="signal-loop", registry_version=registry.version_sha256,
                                reason_code="workflow_covered", evidence_ref=reading.evidence_ref,
                                metadata={"worker": worker, "workflows": {reading.subject: run}}, occurred_at=now,
                            )
                    conn.commit()
                if (ladder is not None or spec.handler == CHECK_HANDLER) and output.source_unknown:
                    unknown_sources += 1
                    output = _with_unreadable_source(output, open_cases)

                elif spec.handler == CHECK_HANDLER and any(
                    r.reason_code == "check_unavailable" and r.subject.count(":") == 1 for r in output.readings
                ):
                    # Keep healthy sources actionable when only part of the forge cannot be read.
                    unknown_sources += 1
                    blind = SignalReading("_source", ReadingStatus.BREACHED, "source_unreadable", observed_at=now)
                    output = replace(output, readings=(*output.readings, blind))

                # UNKNOWN is NEVER CLEAR: keep all open cases open, take no action,
                # and (F11) reset pre-opening hysteresis streaks so non-consecutive breaches cannot open a case.
                if output.source_unknown or all(r.status is ReadingStatus.UNKNOWN for r in output.readings):
                    unknown_sources += 1
                    reason = output.unknown_reason or "source_unreadable"
                    for key in list(hysteresis_state.keys()):
                        if key.startswith(prefix) and key[len(prefix) :] not in open_subjects:
                            hysteresis_state.pop(key, None)
                    for existing in open_cases:
                        if existing.last_event != "observed" or existing.last_reason_code != "source_unreadable":
                            append_action(
                                conn,
                                case_id=existing.case_id,
                                case_ref=existing.case_ref,
                                signal_id=spec.id,
                                subject=existing.subject,
                                occurrence_id=existing.occurrence_id,
                                event="observed",
                                actor="signal-loop",
                                registry_version=registry.version_sha256,
                                reason_code="source_unreadable",
                                metadata={"unknown_reason": reason},
                                occurred_at=now,
                            )
                    conn.commit()
                    continue

                breached_by_subject = {
                    r.subject: r for r in output.readings if r.status is ReadingStatus.BREACHED
                }
                unknown_by_subject = {
                    r.subject: r for r in output.readings if r.status is ReadingStatus.UNKNOWN
                }
                # Without measurements the detector cannot name the open shares. Other breaches still count.
                if spec.id == "telemetry-completeness" and (missing := unknown_by_subject.get("_source")) is not None:
                    for subject in open_subjects:
                        if subject.startswith("unknown-share:") and subject not in breached_by_subject:
                            unknown_by_subject.setdefault(subject, missing)
                if breached_by_subject:
                    breached_signal_ids.add(spec.id)

                parent_inhibited = bool(spec.parent and spec.parent in breached_signal_ids)

                # Clear subjects that are no longer breached AND NOT individually UNKNOWN (F16).
                for existing in open_cases:
                    if existing.subject in unknown_by_subject:
                        unk_reading = unknown_by_subject[existing.subject]
                        if existing.last_event != "observed" or existing.last_reason_code != "source_unreadable":
                            append_action(
                                conn,
                                case_id=existing.case_id,
                                case_ref=existing.case_ref,
                                signal_id=spec.id,
                                subject=existing.subject,
                                occurrence_id=existing.occurrence_id,
                                event="observed",
                                actor="signal-loop",
                                registry_version=registry.version_sha256,
                                reason_code="source_unreadable",
                                evidence_ref=unk_reading.evidence_ref,
                                metadata={"unknown_reason": unk_reading.reason_code},
                                occurred_at=now,
                            )
                            conn.commit()
                        continue
                    if existing.subject not in breached_by_subject:
                        hysteresis_state.pop(f"{spec.id}::{existing.subject}", None)
                        append_action(
                            conn,
                            case_id=existing.case_id,
                            case_ref=existing.case_ref,
                            signal_id=spec.id,
                            subject=existing.subject,
                            occurrence_id=existing.occurrence_id,
                            event="verified",
                            actor="signal-loop",
                            registry_version=registry.version_sha256,
                            reason_code="signal_cleared",
                            metadata={"verified_ok": True},
                            occurred_at=now,
                        )
                        append_action(
                            conn,
                            case_id=existing.case_id,
                            case_ref=existing.case_ref,
                            signal_id=spec.id,
                            subject=existing.subject,
                            occurrence_id=existing.occurrence_id,
                            event="resolved",
                            actor="signal-loop",
                            registry_version=registry.version_sha256,
                            reason_code="verified_clear",
                            occurred_at=now,
                        )
                        conn.commit()
                        resolved += 1

                # Reset hysteresis streaks for subjects that cleared or went UNKNOWN before opening a case.
                for key in list(hysteresis_state.keys()):
                    if key.startswith(prefix):
                        subj = key[len(prefix) :]
                        if subj not in breached_by_subject:
                            hysteresis_state.pop(key, None)

                # Process each breached subject, enforcing the tick deadline per subject (F6).
                for subject, reading in sorted(breached_by_subject.items()):
                    if _remaining_s() <= 0:
                        deadline_hit = True
                        notes.append(f"tick_deadline_exceeded_during:{spec.id}:{subject}")
                        break

                    h_key = f"{spec.id}::{subject}"
                    streak = int(hysteresis_state.get(h_key, 0)) + 1
                    hysteresis_state[h_key] = streak

                    case = active_case_for_subject(conn, signal_id=spec.id, subject=subject)
                    if case is None:
                        minimum = spec.hysteresis.min_consecutive_ticks
                        if spec.handler == CHECK_HANDLER and subject == "_source":
                            minimum = 3  # not-a-parameter: #3791 three consecutive unreadable ticks
                        if streak < minimum:
                            continue
                        occ_id = new_occurrence_id()
                        case_id = new_case_id(spec.id, occ_id)
                        case_ref = new_case_ref()
                        obs_meta: dict[str, Any] = {"owner": reading.detail.get("owner") or spec.owner, "streak": streak}
                        if reading.metric_name:
                            obs_meta["metric_name"] = reading.metric_name
                        append_action(
                            conn,
                            case_id=case_id,
                            case_ref=case_ref,
                            signal_id=spec.id,
                            subject=subject,
                            occurrence_id=occ_id,
                            event="observed",
                            actor="signal-loop",
                            registry_version=registry.version_sha256,
                            reason_code="inhibited_by_parent" if parent_inhibited else reading.reason_code,
                            evidence_ref=reading.evidence_ref,
                            metadata=obs_meta,
                            occurred_at=now,
                        )
                        conn.commit()
                        opened += 1
                        case = active_case_for_subject(conn, signal_id=spec.id, subject=subject)
                        if case is None:
                            continue
                    elif case.status == "accepted":
                        # #2897 Rule 4 & F15: reopen on review_by expiry OR when the exact bound metric exceeds threshold.
                        should_reopen = False
                        reopen_reason = "known_bug_review_due"
                        if case.accepted_review_by is not None and now.date() >= case.accepted_review_by:
                            should_reopen = True
                            reopen_reason = "known_bug_review_due"
                        elif (
                            case.accepted_return_threshold is not None
                            and case.accepted_return_metric is not None
                            and reading.metric_name == case.accepted_return_metric
                            and reading.metric_value is not None
                            and reading.metric_value > case.accepted_return_threshold
                        ):
                            should_reopen = True
                            reopen_reason = "known_bug_return_limit_exceeded"
                        if should_reopen:
                            append_action(
                                conn,
                                case_id=case.case_id,
                                case_ref=case.case_ref,
                                signal_id=spec.id,
                                subject=subject,
                                occurrence_id=case.occurrence_id,
                                event="reopened",
                                actor="signal-loop",
                                registry_version=registry.version_sha256,
                                reason_code=reopen_reason,
                                evidence_ref=reading.evidence_ref,
                                metadata={
                                    "metric_name": reading.metric_name,
                                    "metric_value": reading.metric_value,
                                    "return_threshold": case.accepted_return_threshold,
                                },
                                occurred_at=now,
                            )
                            conn.commit()
                            reopened += 1
                            case = active_case_for_subject(conn, signal_id=spec.id, subject=subject)
                            if case is None:
                                continue

                    # Parent inhibition suppresses redundant notifications/actions only; case stays tracked.
                    if parent_inhibited:
                        continue

                    # Post-action verification check on subsequent ticks.
                    if (
                        case.last_acted_at is not None
                        and (now - case.last_acted_at).total_seconds() >= spec.verify.clears_within_s
                        and case.last_event in {"acted", "notified"}
                    ):
                        append_action(
                            conn,
                            case_id=case.case_id,
                            case_ref=case.case_ref,
                            signal_id=spec.id,
                            subject=subject,
                            occurrence_id=case.occurrence_id,
                            event="verified",
                            actor="signal-loop",
                            registry_version=registry.version_sha256,
                            reason_code="verify_window_expired_still_breached",
                            metadata={"verified_ok": False},
                            occurred_at=now,
                        )
                        conn.commit()
                        case = active_case_for_subject(conn, signal_id=spec.id, subject=subject)
                        if case is None:
                            continue
                        trip_threshold = 1 if spec.mode == "act" else 2
                        if case.failed_verifications >= trip_threshold and not is_circuit_tripped(conn, spec.id):
                            trip_circuit(
                                conn,
                                case=case,
                                actor="signal-loop",
                                registry_version=registry.version_sha256,
                                reason_code="circuit_tripped_failed_verifications",
                                occurred_at=now,
                            )
                            conn.commit()
                            circuits_tripped += 1

                    # Handler execution (observe | propose | act) with operation-key fencing & circuit breaker.
                    circuit_open = is_circuit_tripped(conn, spec.id)
                    eff_mode = _effective_mode(spec, global_observe=global_observe, circuit_open=circuit_open)
                    last_attempt = case.last_attempt_at or case.last_acted_at

                    if (
                        eff_mode in {"propose", "act"}
                        and reading.actionable
                        and not (spec.handler == CHECK_HANDLER and subject == "_source" and case.last_acted_at)
                        and (spec.mode != "act" or eff_mode == "act")
                        and case.status == "open"
                        and spec.egress_owner == "signal-loop"
                        and actions_executed < registry.max_actions_per_tick
                        and (case.action_attempts < spec.limits.attempts or (
                            spec.handler == CHECK_HANDLER and case.action_attempts == spec.limits.attempts
                            and reading.detail.get("handoff_due") is True
                        ))
                        and count_actions_in_last_hour(conn, signal_id=spec.id, now=now)
                        < spec.limits.max_actions_per_hour
                        and (last_attempt is None or (now - last_attempt).total_seconds() >= spec.limits.cooldown_s)
                    ):
                        rem_handler = _remaining_s()
                        if rem_handler <= 0:
                            deadline_hit = True
                            notes.append(f"tick_deadline_exceeded_before_handler:{spec.id}:{subject}")
                            break
                        operation = case.action_attempts + case.admission_holds + 1
                        op_key = f"{spec.id}:{case.occurrence_id}:{eff_mode}:a{operation}"
                        intent_id = claim_operation_intent(
                            conn,
                            case_id=case.case_id,
                            case_ref=case.case_ref,
                            signal_id=spec.id,
                            subject=subject,
                            occurrence_id=case.occurrence_id,
                            actor="signal-loop",
                            registry_version=registry.version_sha256,
                            reason_code=f"intent_{eff_mode}",
                            operation_key=op_key,
                            evidence_ref=reading.evidence_ref,
                            metadata={"mode": eff_mode, "attempt": operation},
                            occurred_at=now,
                        )
                        # Commit intent BEFORE running handler (write-before-act + F7 short transaction).
                        conn.commit()
                        if intent_id is None:
                            if case.pending_intent_key == op_key:
                                append_action(
                                    conn,
                                    case_id=case.case_id,
                                    case_ref=case.case_ref,
                                    signal_id=spec.id,
                                    subject=subject,
                                    occurrence_id=case.occurrence_id,
                                    event="ambiguous",
                                    actor="signal-loop",
                                    registry_version=registry.version_sha256,
                                    reason_code="prior_intent_unreconciled",
                                    metadata={"operation_key": op_key},
                                    occurred_at=now,
                                )
                                conn.commit()
                        else:
                            handler_fn = (
                                handler_overrides[spec.id]
                                if handler_overrides and spec.id in handler_overrides
                                else resolve_callable(spec.handler)
                            )
                            try:
                                handler_call: Callable[[], HandlerOutcome] = partial(
                                    handler_fn,
                                    spec=spec,
                                    case=case,
                                    reading=reading,
                                    operation_key=op_key,
                                    fleet_notifier=fleet,
                                )
                                outcome: HandlerOutcome = _run_with_timeout(
                                    handler_call,
                                    min(registry.detector_deadline_s, rem_handler),
                                )
                            except FuturesTimeoutError:
                                append_action(
                                    conn,
                                    case_id=case.case_id,
                                    case_ref=case.case_ref,
                                    signal_id=spec.id,
                                    subject=subject,
                                    occurrence_id=case.occurrence_id,
                                    event="ambiguous",
                                    actor="signal-loop",
                                    registry_version=registry.version_sha256,
                                    reason_code="handler_timeout",
                                    occurred_at=now,
                                )
                                trip_circuit(
                                    conn,
                                    case=case,
                                    actor="signal-loop",
                                    registry_version=registry.version_sha256,
                                    reason_code="circuit_tripped_handler_timeout",
                                    occurred_at=now,
                                )
                                conn.commit()
                                circuits_tripped += 1
                            except Exception as exc:
                                append_action(
                                    conn,
                                    case_id=case.case_id,
                                    case_ref=case.case_ref,
                                    signal_id=spec.id,
                                    subject=subject,
                                    occurrence_id=case.occurrence_id,
                                    event="refused",
                                    actor="signal-loop",
                                    registry_version=registry.version_sha256,
                                    reason_code="handler_exception",
                                    metadata={"error_type": type(exc).__name__},
                                    occurred_at=now,
                                )
                                trip_circuit(
                                    conn,
                                    case=case,
                                    actor="signal-loop",
                                    registry_version=registry.version_sha256,
                                    reason_code="circuit_tripped_handler_exception",
                                    occurred_at=now,
                                )
                                conn.commit()
                                circuits_tripped += 1
                            else:
                                event_name = outcome.status if outcome.status in {"acted", "refused", "ambiguous"} else "acted"
                                append_action(
                                    conn,
                                    case_id=case.case_id,
                                    case_ref=case.case_ref,
                                    signal_id=spec.id,
                                    subject=subject,
                                    occurrence_id=case.occurrence_id,
                                    event=event_name,
                                    actor="signal-loop",
                                    registry_version=registry.version_sha256,
                                    reason_code=outcome.reason_code,
                                    evidence_ref=outcome.evidence_ref,
                                    metadata=outcome.metadata,
                                    occurred_at=now,
                                )
                                # The action assigns a repair. Its receipt verifies that handoff, while
                                # only a later clear observation can resolve the underlying incident.
                                if spec.handler == CHECK_HANDLER and event_name == "acted" and outcome.evidence_ref:
                                    append_action(
                                        conn, case_id=case.case_id, case_ref=case.case_ref, signal_id=spec.id,
                                        subject=subject, occurrence_id=case.occurrence_id, event="verified",
                                        actor="signal-loop", registry_version=registry.version_sha256,
                                        reason_code=outcome.reason_code, evidence_ref=outcome.evidence_ref,
                                        metadata={"verified_ok": True}, occurred_at=now,
                                    )
                                if outcome.destination_receipt:
                                    append_action(
                                        conn,
                                        case_id=case.case_id,
                                        case_ref=case.case_ref,
                                        signal_id=spec.id,
                                        subject=subject,
                                        occurrence_id=case.occurrence_id,
                                        event="notified",
                                        actor="signal-loop",
                                        registry_version=registry.version_sha256,
                                        reason_code="handler_notified",
                                        evidence_ref=outcome.destination_receipt,
                                        metadata=outcome.metadata,
                                        occurred_at=now,
                                    )
                                conn.commit()
                                if event_name == "acted":
                                    actions_executed += 1

                    # Re-read case and evaluate escalation schedule (bounded by remaining tick budget).
                    case = active_case_for_subject(conn, signal_id=spec.id, subject=subject)
                    conn.commit()
                    if case is not None and not global_observe and ladder is not None:
                        if (stall := _due_stall(spec, case, reading.detail, ladder, now)) is not None:
                            due_stalls.append(stall)
                    elif case is not None and not global_observe and spec.egress_owner == "signal-loop":
                        esc = evaluate_escalation(spec=spec, case=case, now=now)
                        if esc.should_notify:
                            rem_esc = _remaining_s()
                            if rem_esc <= 0:
                                deadline_hit = True
                                notes.append(f"tick_deadline_exceeded_before_escalation:{spec.id}:{subject}")
                                break
                            if _send_escalation(
                                conn=conn,
                                spec=spec,
                                case=case,
                                decision_stage=esc.stage,
                                decision_target=esc.target,
                                decision_reason=esc.reason_code,
                                missed_target=esc.missed_target,
                                registry_version=registry.version_sha256,
                                now=now,
                                fleet_notifier=fleet,
                                owner_notifier=owner_channel,
                                timeout_s=min(registry.detector_deadline_s, rem_esc),
                            ):
                                escalations_sent += 1

                if due_stalls and ladder is not None and not deadline_hit:
                    stalls_sent, deadline_hit = _send_stall_steps(
                        conn=conn, spec=spec, due=due_stalls, ladder=ladder, registry=registry, now=now,
                        fleet_notifier=fleet, helper_notifier=helper, owner_notifier=owner_channel,
                        remaining_s=_remaining_s,
                    )
                    escalations_sent += stalls_sent
                    if deadline_hit:
                        notes.append(f"tick_deadline_exceeded_before_escalation:{spec.id}")

                if deadline_hit:
                    break

            # F7: end any read transaction left by the final signal before fsync/rename or heartbeat I/O.
            conn.commit()
            _atomic_write_json(hysteresis_path, hysteresis_state)

            # F6: enforce remaining tick budget before, during, and through heartbeat completion.
            deadline_at = t0 + registry.tick_deadline_s
            rem_hb = 0.0
            if not deadline_hit:
                rem_hb = _remaining_s()
                if rem_hb <= 0:
                    deadline_hit = True
                    notes.append("tick_deadline_exceeded_before_heartbeat")

            if deadline_hit:
                return TickSummary(
                    status="deadline_exceeded",
                    started_at=started.isoformat(),
                    finished_at=now_fn().astimezone(UTC).isoformat(),
                    evaluated_signals=evaluated,
                    cases_opened=opened,
                    cases_resolved=resolved,
                    cases_reopened=reopened,
                    actions_executed=actions_executed,
                    escalations_sent=escalations_sent,
                    circuits_tripped=circuits_tripped,
                    unknown_sources=unknown_sources,
                    heartbeat_ok=False,
                    heartbeat_detail="skipped_deadline_exceeded",
                    notes=tuple(notes),
                )

            hb_call: Callable[[], tuple[bool, str]] = (
                heartbeat_fn
                if heartbeat_fn is not None
                else partial(
                    ping_external_heartbeat,
                    timeout_s=min(HEARTBEAT_TIMEOUT_S, rem_hb),
                    deadline_monotonic=deadline_at,
                    monotonic_fn=monotonic_fn,
                )
            )
            try:
                hb_ok, hb_detail = _run_with_timeout(hb_call, rem_hb)
            except FuturesTimeoutError:
                notes.append("tick_deadline_exceeded_during_heartbeat")
                return TickSummary(
                    status="deadline_exceeded",
                    started_at=started.isoformat(),
                    finished_at=now_fn().astimezone(UTC).isoformat(),
                    evaluated_signals=evaluated,
                    cases_opened=opened,
                    cases_resolved=resolved,
                    cases_reopened=reopened,
                    actions_executed=actions_executed,
                    escalations_sent=escalations_sent,
                    circuits_tripped=circuits_tripped,
                    unknown_sources=unknown_sources,
                    heartbeat_ok=False,
                    heartbeat_detail="heartbeat_deadline_exceeded",
                    notes=tuple(notes),
                )

            if _remaining_s() <= 0 or hb_detail == "heartbeat_deadline_exceeded":
                notes.append("tick_deadline_exceeded_during_heartbeat")
                return TickSummary(
                    status="deadline_exceeded",
                    started_at=started.isoformat(),
                    finished_at=now_fn().astimezone(UTC).isoformat(),
                    evaluated_signals=evaluated,
                    cases_opened=opened,
                    cases_resolved=resolved,
                    cases_reopened=reopened,
                    actions_executed=actions_executed,
                    escalations_sent=escalations_sent,
                    circuits_tripped=circuits_tripped,
                    unknown_sources=unknown_sources,
                    heartbeat_ok=False,
                    heartbeat_detail="heartbeat_deadline_exceeded",
                    notes=tuple(notes),
                )

            return TickSummary(
                status="ok",
                started_at=started.isoformat(),
                finished_at=now_fn().astimezone(UTC).isoformat(),
                evaluated_signals=evaluated,
                cases_opened=opened,
                cases_resolved=resolved,
                cases_reopened=reopened,
                actions_executed=actions_executed,
                escalations_sent=escalations_sent,
                circuits_tripped=circuits_tripped,
                unknown_sources=unknown_sources,
                heartbeat_ok=hb_ok,
                heartbeat_detail=hb_detail,
                notes=tuple(notes),
            )
        except LedgerUnavailableError:
            sent = _send_ledger_unavailable_emergency(
                state_dir=sdir,
                cooldown_s=registry.direct_alert_cooldown_s,
                now=now_fn().astimezone(UTC),
                owner_notifier=owner_channel,
            )
            return TickSummary(
                status="ledger_unavailable",
                started_at=started.isoformat(),
                finished_at=now_fn().astimezone(UTC).isoformat(),
                emergency_alert_sent=sent,
                notes=("ledger_write_failed_no_actions_taken",),
            )
        finally:
            if advisory_acquired:
                with contextlib.suppress(Exception):
                    conn.execute("SELECT pg_advisory_unlock(%s)", (TICK_ADVISORY_LOCK_ID,))
                    conn.commit()
            with contextlib.suppress(Exception):
                conn.close()
    finally:
        file_lock.release()
