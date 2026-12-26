"""End-to-end integration tests for the bounded signal loop, hysteresis, parent inhibition, circuit breaker, DB-down cooldown, and CLI (#3112)."""

from __future__ import annotations

import json
import threading
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest
from filelock import FileLock
from psycopg.rows import dict_row

from lu_machinery.signals import cli
from lu_machinery.signals.ledger import (
    accept_known_bug,
    active_case_for_subject,
    fetch_action_rows,
    is_circuit_tripped,
    reset_circuit,
)
from lu_machinery.signals.loop import TickSummary, run_tick
from lu_machinery.signals.notify import DeliveryReceipt, RenderedExternalAlert
from lu_machinery.signals.registry import load_registry
from lu_machinery.signals.types import (
    DetectorOutput,
    HandlerOutcome,
    LedgerUnavailableError,
    ReadingStatus,
    SignalReading,
    SignalRegistry,
    SignalSpec,
)
from tests.signals.test_ledger_postgres import signals_pg  # noqa: F401


class _FakeFleetNotifier:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def send(
        self,
        *,
        recipient: str,
        channel: str,
        body: str,
        idempotency_key: str,
        correlation_id: str,
    ) -> DeliveryReceipt:
        self.sent.append({
            "recipient": recipient,
            "channel": channel,
            "body": body,
            "idempotency_key": idempotency_key,
            "correlation_id": correlation_id,
        })
        return DeliveryReceipt(
            ok=True,
            channel=f"fleet-comms:{channel}",
            recipient=recipient,
            receipt_id=f"msg-{len(self.sent)}",
        )


class _FakeOwnerNotifier:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    def send(
        self,
        *,
        alert: RenderedExternalAlert,
        case_ref: str,
        idempotency_key: str,
    ) -> DeliveryReceipt:
        self.sent.append({
            "subject": alert.subject,
            "body": alert.body,
            "case_ref": case_ref,
            "idempotency_key": idempotency_key,
            "failed_closed": alert.failed_closed,
        })
        return DeliveryReceipt(
            ok=True,
            channel="owner-email",
            recipient="owner",
            receipt_id=f"email-{len(self.sent)}",
            failed_closed=alert.failed_closed,
        )


def _slice1_registry(*signal_ids: str) -> SignalRegistry:
    full = load_registry(check_imports=False, check_runbooks=False)
    selected = tuple(s for s in full.signals if s.id in set(signal_ids))
    return replace(full, signals=selected)


def _conn_factory(dsn: str):
    return lambda: psycopg.connect(dsn, row_factory=dict_row)


def test_hysteresis_propose_idempotency_unknown_stays_open_and_verified_resolve(
    signals_pg: dict[str, str],  # noqa: F811
    tmp_path: Path,
) -> None:
    """Defect class: 1-tick blip causes churn, repeat ticks duplicate proposals, or UNKNOWN falsely clears a case (AC-02, AC-03)."""
    reg = _slice1_registry("monitor-api-unhealthy", "telemetry-completeness")
    fleet = _FakeFleetNotifier()
    owner = _FakeOwnerNotifier()
    heartbeats: list[bool] = []
    state_dir = tmp_path / "sigstate"
    t0 = datetime(2026, 12, 20, 20, 0, tzinfo=UTC)

    def clear_monitor(spec: SignalSpec, **_kw: Any) -> DetectorOutput:
        return DetectorOutput(
            spec.id, (SignalReading("monitor-api", ReadingStatus.CLEAR, "monitor_healthy"),)
        )

    def breached_telemetry(spec: SignalSpec, **_kw: Any) -> DetectorOutput:
        return DetectorOutput(
            spec.id,
            (
                SignalReading(
                    "unknown-share:lead_time_p50_s",
                    ReadingStatus.BREACHED,
                    "telemetry_unknown_share_high",
                    evidence_ref="api:process-report:lead_time_p50_s",
                    metric_name="unknown_share:lead_time_p50_s",
                    metric_value=0.20,
                ),
            ),
        )

    def unknown_telemetry(spec: SignalSpec, **_kw: Any) -> DetectorOutput:
        return DetectorOutput(
            spec.id,
            (SignalReading("_source", ReadingStatus.UNKNOWN, "monitor_telemetry_unreachable"),),
            source_unknown=True,
            unknown_reason="monitor_telemetry_unreachable",
        )

    def clear_telemetry(spec: SignalSpec, **_kw: Any) -> DetectorOutput:
        return DetectorOutput(
            spec.id, (SignalReading("_all", ReadingStatus.CLEAR, "telemetry_complete"),)
        )

    # Tick 1: first breach stays below hysteresis (min_consecutive_ticks=2) -> 0 cases opened, 0 actions.
    s1 = run_tick(
        reg,
        conn_factory=_conn_factory(signals_pg["service_dsn"]),
        state_dir=state_dir,
        fleet_notifier=fleet,
        owner_notifier=owner,
        heartbeat_fn=lambda: (heartbeats.append(True) or True, "heartbeat_ok:200"),
        detector_overrides={"monitor-api-unhealthy": clear_monitor, "telemetry-completeness": breached_telemetry},
        now_fn=lambda: t0,
    )
    assert s1.status == "ok"
    assert s1.cases_opened == 0
    assert s1.actions_executed == 0
    assert len(fleet.sent) == 0
    assert len(heartbeats) == 1

    # Tick 2: second consecutive breach opens case and executes propose handler ONCE.
    s2 = run_tick(
        reg,
        conn_factory=_conn_factory(signals_pg["service_dsn"]),
        state_dir=state_dir,
        fleet_notifier=fleet,
        owner_notifier=owner,
        heartbeat_fn=lambda: (heartbeats.append(True) or True, "heartbeat_ok:200"),
        detector_overrides={"monitor-api-unhealthy": clear_monitor, "telemetry-completeness": breached_telemetry},
        now_fn=lambda: t0 + timedelta(minutes=5),
    )
    assert s2.status == "ok"
    assert s2.cases_opened == 1
    assert s2.actions_executed == 1
    assert len(fleet.sent) == 1

    # Tick 3 (within cooldown): double-execution idempotency -> 0 duplicate proposals!
    s3 = run_tick(
        reg,
        conn_factory=_conn_factory(signals_pg["service_dsn"]),
        state_dir=state_dir,
        fleet_notifier=fleet,
        owner_notifier=owner,
        heartbeat_fn=lambda: (heartbeats.append(True) or True, "heartbeat_ok:200"),
        detector_overrides={"monitor-api-unhealthy": clear_monitor, "telemetry-completeness": breached_telemetry},
        now_fn=lambda: t0 + timedelta(minutes=10),
    )
    assert s3.status == "ok"
    assert s3.cases_opened == 0
    assert s3.actions_executed == 0
    assert len(fleet.sent) == 1

    # Tick 4: source becomes UNKNOWN -> case MUST remain OPEN (never falsely cleared!).
    s4 = run_tick(
        reg,
        conn_factory=_conn_factory(signals_pg["service_dsn"]),
        state_dir=state_dir,
        fleet_notifier=fleet,
        owner_notifier=owner,
        heartbeat_fn=lambda: (heartbeats.append(True) or True, "heartbeat_ok:200"),
        detector_overrides={"monitor-api-unhealthy": clear_monitor, "telemetry-completeness": unknown_telemetry},
        now_fn=lambda: t0 + timedelta(minutes=15),
    )
    assert s4.status == "ok"
    assert s4.unknown_sources == 1
    assert s4.cases_resolved == 0
    with psycopg.connect(signals_pg["service_dsn"], row_factory=dict_row) as conn:
        active = active_case_for_subject(
            conn, signal_id="telemetry-completeness", subject="unknown-share:lead_time_p50_s"
        )
        assert active is not None and active.status == "open"

    # Tick 5: source returns CLEAR -> case is verified and resolved!
    s5 = run_tick(
        reg,
        conn_factory=_conn_factory(signals_pg["service_dsn"]),
        state_dir=state_dir,
        fleet_notifier=fleet,
        owner_notifier=owner,
        heartbeat_fn=lambda: (heartbeats.append(True) or True, "heartbeat_ok:200"),
        detector_overrides={"monitor-api-unhealthy": clear_monitor, "telemetry-completeness": clear_telemetry},
        now_fn=lambda: t0 + timedelta(minutes=20),
    )
    assert s5.status == "ok"
    assert s5.cases_resolved == 1
    with psycopg.connect(signals_pg["service_dsn"], row_factory=dict_row) as conn:
        assert (
            active_case_for_subject(
                conn, signal_id="telemetry-completeness", subject="unknown-share:lead_time_p50_s"
            )
            is None
        )
        events = [r["event"] for r in fetch_action_rows(conn, signal_id="telemetry-completeness")]
        assert "observed" in events
        assert "intent" in events
        assert "acted" in events
        assert "notified" in events
        assert "verified" in events
        assert "resolved" in events


@pytest.mark.parametrize(
    ("age", "reason"),
    [
        pytest.param(timedelta(minutes=18), "monitor_health_stale", id="stale-replay"),
        pytest.param(None, "monitor_health_checked_at_invalid", id="null-timestamp"),
    ],
)
def test_untrusted_monitor_success_cannot_resolve_outage_until_fresh_check(
    signals_pg: dict[str, str],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    age: timedelta | None,
    reason: str,
) -> None:
    reg = _slice1_registry("monitor-api-unhealthy")
    connect = _conn_factory(signals_pg["service_dsn"])
    now = datetime(2026, 12, 20, 20, 0, tzinfo=UTC)
    fleet = _FakeFleetNotifier()
    owner = _FakeOwnerNotifier()

    def tick(status: str, checked_at: str | None) -> TickSummary:
        nonlocal now
        payload = {"status": status, "checked_at": checked_at, "started_at": "2026-12-01T00:00:00+00:00"}
        monkeypatch.setattr("lu_machinery.signals.detectors.alerts.default_json_fetcher", lambda *_: payload)
        summary = run_tick(
            reg,
            conn_factory=connect,
            state_dir=tmp_path,
            fleet_notifier=fleet,
            owner_notifier=owner,
            heartbeat_fn=lambda: (True, "heartbeat_ok:200"),
            now_fn=lambda: now,
        )
        assert summary.status == "ok"
        now += timedelta(minutes=1)
        return summary

    # Explicit failures still count towards hysteresis even with an old timestamp.
    old = (now - timedelta(hours=1)).isoformat()
    assert tick("degraded", old).cases_opened == 0
    assert tick("degraded", old).cases_opened == 1
    replay = tick("ok", (now - age).isoformat() if age is not None else None)
    assert replay.cases_resolved == 0
    assert replay.unknown_sources == 1
    with connect() as conn:
        case = active_case_for_subject(conn, signal_id="monitor-api-unhealthy", subject="monitor-api")
        assert case is not None and case.status == "open"
        rows = fetch_action_rows(conn, signal_id="monitor-api-unhealthy")
        assert rows[-1]["metadata"]["unknown_reason"] == reason

    for invalid in ("bad", "2026-12-20T20:06:00"):
        assert tick("ok", invalid).unknown_sources == 1
    for age_s in (121, -301):
        checked = now - timedelta(seconds=age_s)
        assert tick("ok", checked.isoformat()).unknown_sources == 1

    # The registered 120-second limit includes its endpoint.
    fresh = tick("ok", (now - timedelta(seconds=120)).isoformat())
    assert fresh.cases_resolved == 1
    with connect() as conn:
        events = [row["event"] for row in fetch_action_rows(conn, signal_id="monitor-api-unhealthy")]
        assert events[-2:] == ["verified", "resolved"]


def test_parent_inhibition_suppresses_child_notifications_until_parent_recovers(
    signals_pg: dict[str, str],  # noqa: F811
    tmp_path: Path,
) -> None:
    """Defect class: Monitor outage floods child alerts instead of inhibiting notifications and reassessing on recovery (Council Astra C3)."""
    reg = _slice1_registry("monitor-api-unhealthy", "telemetry-completeness")
    # Set hysteresis=1 so parent + child evaluate immediately.
    reg = replace(
        reg,
        signals=tuple(replace(s, hysteresis=replace(s.hysteresis, min_consecutive_ticks=1)) for s in reg.signals),
    )
    fleet = _FakeFleetNotifier()
    owner = _FakeOwnerNotifier()
    state_dir = tmp_path / "inhibit"
    t0 = datetime(2026, 12, 20, 20, 0, tzinfo=UTC)

    def breached_monitor(spec: SignalSpec, **_kw: Any) -> DetectorOutput:
        return DetectorOutput(spec.id, (SignalReading("monitor-api", ReadingStatus.BREACHED, "monitor_health_unreachable"),))

    def clear_monitor(spec: SignalSpec, **_kw: Any) -> DetectorOutput:
        return DetectorOutput(spec.id, (SignalReading("monitor-api", ReadingStatus.CLEAR, "monitor_healthy"),))

    def breached_telemetry(spec: SignalSpec, **_kw: Any) -> DetectorOutput:
        return DetectorOutput(
            spec.id, (SignalReading("missing-source:rework_after_merge", ReadingStatus.BREACHED, "telemetry_measure_missing_source"),)
        )

    # Tick 1: parent breached -> child case is opened (tracked!) but child does NOT send notification/proposal.
    s1 = run_tick(
        reg,
        conn_factory=_conn_factory(signals_pg["service_dsn"]),
        state_dir=state_dir,
        fleet_notifier=fleet,
        owner_notifier=owner,
        heartbeat_fn=lambda: (True, "heartbeat_ok:200"),
        detector_overrides={"monitor-api-unhealthy": breached_monitor, "telemetry-completeness": breached_telemetry},
        now_fn=lambda: t0,
    )
    assert s1.status == "ok"
    assert s1.cases_opened == 2
    assert all("telemetry-completeness" not in m["body"] for m in fleet.sent)

    # Tick 2: parent clears while child stays breached -> child is reassessed and proposes!
    s2 = run_tick(
        reg,
        conn_factory=_conn_factory(signals_pg["service_dsn"]),
        state_dir=state_dir,
        fleet_notifier=fleet,
        owner_notifier=owner,
        heartbeat_fn=lambda: (True, "heartbeat_ok:200"),
        detector_overrides={"monitor-api-unhealthy": clear_monitor, "telemetry-completeness": breached_telemetry},
        now_fn=lambda: t0 + timedelta(minutes=5),
    )
    assert s2.status == "ok"
    assert s2.cases_resolved == 1
    assert any("telemetry-completeness" in m["body"] for m in fleet.sent)


def test_known_bug_reopens_automatically_above_return_threshold(
    signals_pg: dict[str, str],  # noqa: F811
    tmp_path: Path,
) -> None:
    """Defect class: accepted known bug stays silent even after crossing its return threshold (#2897 Rule 4)."""
    reg = _slice1_registry("telemetry-completeness")
    reg = replace(reg, signals=(replace(reg.signals[0], hysteresis=replace(reg.signals[0].hysteresis, min_consecutive_ticks=1)),))
    spec = reg.signals[0]
    fleet = _FakeFleetNotifier()
    owner = _FakeOwnerNotifier()
    state_dir = tmp_path / "knownbug"
    t0 = datetime(2026, 12, 20, 20, 0, tzinfo=UTC)

    metric_val = [0.15]

    def det(sp: SignalSpec, **_kw: Any) -> DetectorOutput:
        return DetectorOutput(
            sp.id,
            (
                SignalReading(
                    "unknown-share:lead_time_p50_s",
                    ReadingStatus.BREACHED,
                    "telemetry_unknown_share_high",
                    metric_name="unknown_share:lead_time_p50_s",
                    metric_value=metric_val[0],
                ),
            ),
        )

    run_tick(
        reg,
        conn_factory=_conn_factory(signals_pg["service_dsn"]),
        state_dir=state_dir,
        fleet_notifier=fleet,
        owner_notifier=owner,
        heartbeat_fn=lambda: (True, "ok"),
        detector_overrides={spec.id: det},
        now_fn=lambda: t0,
    )
    with psycopg.connect(signals_pg["service_dsn"], row_factory=dict_row) as conn:
        case = active_case_for_subject(conn, signal_id=spec.id, subject="unknown-share:lead_time_p50_s")
        assert case is not None
        accept_known_bug(
            conn,
            case_id=case.case_id,
            spec=spec,
            actor="codex-monitor",
            owner="monitor",
            workaround="Read report daily while fix lands.",
            review_by=date(2027, 1, 20),
            return_metric="unknown_share:lead_time_p50_s",
            return_threshold=0.25,
            registry_version=reg.version_sha256,
            today=t0.date(),
            now=t0 + timedelta(minutes=1),
        )
        conn.commit()

    # At 0.20 (below 0.25 return_threshold) -> stays accepted, does not reopen.
    metric_val[0] = 0.20
    s_quiet = run_tick(
        reg,
        conn_factory=_conn_factory(signals_pg["service_dsn"]),
        state_dir=state_dir,
        fleet_notifier=fleet,
        owner_notifier=owner,
        heartbeat_fn=lambda: (True, "ok"),
        detector_overrides={spec.id: det},
        now_fn=lambda: t0 + timedelta(minutes=10),
    )
    assert s_quiet.cases_reopened == 0

    # At 0.30 (above 0.25 return_threshold) -> automatically reopens!
    metric_val[0] = 0.30
    s_reopen = run_tick(
        reg,
        conn_factory=_conn_factory(signals_pg["service_dsn"]),
        state_dir=state_dir,
        fleet_notifier=fleet,
        owner_notifier=owner,
        heartbeat_fn=lambda: (True, "ok"),
        detector_overrides={spec.id: det},
        now_fn=lambda: t0 + timedelta(minutes=15),
    )
    assert s_reopen.cases_reopened == 1
    with psycopg.connect(signals_pg["service_dsn"], row_factory=dict_row) as conn:
        case_after = active_case_for_subject(conn, signal_id=spec.id, subject="unknown-share:lead_time_p50_s")
        assert case_after is not None and case_after.status == "open"


def test_circuit_breaker_single_flight_deadline_and_db_down_cooldown(
    signals_pg: dict[str, str],  # noqa: F811
    tmp_path: Path,
) -> None:
    """Defect class: crashing handler loops without tripping breaker, overlapping ticks run, or DB outage storms owner email (AC-02, AC-05)."""
    reg = _slice1_registry("retro-decisions-overdue")
    spec = reg.signals[0]
    fleet = _FakeFleetNotifier()
    owner = _FakeOwnerNotifier()
    state_dir = tmp_path / "safety"
    t0 = datetime(2026, 12, 20, 20, 0, tzinfo=UTC)

    # 1. Handler exception trips per-signal circuit breaker immediately.
    def failing_handler(**_kw: Any) -> HandlerOutcome:
        raise RuntimeError("simulated handler crash")

    s_trip = run_tick(
        reg,
        conn_factory=_conn_factory(signals_pg["service_dsn"]),
        state_dir=state_dir,
        fleet_notifier=fleet,
        owner_notifier=owner,
        heartbeat_fn=lambda: (True, "ok"),
        detector_overrides={
            spec.id: lambda sp, **_kw: DetectorOutput(
                sp.id, (SignalReading("R20261213-1", ReadingStatus.BREACHED, "retro_decision_overdue"),)
            )
        },
        handler_overrides={spec.id: failing_handler},
        now_fn=lambda: t0,
    )
    assert s_trip.circuits_tripped == 1
    with psycopg.connect(signals_pg["service_dsn"], row_factory=dict_row) as conn:
        assert is_circuit_tripped(conn, spec.id)
        reset_circuit(conn, spec=spec, actor="claude-cto", registry_version=reg.version_sha256, occurred_at=t0)
        conn.commit()
        assert not is_circuit_tripped(conn, spec.id)

    # 2. Single-flight host FileLock prevents overlapping ticks.
    held = FileLock(str(state_dir / "tick.lock"), timeout=0)
    held.acquire(blocking=False)
    try:
        s_locked = run_tick(
            reg,
            conn_factory=_conn_factory(signals_pg["service_dsn"]),
            state_dir=state_dir,
            fleet_notifier=fleet,
            owner_notifier=owner,
            heartbeat_fn=lambda: pytest.fail("heartbeat must not run when lock is held"),
            now_fn=lambda: t0,
        )
        assert s_locked.status == "already_running"
    finally:
        held.release()

    # 3. Hard tick deadline aborts cleanly and skips dead-man heartbeat.
    mono_calls = iter([0.0, 500.0])
    s_deadline = run_tick(
        reg,
        conn_factory=_conn_factory(signals_pg["service_dsn"]),
        state_dir=state_dir,
        fleet_notifier=fleet,
        owner_notifier=owner,
        heartbeat_fn=lambda: pytest.fail("heartbeat must not run when deadline is exceeded"),
        now_fn=lambda: t0,
        monotonic_fn=lambda: next(mono_calls),
    )
    assert s_deadline.status == "deadline_exceeded"
    assert s_deadline.heartbeat_ok is False

    # 4. Postgres unavailable -> zero actions, no heartbeat, rate-limited opaque emergency alert (Neon C3).
    def broken_db():
        raise LedgerUnavailableError("db down")

    s_db1 = run_tick(
        reg,
        conn_factory=broken_db,
        state_dir=state_dir,
        fleet_notifier=fleet,
        owner_notifier=owner,
        heartbeat_fn=lambda: pytest.fail("heartbeat must not run when ledger is unavailable"),
        now_fn=lambda: t0,
    )
    assert s_db1.status == "ledger_unavailable"
    assert s_db1.emergency_alert_sent is True
    assert len(owner.sent) == 1
    assert "category=availability" in owner.sent[0]["body"]

    # Second tick 5 minutes later (within 1800s cooldown) -> rate-limited, NO second alert!
    s_db2 = run_tick(
        reg,
        conn_factory=broken_db,
        state_dir=state_dir,
        fleet_notifier=fleet,
        owner_notifier=owner,
        heartbeat_fn=lambda: pytest.fail("heartbeat must not run when ledger is unavailable"),
        now_fn=lambda: t0 + timedelta(minutes=5),
    )
    assert s_db2.status == "ledger_unavailable"
    assert s_db2.emergency_alert_sent is False
    assert len(owner.sent) == 1

    # Third tick 31 minutes later (past cooldown) -> sends bounded follow-up notice.
    s_db3 = run_tick(
        reg,
        conn_factory=broken_db,
        state_dir=state_dir,
        fleet_notifier=fleet,
        owner_notifier=owner,
        heartbeat_fn=lambda: pytest.fail("heartbeat must not run when ledger is unavailable"),
        now_fn=lambda: t0 + timedelta(minutes=31),
    )
    assert s_db3.emergency_alert_sent is True
    assert len(owner.sent) == 2


def test_cli_status_and_problem_lifecycle_end_to_end(
    signals_pg: dict[str, str],  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Defect class: CLI subcommands fail argument parsing, DB wiring, or JSON output contract."""
    monkeypatch.setenv("LU_DRIVER_STATE_DSN", signals_pg["service_dsn"])

    rc_status = cli.main(["status", "--json"])
    assert rc_status == 0
    out_status = json.loads(capsys.readouterr().out)
    assert out_status["count"] == 0

    rc_add = cli.main([
        "problem",
        "add",
        "--summary",
        "Telemetry completeness gap missed without a signal",
        "--owner",
        "monitor",
        "--gap-class",
        "no_signal",
        "--actor",
        "claude-cto",
        "--json",
    ])
    assert rc_add == 0
    out_add = json.loads(capsys.readouterr().out)
    assert out_add["status"] == "opened"
    assert out_add["problem_ref"].startswith("PRB-")

    rc_list = cli.main(["problem", "list", "--json"])
    assert rc_list == 0
    out_list = json.loads(capsys.readouterr().out)
    assert out_list["count"] == 1


def test_hung_detector_times_out_without_blocking_and_crash_after_intent_logs_ambiguous(
    signals_pg: dict[str, str],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: hung detector blocks tick past deadline, UNKNOWN spams ledger, or crash after intent duplicates/drops audit."""
    from lu_machinery.signals.ledger import (
        append_action,
        claim_operation_intent,
        new_case_id,
        new_case_ref,
        new_occurrence_id,
    )

    reg = replace(_slice1_registry("retro-decisions-overdue"), detector_deadline_s=0.15)
    spec = reg.signals[0]
    fleet = _FakeFleetNotifier()
    owner = _FakeOwnerNotifier()
    state_dir = tmp_path / "hung_and_crash"
    t0 = datetime(2026, 12, 20, 20, 0, tzinfo=UTC)

    # 1. F17: Hung detector aborts while still blocked, with a startup handshake so the timeout
    # join only starts AFTER the worker enters the blocking detector body (no scheduling flake).
    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()
    orig_join = threading.Thread.join

    def synchronized_join(self: threading.Thread, timeout: float | None = None) -> None:
        if timeout is not None and self.daemon:
            assert started.wait(timeout=5.0), "detector thread failed to enter body"
        orig_join(self, timeout=timeout)

    monkeypatch.setattr(threading.Thread, "join", synchronized_join)
    try:
        def hung_detector(_sp: SignalSpec, **_kw: Any) -> DetectorOutput:
            started.set()
            release.wait(timeout=10.0)
            finished.set()
            return DetectorOutput(spec.id, ())

        s_hung = run_tick(
            reg,
            conn_factory=_conn_factory(signals_pg["service_dsn"]),
            state_dir=state_dir,
            fleet_notifier=fleet,
            owner_notifier=owner,
            heartbeat_fn=lambda: (True, "ok"),
            detector_overrides={spec.id: hung_detector},
            now_fn=lambda: t0,
        )
        assert started.is_set()
        assert not finished.is_set(), "run_tick blocked until the hung detector exited"
        assert s_hung.status == "ok"
        assert s_hung.unknown_sources == 1
    finally:
        monkeypatch.undo()
        release.set()

    # 2. Simulate crash after committing intent (before writing acted): next tick must NOT execute handler
    # again and must record one 'ambiguous' row for the unreconciled intent.
    with psycopg.connect(signals_pg["service_dsn"], row_factory=dict_row) as conn:
        occ = new_occurrence_id()
        cid = new_case_id(spec.id, occ)
        cref = new_case_ref()
        append_action(
            conn,
            case_id=cid,
            case_ref=cref,
            signal_id=spec.id,
            subject="R20261213-CRASH",
            occurrence_id=occ,
            event="observed",
            actor="signal-loop",
            registry_version=reg.version_sha256,
            reason_code="retro_decision_overdue",
            metadata={"owner": spec.owner},
            occurred_at=t0,
        )
        op_key = f"{spec.id}:{occ}:propose:a1"
        claimed = claim_operation_intent(
            conn,
            case_id=cid,
            case_ref=cref,
            signal_id=spec.id,
            subject="R20261213-CRASH",
            occurrence_id=occ,
            actor="signal-loop",
            registry_version=reg.version_sha256,
            reason_code="intent_propose",
            operation_key=op_key,
            occurred_at=t0,
        )
        assert claimed is not None
        conn.commit()

    def breached_crash(sp: SignalSpec, **_kw: Any) -> DetectorOutput:
        return DetectorOutput(
            sp.id, (SignalReading("R20261213-CRASH", ReadingStatus.BREACHED, "retro_decision_overdue"),)
        )

    handler_calls: list[str] = []

    def must_not_reexecute(**_kw: Any) -> HandlerOutcome:
        handler_calls.append("called")
        return HandlerOutcome(status="acted", reason_code="proposal_sent")

    s_rec = run_tick(
        reg,
        conn_factory=_conn_factory(signals_pg["service_dsn"]),
        state_dir=state_dir,
        fleet_notifier=fleet,
        owner_notifier=owner,
        heartbeat_fn=lambda: (True, "ok"),
        detector_overrides={spec.id: breached_crash},
        handler_overrides={spec.id: must_not_reexecute},
        now_fn=lambda: t0 + timedelta(minutes=5),
    )
    assert s_rec.status == "ok"
    assert handler_calls == []
    with psycopg.connect(signals_pg["service_dsn"], row_factory=dict_row) as conn:
        rows = fetch_action_rows(conn, case_id=cid)
        amb_rows = [r for r in rows if r["event"] == "ambiguous"]
        assert len(amb_rows) == 1
        assert amb_rows[0]["reason_code"] == "prior_intent_unreconciled"

    # 3. Repeated UNKNOWN ticks on an open case write only ONE 'source_unreadable' row (no ledger spam).
    def unknown_det(sp: SignalSpec, **_kw: Any) -> DetectorOutput:
        return DetectorOutput(
            sp.id,
            (SignalReading("_source", ReadingStatus.UNKNOWN, "retro_ledger_invalid"),),
            source_unknown=True,
            unknown_reason="retro_ledger_invalid",
        )

    for step in (10, 15, 20):
        run_tick(
            reg,
            conn_factory=_conn_factory(signals_pg["service_dsn"]),
            state_dir=state_dir,
            fleet_notifier=fleet,
            owner_notifier=owner,
            heartbeat_fn=lambda: (True, "ok"),
            detector_overrides={spec.id: unknown_det},
            now_fn=lambda s=step: t0 + timedelta(minutes=s),
        )
    with psycopg.connect(signals_pg["service_dsn"], row_factory=dict_row) as conn:
        rows = fetch_action_rows(conn, case_id=cid)
        unreadable_rows = [r for r in rows if r["reason_code"] == "source_unreadable"]
        assert len(unreadable_rows) == 1


def test_round1_review_regressions_cursor_retry_circuit_hysteresis_idle_tx_and_unavailable_measure(
    signals_pg: dict[str, str],  # noqa: F811
    tmp_path: Path,
) -> None:
    """Defect class: Cursor sign-out label breaks ledger, idle-in-tx kills tick, refused proposal/failed SMTP never retry, open circuit keeps proposing, UNKNOWN preserves pre-open streak, or missing denominator falsely resolves (F5-F11, F16)."""
    from lu_machinery.signals.detectors.alerts import detect_operator_cli_signed_out

    t0 = datetime(2026, 12, 20, 20, 0, tzinfo=UTC)
    state_dir = tmp_path / "r1_regs"

    # 1. F5 & F10: 'Cursor agent' sign-out normalizes cleanly, opens case, fails SMTP on tick 1, and retries on tick 2!
    reg_op = _slice1_registry("operator-cli-signed-out")
    reg_op = replace(reg_op, signals=(replace(reg_op.signals[0], hysteresis=replace(reg_op.signals[0].hysteresis, min_consecutive_ticks=1)),))
    fleet = _FakeFleetNotifier()

    class _FlakyOwnerNotifier:
        def __init__(self) -> None:
            self.calls: list[dict[str, Any]] = []

        def send(self, *, alert: RenderedExternalAlert, case_ref: str, idempotency_key: str) -> DeliveryReceipt:
            self.calls.append({"case_ref": case_ref, "idempotency_key": idempotency_key})
            if len(self.calls) == 1:
                return DeliveryReceipt(ok=False, channel="owner-email", recipient="owner", receipt_id=None, error="smtp_transient")
            return DeliveryReceipt(ok=True, channel="owner-email", recipient="owner", receipt_id="email-retry-ok")

    flaky_owner = _FlakyOwnerNotifier()

    def cursor_det(sp: SignalSpec, **kw: Any) -> DetectorOutput:
        return detect_operator_cli_signed_out(
            sp,
            now=kw["now"],
            fetcher=lambda _u, _t: {
                "status": "ok",
                "observed_at": kw["now"].isoformat(),
                "alerts": [{"alertname": "CliHealthSignedOut", "subject": "Cursor agent"}],
            },
        )

    s_op1 = run_tick(
        reg_op,
        conn_factory=_conn_factory(signals_pg["service_dsn"]),
        state_dir=state_dir / "op",
        fleet_notifier=fleet,
        owner_notifier=flaky_owner,
        heartbeat_fn=lambda: (True, "ok"),
        detector_overrides={"operator-cli-signed-out": cursor_det},
        now_fn=lambda: t0,
    )
    assert s_op1.status == "ok" and s_op1.cases_opened == 1 and s_op1.escalations_sent == 0
    assert len(flaky_owner.calls) == 1

    # Next tick 5 minutes later retries failed immediate operator delivery instead of waiting 45m (F10).
    s_op2 = run_tick(
        reg_op,
        conn_factory=_conn_factory(signals_pg["service_dsn"]),
        state_dir=state_dir / "op",
        fleet_notifier=fleet,
        owner_notifier=flaky_owner,
        heartbeat_fn=lambda: (True, "ok"),
        detector_overrides={"operator-cli-signed-out": cursor_det},
        now_fn=lambda: t0 + timedelta(minutes=5),
    )
    assert s_op2.status == "ok" and s_op2.escalations_sent == 1
    assert len(flaky_owner.calls) == 2

    # 2. F7: Short idle_in_transaction_session_timeout does NOT kill session during detector execution!
    def short_idle_conn() -> psycopg.Connection[Any]:
        c = psycopg.connect(signals_pg["service_dsn"], row_factory=dict_row)
        c.execute("SET idle_in_transaction_session_timeout = '200ms'")
        c.commit()
        return c

    def slow_but_within_deadline(sp: SignalSpec, **_kw: Any) -> DetectorOutput:
        threading.Event().wait(timeout=0.30)
        return DetectorOutput(sp.id, (SignalReading("_all", ReadingStatus.CLEAR, "no_overdue_decisions"),))

    reg_retro = _slice1_registry("retro-decisions-overdue")
    s_idle = run_tick(
        reg_retro,
        conn_factory=short_idle_conn,
        state_dir=state_dir / "idle",
        fleet_notifier=fleet,
        owner_notifier=_FakeOwnerNotifier(),
        heartbeat_fn=lambda: (True, "ok"),
        detector_overrides={"retro-decisions-overdue": slow_but_within_deadline},
        now_fn=lambda: t0,
    )
    assert s_idle.status == "ok"

    # 3. F8: Confirmed 'refused' proposal retries after cooldown with a fresh operation_key.
    class _FlakyFleet:
        def __init__(self) -> None:
            self.keys: list[str] = []

        def send(self, *, recipient: str, channel: str, body: str, idempotency_key: str, correlation_id: str) -> DeliveryReceipt:
            self.keys.append(idempotency_key)
            if len(self.keys) == 1:
                return DeliveryReceipt(ok=False, channel=channel, recipient=recipient, receipt_id=None, error="fleet_down")
            return DeliveryReceipt(ok=True, channel=channel, recipient=recipient, receipt_id="msg-retry-ok")

    flaky_fleet = _FlakyFleet()
    det_due = lambda sp, **_kw: DetectorOutput(  # noqa: E731
        sp.id, (SignalReading("R20261213-RETRY", ReadingStatus.BREACHED, "retro_decision_overdue"),)
    )
    s_r1 = run_tick(
        reg_retro,
        conn_factory=_conn_factory(signals_pg["service_dsn"]),
        state_dir=state_dir / "retry",
        fleet_notifier=flaky_fleet,
        owner_notifier=_FakeOwnerNotifier(),
        heartbeat_fn=lambda: (True, "ok"),
        detector_overrides={"retro-decisions-overdue": det_due},
        now_fn=lambda: t0,
    )
    assert s_r1.actions_executed == 0 and len(flaky_fleet.keys) == 1
    # After 3600s cooldown, second attempt retries with fresh a2 key and succeeds!
    s_r2 = run_tick(
        reg_retro,
        conn_factory=_conn_factory(signals_pg["service_dsn"]),
        state_dir=state_dir / "retry",
        fleet_notifier=flaky_fleet,
        owner_notifier=_FakeOwnerNotifier(),
        heartbeat_fn=lambda: (True, "ok"),
        detector_overrides={"retro-decisions-overdue": det_due},
        now_fn=lambda: t0 + timedelta(seconds=3605),
    )
    assert s_r2.actions_executed == 1 and len(flaky_fleet.keys) == 2
    assert flaky_fleet.keys[0] != flaky_fleet.keys[1]

    # 4. F9: Open circuit breaker suppresses propose handler for OTHER subjects under the same signal!
    handler_calls: list[str] = []

    def crash_once_then_record(**kw: Any) -> HandlerOutcome:
        subj = kw["case"].subject
        handler_calls.append(subj)
        if subj == "R-SUBJ-A":
            raise RuntimeError("boom")
        return HandlerOutcome(status="acted", reason_code="proposal_sent")

    s_cb = run_tick(
        reg_retro,
        conn_factory=_conn_factory(signals_pg["service_dsn"]),
        state_dir=state_dir / "cb",
        fleet_notifier=_FakeFleetNotifier(),
        owner_notifier=_FakeOwnerNotifier(),
        heartbeat_fn=lambda: (True, "ok"),
        detector_overrides={
            "retro-decisions-overdue": lambda sp, **_kw: DetectorOutput(
                sp.id,
                (
                    SignalReading("R-SUBJ-A", ReadingStatus.BREACHED, "retro_decision_overdue"),
                    SignalReading("R-SUBJ-B", ReadingStatus.BREACHED, "retro_decision_overdue"),
                ),
            )
        },
        handler_overrides={"retro-decisions-overdue": crash_once_then_record},
        now_fn=lambda: t0,
    )
    assert s_cb.circuits_tripped == 1
    assert handler_calls == ["R-SUBJ-A"], f"tripped circuit must suppress propose on R-SUBJ-B, got {handler_calls}"

    # 5. F11 & F16: UNKNOWN clears pre-opening hysteresis streak, AND per-measure UNKNOWN preserves open case!
    reg_tel = _slice1_registry("telemetry-completeness")
    det_breach = lambda sp, **_kw: DetectorOutput(  # noqa: E731
        sp.id,
        (
            SignalReading(
                "unknown-share:lead_time_p50_s",
                ReadingStatus.BREACHED,
                "telemetry_unknown_share_high",
                metric_name="unknown_share:lead_time_p50_s",
                metric_value=0.20,
            ),
        ),
    )
    det_source_unk = lambda sp, **_kw: DetectorOutput(  # noqa: E731
        sp.id, (SignalReading("_source", ReadingStatus.UNKNOWN, "telemetry_report_stale"),), source_unknown=True
    )
    det_measure_unk = lambda sp, **_kw: DetectorOutput(  # noqa: E731
        sp.id, (SignalReading("unknown-share:lead_time_p50_s", ReadingStatus.UNKNOWN, "telemetry_measure_unavailable"),)
    )
    # Breach -> UNKNOWN -> Breach must NOT open a case with min_consecutive_ticks=2 (F11).
    for dt_min, det_fn in ((0, det_breach), (5, det_source_unk), (10, det_breach)):
        s_h = run_tick(
            reg_tel,
            conn_factory=_conn_factory(signals_pg["service_dsn"]),
            state_dir=state_dir / "hyst",
            fleet_notifier=_FakeFleetNotifier(),
            owner_notifier=_FakeOwnerNotifier(),
            heartbeat_fn=lambda: (True, "ok"),
            detector_overrides={"telemetry-completeness": det_fn},
            now_fn=lambda m=dt_min: t0 + timedelta(minutes=m),
        )
        assert s_h.cases_opened == 0
    # Second consecutive breach opens the case!
    s_open = run_tick(
        reg_tel,
        conn_factory=_conn_factory(signals_pg["service_dsn"]),
        state_dir=state_dir / "hyst",
        fleet_notifier=_FakeFleetNotifier(),
        owner_notifier=_FakeOwnerNotifier(),
        heartbeat_fn=lambda: (True, "ok"),
        detector_overrides={"telemetry-completeness": det_breach},
        now_fn=lambda: t0 + timedelta(minutes=15),
    )
    assert s_open.cases_opened == 1
    # Per-measure UNKNOWN (telemetry_log_missing) preserves the open case instead of resolving it (F16)!
    s_keep = run_tick(
        reg_tel,
        conn_factory=_conn_factory(signals_pg["service_dsn"]),
        state_dir=state_dir / "hyst",
        fleet_notifier=_FakeFleetNotifier(),
        owner_notifier=_FakeOwnerNotifier(),
        heartbeat_fn=lambda: (True, "ok"),
        detector_overrides={"telemetry-completeness": det_measure_unk},
        now_fn=lambda: t0 + timedelta(minutes=20),
    )
    assert s_keep.cases_resolved == 0
    with psycopg.connect(signals_pg["service_dsn"], row_factory=dict_row) as conn:
        still_open = active_case_for_subject(
            conn, signal_id="telemetry-completeness", subject="unknown-share:lead_time_p50_s"
        )
        assert still_open is not None and still_open.status == "open"

    # 6. F6: Tick deadline expiring mid-subject-loop halts remaining subjects AND skips dead-man heartbeat!
    reg_f6 = replace(reg_retro, tick_deadline_s=10.0)
    mono_vals = iter([0.0, 1.0, 2.0, 25.0])
    s_f6 = run_tick(
        reg_f6,
        conn_factory=_conn_factory(signals_pg["service_dsn"]),
        state_dir=state_dir / "f6",
        fleet_notifier=_FakeFleetNotifier(),
        owner_notifier=_FakeOwnerNotifier(),
        heartbeat_fn=lambda: pytest.fail("heartbeat must not run after mid-subject deadline expiry"),
        detector_overrides={
            "retro-decisions-overdue": lambda sp, **_kw: DetectorOutput(
                sp.id,
                (
                    SignalReading("R-F6-1", ReadingStatus.BREACHED, "retro_decision_overdue"),
                    SignalReading("R-F6-2", ReadingStatus.BREACHED, "retro_decision_overdue"),
                ),
            )
        },
        now_fn=lambda: t0,
        monotonic_fn=lambda: next(mono_vals, 25.0),
    )
    assert s_f6.status == "deadline_exceeded"
    assert s_f6.heartbeat_ok is False
    assert s_f6.cases_opened == 1

    # 7. F6: Heartbeat that starts with 0.1s remaining and finishes past the 10.0s tick deadline MUST
    # report deadline_exceeded (never status=ok).
    clock_now = [0.0]

    def _hb_overruns() -> tuple[bool, str]:
        clock_now[0] = 10.9
        return True, "heartbeat_ok:200"

    def _det_near_deadline(sp: SignalSpec, **_kw: Any) -> DetectorOutput:
        clock_now[0] = 9.9
        return DetectorOutput(sp.id, (SignalReading("_all", ReadingStatus.CLEAR, "no_overdue_decisions"),))

    s_f6_hb = run_tick(
        reg_f6,
        conn_factory=_conn_factory(signals_pg["service_dsn"]),
        state_dir=state_dir / "f6_hb",
        fleet_notifier=_FakeFleetNotifier(),
        owner_notifier=_FakeOwnerNotifier(),
        heartbeat_fn=_hb_overruns,
        detector_overrides={"retro-decisions-overdue": _det_near_deadline},
        now_fn=lambda: t0,
        monotonic_fn=lambda: clock_now[0],
    )
    assert s_f6_hb.status == "deadline_exceeded"
    assert s_f6_hb.heartbeat_ok is False
    assert s_f6_hb.heartbeat_detail == "heartbeat_deadline_exceeded"

    # 8. F15: Real detect_telemetry_completeness emits a numeric return metric for result.gaps subjects,
    # allowing signals accept and automatic reopening with the real detector output!
    from lu_machinery.signals.detectors.telemetry import detect_telemetry_completeness

    reg_gap = replace(
        _slice1_registry("telemetry-completeness"),
        thresholds={"telemetry.unknown_share_max": 0.10, "telemetry.unrecorded_settlement_causes_max": 5},
    )
    gap_spec = replace(reg_gap.signals[0], hysteresis=replace(reg_gap.signals[0].hysteresis, min_consecutive_ticks=1))
    reg_gap = replace(reg_gap, signals=(gap_spec,))

    def _real_gap_detector(sp: SignalSpec, **kw: Any) -> DetectorOutput:
        cur_iso = kw["now"].isoformat()

        def _fake_fetch(url: str, _timeout: float) -> dict[str, Any]:
            if "process-report" in url:
                return {
                    "generated_at": cur_iso,
                    "result": {
                        "gaps": {
                            "merge_queue_ejections": "no_recorded_denominator",
                            "rework_after_merge": "no_recorded_source",
                        },
                        "metrics": [],
                    },
                }
            return {
                "generated_at": cur_iso,
                "result": {"unknown_by_reason": {"settlement_cause_not_recorded": 0}},
            }

        return detect_telemetry_completeness(
            sp,
            now=kw["now"],
            thresholds=kw["thresholds"],
            fetcher=_fake_fetch,
        )

    s_gap1 = run_tick(
        reg_gap,
        conn_factory=_conn_factory(signals_pg["service_dsn"]),
        state_dir=state_dir / "gap_accept",
        fleet_notifier=_FakeFleetNotifier(),
        owner_notifier=_FakeOwnerNotifier(),
        heartbeat_fn=lambda: (True, "ok"),
        detector_overrides={"telemetry-completeness": _real_gap_detector},
        now_fn=lambda: t0,
    )
    assert s_gap1.cases_opened == 2

    with psycopg.connect(signals_pg["service_dsn"], row_factory=dict_row) as conn:
        gap_case = active_case_for_subject(
            conn, signal_id="telemetry-completeness", subject="missing-source:merge_queue_ejections"
        )
        assert gap_case is not None
        assert gap_case.observed_metric_name == "missing_source:merge_queue_ejections"
        # Accept with threshold=1.0 -> stays accepted while gap persists at 1.0 until review_by.
        accept_known_bug(
            conn,
            case_id=gap_case.case_id,
            spec=gap_spec,
            actor="codex-monitor",
            owner="monitor",
            workaround="Track merge-queue ejections via re-entry detail until denominator lands.",
            review_by=t0.date() + timedelta(days=14),
            return_metric="missing_source:merge_queue_ejections",
            return_threshold=1.0,
            registry_version=reg_gap.version_sha256,
            today=t0.date(),
            now=t0,
        )
        conn.commit()

    # Next day (before review_by): stays accepted, not reopened!
    s_gap2 = run_tick(
        reg_gap,
        conn_factory=_conn_factory(signals_pg["service_dsn"]),
        state_dir=state_dir / "gap_accept",
        fleet_notifier=_FakeFleetNotifier(),
        owner_notifier=_FakeOwnerNotifier(),
        heartbeat_fn=lambda: (True, "ok"),
        detector_overrides={"telemetry-completeness": _real_gap_detector},
        now_fn=lambda: t0 + timedelta(days=1),
    )
    assert s_gap2.cases_reopened == 0

    # At review_by (t0 + 14d): automatically reopens!
    s_gap3 = run_tick(
        reg_gap,
        conn_factory=_conn_factory(signals_pg["service_dsn"]),
        state_dir=state_dir / "gap_accept",
        fleet_notifier=_FakeFleetNotifier(),
        owner_notifier=_FakeOwnerNotifier(),
        heartbeat_fn=lambda: (True, "ok"),
        detector_overrides={"telemetry-completeness": _real_gap_detector},
        now_fn=lambda: t0 + timedelta(days=14),
    )
    assert s_gap3.cases_reopened == 1

    # 9. F18: Event-gated escalation delivery timeout preserves the EXACT same idempotency_key on retry
    # so Fleet Comms deduplicates a late-finishing delivery instead of sending a duplicate!
    reg_mon = replace(_slice1_registry("monitor-api-unhealthy"), detector_deadline_s=0.15)
    mon_spec = replace(reg_mon.signals[0], hysteresis=replace(reg_mon.signals[0].hysteresis, min_consecutive_ticks=1))
    reg_mon = replace(reg_mon, signals=(mon_spec,))
    esc_started = threading.Event()
    esc_release = threading.Event()
    esc_finished = threading.Event()

    class _SlowThenOkFleet:
        def __init__(self) -> None:
            self.esc_keys: list[str] = []

        def send(
            self,
            *,
            recipient: str,
            channel: str,
            body: str,
            idempotency_key: str,
            correlation_id: str,
        ) -> DeliveryReceipt:
            if idempotency_key.startswith("signal-esc:"):
                self.esc_keys.append(idempotency_key)
                if len(self.esc_keys) == 1:
                    esc_started.set()
                    esc_release.wait(timeout=5.0)
                    esc_finished.set()
                return DeliveryReceipt(ok=True, channel=channel, recipient=recipient, receipt_id="msg-dedup-1")
            return DeliveryReceipt(ok=True, channel=channel, recipient=recipient, receipt_id="msg-prop-1")

    slow_fleet = _SlowThenOkFleet()
    det_mon = lambda sp, **_kw: DetectorOutput(  # noqa: E731
        sp.id, (SignalReading("monitor-api-f18", ReadingStatus.BREACHED, "monitor_health_unreachable"),)
    )
    try:
        s_esc1 = run_tick(
            reg_mon,
            conn_factory=_conn_factory(signals_pg["service_dsn"]),
            state_dir=state_dir / "f18",
            fleet_notifier=slow_fleet,
            owner_notifier=_FakeOwnerNotifier(),
            heartbeat_fn=lambda: (True, "ok"),
            detector_overrides={"monitor-api-unhealthy": det_mon},
            now_fn=lambda: t0,
        )
        assert s_esc1.escalations_sent == 0
        # Release the late-finishing first delivery thread and wait for it to finish.
        esc_release.set()
        assert esc_finished.wait(timeout=5.0)

        # Next tick retries stage 1 escalation: MUST pass the exact same idempotency_key!
        s_esc2 = run_tick(
            reg_mon,
            conn_factory=_conn_factory(signals_pg["service_dsn"]),
            state_dir=state_dir / "f18",
            fleet_notifier=slow_fleet,
            owner_notifier=_FakeOwnerNotifier(),
            heartbeat_fn=lambda: (True, "ok"),
            detector_overrides={"monitor-api-unhealthy": det_mon},
            now_fn=lambda: t0 + timedelta(minutes=5),
        )
        assert s_esc2.escalations_sent == 1
        assert len(slow_fleet.esc_keys) == 2
        assert slow_fleet.esc_keys[0] == slow_fleet.esc_keys[1], (
            f"retry mutated idempotency_key: {slow_fleet.esc_keys}"
        )
        with psycopg.connect(signals_pg["service_dsn"], row_factory=dict_row) as conn:
            esc_rows = [
                r
                for r in fetch_action_rows(conn, signal_id="monitor-api-unhealthy")
                if r["subject"] == "monitor-api-f18" and r["event"] == "escalated"
            ]
            assert len(esc_rows) == 2
            assert esc_rows[0]["metadata"]["delivery_outcome"] == "unknown"
            assert esc_rows[1]["metadata"]["delivery_outcome"] == "accepted"
    finally:
        esc_release.set()

    # 10. F18 (reopen cycle): A reopened case MUST use a fresh Fleet Comms escalation key
    # containing the durable reopened event ID so it never reuses the pre-reopen receipt!
    from lu_machinery.fleet_comms.authority import AuthorityService
    from lu_machinery.signals.notify import FleetCommsNotifier

    plane_dir = tmp_path / "f18_reopen_plane"
    with AuthorityService(root=plane_dir) as svc:
        svc.create_channel("cto", subscribers=("claude-cto",))
        svc.create_channel("monitor", subscribers=("codex-monitor",))
    real_fleet = FleetCommsNotifier(sender="signal-loop", plane_root=plane_dir)

    reg_ro = replace(_slice1_registry("telemetry-completeness"))
    ro_spec = replace(reg_ro.signals[0], hysteresis=replace(reg_ro.signals[0].hysteresis, min_consecutive_ticks=1))
    reg_ro = replace(reg_ro, signals=(ro_spec,))
    ro_val = [0.20]
    det_ro = lambda sp, **_kw: DetectorOutput(  # noqa: E731
        sp.id,
        (
            SignalReading(
                "unknown-share:reopen_key_test",
                ReadingStatus.BREACHED,
                "telemetry_unknown_share_high",
                metric_name="unknown_share:reopen_key_test",
                metric_value=ro_val[0],
            ),
        ),
    )
    # Open at t0, then escalate to CTO (stage 2) at t0 + 25h.
    run_tick(
        reg_ro,
        conn_factory=_conn_factory(signals_pg["service_dsn"]),
        state_dir=state_dir / "f18_ro",
        fleet_notifier=real_fleet,
        owner_notifier=_FakeOwnerNotifier(),
        heartbeat_fn=lambda: (True, "ok"),
        detector_overrides={"telemetry-completeness": det_ro},
        now_fn=lambda: t0,
    )
    run_tick(
        reg_ro,
        conn_factory=_conn_factory(signals_pg["service_dsn"]),
        state_dir=state_dir / "f18_ro",
        fleet_notifier=real_fleet,
        owner_notifier=_FakeOwnerNotifier(),
        heartbeat_fn=lambda: (True, "ok"),
        detector_overrides={"telemetry-completeness": det_ro},
        now_fn=lambda: t0 + timedelta(hours=25),
    )
    with psycopg.connect(signals_pg["service_dsn"], row_factory=dict_row) as conn:
        ro_case = active_case_for_subject(
            conn, signal_id="telemetry-completeness", subject="unknown-share:reopen_key_test"
        )
        assert ro_case is not None and ro_case.escalation_stage == 2
        accept_known_bug(
            conn,
            case_id=ro_case.case_id,
            spec=ro_spec,
            actor="codex-monitor",
            owner="monitor",
            workaround="Manual monitoring while upstream emitter fix lands.",
            review_by=t0.date() + timedelta(days=14),
            return_metric="unknown_share:reopen_key_test",
            return_threshold=0.25,
            registry_version=reg_ro.version_sha256,
            today=t0.date() + timedelta(days=1),
            now=t0 + timedelta(hours=26),
        )
        conn.commit()
    # Cross threshold (0.40 > 0.25) at t0 + 27h -> reopens AND immediately re-escalates stage 2 (27h >= 24h)
    # with a fresh :ro<event_id>:s2 idempotency key and a NEW durable Fleet Comms message receipt!
    ro_val[0] = 0.40
    s_ro = run_tick(
        reg_ro,
        conn_factory=_conn_factory(signals_pg["service_dsn"]),
        state_dir=state_dir / "f18_ro",
        fleet_notifier=real_fleet,
        owner_notifier=_FakeOwnerNotifier(),
        heartbeat_fn=lambda: (True, "ok"),
        detector_overrides={"telemetry-completeness": det_ro},
        now_fn=lambda: t0 + timedelta(hours=27),
    )
    assert s_ro.cases_reopened == 1
    assert s_ro.escalations_sent == 1
    with psycopg.connect(signals_pg["service_dsn"], row_factory=dict_row) as conn:
        cto_escs = [
            r
            for r in fetch_action_rows(conn, signal_id="telemetry-completeness")
            if r["subject"] == "unknown-share:reopen_key_test"
            and r["event"] == "escalated"
            and r["metadata"].get("stage") == 2
        ]
        assert len(cto_escs) == 2
        assert cto_escs[0]["metadata"]["idempotency_key"] != cto_escs[1]["metadata"]["idempotency_key"]
        assert ":ro" in cto_escs[1]["metadata"]["idempotency_key"]
        assert cto_escs[0]["evidence_ref"] != cto_escs[1]["evidence_ref"]


def test_run_tick_closes_read_tx_before_fsync_and_detector_import(
    signals_pg: dict[str, str],  # noqa: F811
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: read transaction left open across _atomic_write_json fsync or resolve_callable triggers IdleInTransactionSessionTimeout (#3112)."""
    from psycopg.pq import TransactionStatus

    from lu_machinery.signals import loop

    reg = _slice1_registry("retro-decisions-overdue", "monitor-api-unhealthy")
    t0 = datetime(2026, 12, 20, 20, 0, tzinfo=UTC)
    seen_conns: list[psycopg.Connection[Any]] = []
    observed: list[tuple[str, TransactionStatus]] = []

    def short_idle_conn() -> psycopg.Connection[Any]:
        conn = psycopg.connect(signals_pg["service_dsn"], row_factory=dict_row)
        conn.execute("SET idle_in_transaction_session_timeout = '200ms'")
        conn.commit()
        seen_conns.append(conn)
        return conn

    orig_write = loop._atomic_write_json

    def spy_write(path: Path, payload: Any) -> None:
        observed.append(("atomic_write_json", seen_conns[-1].info.transaction_status))
        orig_write(path, payload)

    def spy_resolve(ref: str, **_kw: Any):
        observed.append((f"resolve:{ref}", seen_conns[-1].info.transaction_status))
        return lambda sp, **_dkw: DetectorOutput(
            sp.id, (SignalReading("_all", ReadingStatus.CLEAR, "clear"),)
        )

    monkeypatch.setattr(loop, "_atomic_write_json", spy_write)
    monkeypatch.setattr(loop, "resolve_callable", spy_resolve)

    first_signal_id = reg.signals[0].id
    # First signal returns CLEAR via override so list_open_cases leaves a read transaction
    # if loop.py fails to commit before the next signal's resolve_callable or before fsync.
    summary = run_tick(
        reg,
        conn_factory=short_idle_conn,
        state_dir=tmp_path / "idle_io",
        fleet_notifier=_FakeFleetNotifier(),
        owner_notifier=_FakeOwnerNotifier(),
        heartbeat_fn=lambda: (True, "ok"),
        detector_overrides={
            first_signal_id: lambda sp, **_kw: DetectorOutput(
                sp.id, (SignalReading("_all", ReadingStatus.CLEAR, "clear"),)
            )
        },
        now_fn=lambda: t0,
    )
    assert summary.status == "ok"
    assert any(name.startswith("resolve:") for name, _ in observed)
    assert any(name == "atomic_write_json" for name, _ in observed)
    assert all(status is TransactionStatus.IDLE for _, status in observed), (
        f"transaction left open across non-DB I/O: {observed}"
    )
