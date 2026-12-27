"""Replay tests, healthy controls, OPSEC egress, escalation schedules, and external heartbeat tests (AC-04, AC-05, AC-07)."""

from __future__ import annotations

import ssl
import threading
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

from lu_machinery.signals.detectors.alerts import detect_monitor_health, detect_operator_cli_signed_out
from lu_machinery.signals.detectors.retro import detect_overdue_decisions
from lu_machinery.signals.detectors.telemetry import (
    UNKNOWN_SHARE_THRESHOLD_KEY,
    UNRECORDED_CAUSE_THRESHOLD_KEY,
    detect_telemetry_completeness,
)
from lu_machinery.signals.notify import (
    HEARTBEAT_USER_AGENT,
    DeliveryReceipt,
    FleetCommsNotifier,
    StandaloneEmailNotifier,
    evaluate_escalation,
    ping_external_heartbeat,
    render_opaque_external_alert,
    resolve_lane_recipient,
)
from lu_machinery.signals.registry import load_registry
from lu_machinery.signals.types import CaseState, ReadingStatus


def _write_retro_ledger(base: Path, retro_date: str, decisions_yaml: str) -> None:
    folder = base / retro_date
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "decisions.yaml").write_text(decisions_yaml, encoding="utf-8")


def test_retro_detector_replays_due_id_missed_retro_invalid_ledger_and_healthy_control(tmp_path: Path) -> None:
    """Defect class: overdue retro decisions, missed retro, or invalid ledger misclassified as clear (AC-04)."""
    reg = load_registry(check_imports=False, check_runbooks=False)
    spec = reg.by_id("retro-decisions-overdue")
    assert spec is not None

    # 1. Replay recorded overdue decision (review_by <= as_of).
    overdue_dir = tmp_path / "overdue"
    _write_retro_ledger(
        overdue_dir,
        "2026-12-13",
        """schema: retro-decisions.v2
retro_date: 2026-12-13
decisions:
  - id: R20261213-1
    change: Ship signal handling slice 1
    repo: agentic-machinery/machinery
    milestone: null
    issues: ["agentic-machinery/machinery#3112"]
    owner: cto
    status: in_progress
    status_reason: Tracked for delivery
    evidence: ["https://github.com/agentic-machinery/machinery/issues/3112"]
    updated: 2026-12-13
    review_by: 2026-12-19
    successor_ids: []
""",
    )
    out = detect_overdue_decisions(spec, now=datetime(2026, 12, 20, 12, 0, tzinfo=UTC), retros_dir=overdue_dir)
    assert not out.source_unknown
    subjects = {r.subject: r for r in out.readings}
    assert "R20261213-1" in subjects
    assert subjects["R20261213-1"].status is ReadingStatus.BREACHED
    assert subjects["R20261213-1"].reason_code == "retro_decision_overdue"

    # 2. Missed weekly retro (>7 days since newest retro) produces distinct subject 'retro-missed'.
    out_missed = detect_overdue_decisions(
        spec, now=datetime(2026, 12, 22, 12, 0, tzinfo=UTC), retros_dir=overdue_dir
    )
    missed_subjects = {r.subject: r for r in out_missed.readings}
    assert "retro-missed" in missed_subjects
    assert missed_subjects["retro-missed"].reason_code == "retro_missed"

    # 3. Invalid ledger (exit 2) returns UNKNOWN, never CLEAR.
    broken_dir = tmp_path / "broken"
    _write_retro_ledger(broken_dir, "2026-12-13", "schema: [unclosed\n")
    out_invalid = detect_overdue_decisions(
        spec, now=datetime(2026, 12, 20, 12, 0, tzinfo=UTC), retros_dir=broken_dir
    )
    assert out_invalid.source_unknown
    assert out_invalid.readings[0].status is ReadingStatus.UNKNOWN

    # 4. Healthy control (future review_by, recent retro) returns CLEAR.
    healthy_dir = tmp_path / "healthy"
    _write_retro_ledger(
        healthy_dir,
        "2026-12-18",
        """schema: retro-decisions.v2
retro_date: 2026-12-18
decisions:
  - id: R20261218-1
    change: Keep retro decisions fresh
    repo: agentic-machinery/machinery
    milestone: null
    issues: ["agentic-machinery/machinery#3112"]
    owner: cto
    status: in_progress
    status_reason: Active work
    evidence: ["https://github.com/agentic-machinery/machinery/issues/3112"]
    updated: 2026-12-18
    review_by: 2026-12-27
    successor_ids: []
""",
    )
    out_clear = detect_overdue_decisions(
        spec, now=datetime(2026, 12, 20, 12, 0, tzinfo=UTC), retros_dir=healthy_dir
    )
    assert not out_clear.source_unknown
    assert len(out_clear.readings) == 1
    assert out_clear.readings[0].status is ReadingStatus.CLEAR


def test_telemetry_completeness_replay_freshness_missing_thresholds_and_healthy_control() -> None:
    """Defect class: telemetry gaps (#3111) go undetected, or stale/unconfigured reads clear silently (AC-04)."""
    reg = load_registry(check_imports=False, check_runbooks=False)
    spec = reg.by_id("telemetry-completeness")
    assert spec is not None
    now = datetime(2026, 12, 20, 21, 30, tzinfo=UTC)
    fresh_ts = (now - timedelta(seconds=30)).isoformat()
    stale_ts = (now - timedelta(hours=2)).isoformat()
    thresholds = {UNKNOWN_SHARE_THRESHOLD_KEY: 0.05, UNRECORDED_CAUSE_THRESHOLD_KEY: 0}

    # 1. Missing private overlay thresholds -> fails closed as UNKNOWN, never CLEAR.
    out_no_cfg = detect_telemetry_completeness(spec, now=now, thresholds={})
    assert out_no_cfg.source_unknown
    assert out_no_cfg.unknown_reason == "threshold_unconfigured"

    # 2. Replay recorded #3111 bad state: 20.4% unknown lead time, 2 gaps, 8 unrecorded settlement causes.
    bad_payloads: dict[str, dict[str, Any]] = {
        "/api/telemetry/v1/process-report": {
            "generated_at": fresh_ts,
            "freshness": {"report_stale": False},
            "result": {
                "gaps": {
                    "merge_queue_ejections": "no_recorded_denominator",
                    "rework_after_merge": "no_recorded_source",
                },
                "metrics": [
                    {
                        "id": "lead_time_p50_s",
                        "this_week": {"denominator": 462, "known": 368, "unknown": 94, "unknown_share": 0.2035},
                    },
                    {
                        "id": "review_rounds_per_merged_pr",
                        "this_week": {"denominator": 462, "known": 462, "unknown": 0, "unknown_share": 0.0},
                    },
                ],
            },
        },
        "/api/telemetry/v1/errors?window=7d": {
            "generated_at": fresh_ts,
            "freshness": {},
            "result": {
                "unknown_by_reason": {"settlement_cause_not_recorded": 8},
            },
        },
    }

    def bad_fetch(url: str, _timeout: float) -> dict[str, Any]:
        for suffix, body in bad_payloads.items():
            if url.endswith(suffix):
                return body
        raise AssertionError(f"unexpected URL {url}")

    out_bad = detect_telemetry_completeness(spec, now=now, thresholds=thresholds, fetcher=bad_fetch)
    assert not out_bad.source_unknown
    by_subj = {r.subject: r for r in out_bad.readings}
    assert set(by_subj) == {
        "unknown-share:lead_time_p50_s",
        "missing-source:merge_queue_ejections",
        "missing-source:rework_after_merge",
        "settlement-cause-unrecorded",
    }
    assert by_subj["unknown-share:lead_time_p50_s"].metric_value == pytest.approx(0.2035)
    assert by_subj["settlement-cause-unrecorded"].metric_value == 8.0

    # 3. Stale cached read -> UNKNOWN (never CLEAR, never BREACHED).
    stale_payloads = {
        "/api/telemetry/v1/process-report": {
            "generated_at": stale_ts,
            "freshness": {"report_stale": False},
            "result": {"gaps": {}, "metrics": []},
        },
        "/api/telemetry/v1/errors?window=7d": {
            "generated_at": fresh_ts,
            "freshness": {},
            "result": {"unknown_by_reason": {}},
        },
    }

    def stale_fetch(url: str, _timeout: float) -> dict[str, Any]:
        for suffix, body in stale_payloads.items():
            if url.endswith(suffix):
                return body
        raise AssertionError(url)

    out_stale = detect_telemetry_completeness(spec, now=now, thresholds=thresholds, fetcher=stale_fetch)
    assert out_stale.source_unknown
    assert out_stale.unknown_reason == "telemetry_source_stale"

    # 4. Healthy control -> CLEAR.
    clean_payloads = {
        "/api/telemetry/v1/process-report": {
            "generated_at": fresh_ts,
            "freshness": {"report_stale": False},
            "result": {
                "gaps": {},
                "metrics": [
                    {
                        "id": "lead_time_p50_s",
                        "this_week": {"denominator": 400, "known": 396, "unknown": 4, "unknown_share": 0.01},
                    },
                ],
            },
        },
        "/api/telemetry/v1/errors?window=7d": {
            "generated_at": fresh_ts,
            "freshness": {},
            "result": {"unknown_by_reason": {}},
        },
    }

    def clean_fetch(url: str, _timeout: float) -> dict[str, Any]:
        for suffix, body in clean_payloads.items():
            if url.endswith(suffix):
                return body
        raise AssertionError(url)

    out_clean = detect_telemetry_completeness(spec, now=now, thresholds=thresholds, fetcher=clean_fetch)
    assert not out_clean.source_unknown
    assert len(out_clean.readings) == 1
    assert out_clean.readings[0].status is ReadingStatus.CLEAR

    # 5. F16: fresh report with per-measure null denominator + reason='telemetry_log_missing' emits UNKNOWN for that measure.
    missing_log_payloads = {
        "/api/telemetry/v1/process-report": {
            "generated_at": fresh_ts,
            "freshness": {"report_stale": False},
            "result": {
                "gaps": {},
                "metrics": [
                    {
                        "id": "lead_time_p50_s",
                        "this_week": {
                            "value": None,
                            "denominator": None,
                            "known": None,
                            "unknown": None,
                            "unknown_share": None,
                            "reason": "telemetry_log_missing",
                        },
                    },
                ],
            },
        },
        "/api/telemetry/v1/errors?window=7d": {
            "generated_at": fresh_ts,
            "freshness": {},
            "result": {"unknown_by_reason": {}},
        },
    }

    def missing_log_fetch(url: str, _timeout: float) -> dict[str, Any]:
        for suffix, body in missing_log_payloads.items():
            if url.endswith(suffix):
                return body
        raise AssertionError(url)

    out_unavail = detect_telemetry_completeness(spec, now=now, thresholds=thresholds, fetcher=missing_log_fetch)
    assert not out_unavail.source_unknown
    by_subj_unavail = {r.subject: r for r in out_unavail.readings}
    assert "unknown-share:lead_time_p50_s" in by_subj_unavail
    assert by_subj_unavail["unknown-share:lead_time_p50_s"].status is ReadingStatus.UNKNOWN
    assert by_subj_unavail["unknown-share:lead_time_p50_s"].reason_code == "telemetry_measure_unavailable"


@pytest.mark.parametrize(
    ("metrics", "expected"),
    [
        ([], ReadingStatus.UNKNOWN),
        ([None, {}], ReadingStatus.UNKNOWN),
        ([{"id": "lead_time", "this_week": {}}], ReadingStatus.UNKNOWN),
        ([{"id": "lead_time", "this_week": {"denominator": 12, "unknown_share": None}}], ReadingStatus.UNKNOWN),
        ([{"id": "lead_time", "this_week": {"denominator": True, "unknown_share": 0.0}}], ReadingStatus.UNKNOWN),
        # A measured week with no events is distinct from a missing measurement.
        ([{"id": "lead_time", "this_week": {"denominator": 0, "unknown_share": None}}], ReadingStatus.CLEAR),
    ],
)
def test_unusable_process_metrics_cannot_clear_a_telemetry_incident(
    metrics: list[Any], expected: ReadingStatus,
) -> None:
    """A fresh envelope and healthy settlement feed cannot establish that measurements recovered."""
    spec = load_registry(check_imports=False, check_runbooks=False).by_id("telemetry-completeness")
    assert spec is not None
    now = datetime(2026, 12, 20, tzinfo=UTC)

    def fetch(url: str, _timeout: float) -> dict[str, Any]:
        result: dict[str, Any] = {"metrics": metrics} if url.endswith("/process-report") else {"unknown_by_reason": {}}
        return {"generated_at": now.isoformat(), "result": result}

    output = detect_telemetry_completeness(
        spec, now=now, fetcher=fetch,
        thresholds={UNKNOWN_SHARE_THRESHOLD_KEY: 0.05, UNRECORDED_CAUSE_THRESHOLD_KEY: 0},
    )
    assert output.source_unknown == (expected is ReadingStatus.UNKNOWN)
    assert [reading.status for reading in output.readings] == [expected]


def test_operator_cli_signed_out_and_monitor_health_detectors() -> None:
    """Defect class: CLI sign-out or Monitor outage goes undetected or stale alerts falsely clear (AC-07)."""
    reg = load_registry(check_imports=False, check_runbooks=False)
    cli_spec = reg.by_id("operator-cli-signed-out")
    health_spec = reg.by_id("monitor-api-unhealthy")
    assert cli_spec is not None and health_spec is not None
    now = datetime(2026, 12, 20, 21, 30, tzinfo=UTC)

    out_breached = detect_operator_cli_signed_out(
        cli_spec,
        now=now,
        fetcher=lambda _u, _t: {
            "status": "ok",
            "observed_at": (now - timedelta(seconds=10)).isoformat(),
            "alerts": [
                {"alertname": "CliHealthSignedOut", "subject": "claude"},
                {"alertname": "CliHealthSignedOut", "subject": "Cursor agent"},
            ],
        },
    )
    assert not out_breached.source_unknown
    subjects = {r.subject: r for r in out_breached.readings}
    assert "cli:claude" in subjects and subjects["cli:claude"].status is ReadingStatus.BREACHED
    # F5: Monitor display labels with spaces ('Cursor agent') normalize to ledger-safe identifiers.
    assert "cli:cursor-agent" in subjects
    assert subjects["cli:cursor-agent"].evidence_ref == "alert:CliHealthSignedOut:cli:cursor-agent"

    out_stale = detect_operator_cli_signed_out(
        cli_spec,
        now=now,
        fetcher=lambda _u, _t: {
            "status": "ok",
            "observed_at": (now - timedelta(minutes=10)).isoformat(),
            "alerts": [],
        },
    )
    assert out_stale.source_unknown
    assert out_stale.unknown_reason == "alerts_source_stale"

    out_down = detect_monitor_health(
        health_spec,
        now=now,
        fetcher=lambda _u, _t: (_ for _ in ()).throw(OSError("connection refused")),
    )
    assert out_down.readings[0].status is ReadingStatus.BREACHED

    out_up = detect_monitor_health(health_spec, now=now, fetcher=lambda _u, _t: {"status": "ok"})
    assert out_up.readings[0].status is ReadingStatus.CLEAR


def test_external_alert_enforces_strict_opaque_template_and_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defect class: external notification leaks signal name, host, IP, secret, or passes on scanner failure (AC-05)."""
    now = datetime(2026, 12, 20, 21, 45, tzinfo=UTC)
    ref = "SIG-ABCDEF012345"

    # Normal render contains ONLY level, opaque category, case_ref, and UTC time.
    clean = render_opaque_external_alert(
        level="act-now",
        opaque_category="auth",
        case_ref=ref,
        occurred_at=now,
    )
    assert not clean.failed_closed
    assert clean.subject == "ACT NOW | auth | SIG-ABCDEF012345"
    assert clean.body == "ACT NOW | category=auth | case=SIG-ABCDEF012345 | 2026-12-20T21:45:00Z | open Monitor"
    assert "CliHealthSignedOut" not in clean.body
    assert "backup" not in clean.body

    # Any non-opaque enrichment is stripped (fails closed).
    stripped = render_opaque_external_alert(
        level="act-now",
        opaque_category="backup",
        case_ref=ref,
        occurred_at=now,
        candidate_body="Secondary database backup overdue on 192.0.2.5",
    )
    assert stripped.failed_closed
    assert stripped.fail_reason == "non_opaque_payload_stripped"
    assert "backup overdue" not in stripped.body
    assert "192.0.2.5" not in stripped.body

    # Canary or scanner exception fails closed to opaque ops fallback.
    canary_hit = render_opaque_external_alert(
        level="act-now",
        opaque_category="auth",
        case_ref=ref,
        occurred_at=now,
        canaries=("auth",),
    )
    assert canary_hit.failed_closed
    assert canary_hit.fail_reason == "opsec_or_secret_finding"
    assert "category=ops" in canary_hit.body

    monkeypatch.setattr(
        "lu_machinery.signals.notify.scan_text",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("scanner crash")),
    )
    err_fallback = render_opaque_external_alert(
        level="act-now",
        opaque_category="security",
        case_ref=ref,
        occurred_at=now,
    )
    assert err_fallback.failed_closed
    assert err_fallback.fail_reason == "scanner_error"
    assert "category=ops" in err_fallback.body


def test_escalation_schedule_immediate_operator_vs_standard_act_now_and_ack() -> None:
    """Defect class: operator-only signal waits behind CTO hop, or provider acceptance stops escalation (AC-07)."""
    reg = load_registry(check_imports=False, check_runbooks=False)
    op_spec = reg.by_id("operator-cli-signed-out")
    mon_spec = reg.by_id("monitor-api-unhealthy")
    assert op_spec is not None and mon_spec is not None
    t0 = datetime(2026, 12, 20, 20, 0, tzinfo=UTC)

    # Operator-only signal pages owner_channel immediately at t=0 (no 10m CTO delay).
    op_case = CaseState(
        case_id="operator-cli-signed-out:occ-1",
        case_ref="SIG-111111111111",
        signal_id=op_spec.id,
        subject="cli:claude",
        occurrence_id="occ-1",
        status="open",
        first_observed_at=t0,
        last_event="observed",
        last_event_at=t0,
        escalation_stage=0,
    )
    d0 = evaluate_escalation(spec=op_spec, case=op_case, now=t0)
    assert d0.should_notify and d0.target == "owner_channel" and d0.stage == 1

    # Standard act-now: 0m owner_lane -> 10m cto -> 30m owner_channel -> 60m missed_target.
    mon_case = CaseState(
        case_id="monitor-api-unhealthy:occ-1",
        case_ref="SIG-222222222222",
        signal_id=mon_spec.id,
        subject="monitor-api",
        occurrence_id="occ-1",
        status="open",
        first_observed_at=t0,
        last_event="notified",
        last_event_at=t0,
        escalation_stage=1,
    )
    # Provider acceptance ('notified') does NOT prevent 10m escalation to CTO.
    d10 = evaluate_escalation(spec=mon_spec, case=mon_case, now=t0 + timedelta(minutes=10))
    assert d10.should_notify and d10.target == "cto" and d10.stage == 2

    mon_case_s2 = CaseState(**{**mon_case.__dict__, "escalation_stage": 2})
    d30 = evaluate_escalation(spec=mon_spec, case=mon_case_s2, now=t0 + timedelta(minutes=30))
    assert d30.should_notify and d30.target == "owner_channel" and d30.stage == 3

    mon_case_s4 = CaseState(**{**mon_case.__dict__, "escalation_stage": 4})
    d60 = evaluate_escalation(spec=mon_spec, case=mon_case_s4, now=t0 + timedelta(minutes=60))
    assert d60.should_notify and d60.missed_target and d60.stage == 5

    # Authenticated acknowledgement pauses escalation until follow-through deadline expires.
    ack_case = CaseState(
        **{
            **mon_case.__dict__,
            "status": "acknowledged",
            "acknowledged_by": "claude-infra",
            "follow_through_deadline_at": t0 + timedelta(hours=2),
        }
    )
    assert not evaluate_escalation(spec=mon_spec, case=ack_case, now=t0 + timedelta(hours=1)).should_notify
    d_expired = evaluate_escalation(spec=mon_spec, case=ack_case, now=t0 + timedelta(hours=2, minutes=1))
    assert d_expired.should_notify and d_expired.reason_code == "ack_follow_through_expired"


def test_external_heartbeat_sends_empty_head_with_opaque_user_agent_and_redacts_url() -> None:
    """Defect class: heartbeat leaks logs/body/identifying headers or exposes secret ping URL (AC-07, Neon C5)."""
    received: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_HEAD(self) -> None:
            received.append({
                "method": "HEAD",
                "path": self.path,
                "ua": self.headers.get("User-Agent"),
                "content_length": self.headers.get("Content-Length"),
            })
            self.send_response(200)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.handle_request, daemon=True)
    thread.start()
    try:
        secret_token = "opaque-secret-ping-998877"
        ok, detail = ping_external_heartbeat(url=f"http://127.0.0.1:{port}/{secret_token}", method="HEAD")
    finally:
        thread.join(timeout=5.0)
        server.server_close()

    assert ok
    assert detail == "heartbeat_ok:200"
    assert secret_token not in detail
    assert len(received) == 1
    assert received[0]["method"] == "HEAD"
    assert received[0]["ua"] == HEARTBEAT_USER_AGENT
    assert received[0]["content_length"] is None

    # POST method is explicitly refused.
    ok_post, detail_post = ping_external_heartbeat(url=f"http://127.0.0.1:{port}/secret", method="POST")
    assert not ok_post and detail_post == "heartbeat_method_forbidden"


def test_fleet_comms_notifier_publishes_durable_message_and_returns_receipt(tmp_path: Path) -> None:
    """Defect class: FleetCommsNotifier passes invalid AuthorityService arguments or mishandles AuthorityMessage."""
    from lu_machinery.fleet_comms.authority import AuthorityService

    plane = tmp_path / "plane"
    with AuthorityService(root=plane) as svc:
        svc.create_channel("cto", subscribers=("claude-cto",))

    notifier = FleetCommsNotifier(sender="signal-loop", plane_root=plane)
    receipt = notifier.send(
        recipient="claude-cto",
        channel="cto",
        body="[signal:retro-decisions-overdue] case=SIG-ABCDEF012345 test proposal",
        idempotency_key="signal-test-idem-1",
        correlation_id="signal:retro-decisions-overdue:occ-test",
    )
    assert receipt.ok, receipt.error
    assert receipt.receipt_id is not None and receipt.receipt_id.startswith("message_")
    assert receipt.channel == "fleet-comms:cto"
    assert receipt.recipient == "claude-cto"

    # Exact repeat with the same idempotency_key returns the same durable message_id without duplicating.
    repeat = notifier.send(
        recipient="claude-cto",
        channel="cto",
        body="[signal:retro-decisions-overdue] case=SIG-ABCDEF012345 test proposal",
        idempotency_key="signal-test-idem-1",
        correlation_id="signal:retro-decisions-overdue:occ-test",
    )
    assert repeat.ok
    assert repeat.receipt_id == receipt.receipt_id


def test_smtp_notifier_omits_internal_headers_verifies_tls_and_refuses_plaintext_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: SMTP egress leaks internal signal ID in headers, skips TLS cert verification, or authenticates in plaintext (AC-05, F3, F4)."""
    now = datetime(2026, 12, 20, 21, 45, tzinfo=UTC)
    alert = render_opaque_external_alert(
        level="act-now",
        opaque_category="auth",
        case_ref="SIG-ABCDEF012345",
        occurred_at=now,
    )
    captured: dict[str, Any] = {}

    class _FakeSMTP:
        def __init__(self, host: str, port: int, timeout: float = 10.0) -> None:
            captured["host"] = host
            captured["port"] = port

        def __enter__(self) -> _FakeSMTP:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def starttls(self, *, context: ssl.SSLContext | None = None) -> None:
            captured["tls_context"] = context

        def login(self, user: str, password: str) -> None:
            captured["login_called"] = True

        def send_message(self, msg: Any) -> dict[str, Any]:
            captured["raw_msg"] = msg.as_string()
            captured["headers"] = list(msg.keys())
            return {}

    monkeypatch.setattr("smtplib.SMTP", _FakeSMTP)

    # 1. Authenticated SMTP without STARTTLS MUST be refused before connecting or logging in (F4).
    plaintext_sender = StandaloneEmailNotifier(
        host="smtp.example.invalid",
        port=587,
        username="alerts-user",
        password="dummy-fixture-password",
        mail_from="from@example.invalid",
        mail_to="to@example.invalid",
        use_starttls=False,
    )
    refused = plaintext_sender.send(
        alert=alert,
        case_ref="SIG-ABCDEF012345",
        idempotency_key="signal-esc:operator-cli-signed-out:occ-1234:s1",
    )
    assert not refused.ok
    assert refused.error == "smtp_auth_requires_tls"
    assert "login_called" not in captured

    # 2. Authenticated STARTTLS passes verifying SSLContext and strips internal idempotency/signal IDs (F3, F4).
    tls_sender = StandaloneEmailNotifier(
        host="smtp.example.invalid",
        port=587,
        username="alerts-user",
        password="dummy-fixture-password",
        mail_from="from@example.invalid",
        mail_to="to@example.invalid",
        use_starttls=True,
    )
    ok_receipt = tls_sender.send(
        alert=alert,
        case_ref="SIG-ABCDEF012345",
        idempotency_key="signal-esc:operator-cli-signed-out:occ-1234:s1",
    )
    assert ok_receipt.ok
    ctx = captured["tls_context"]
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True
    assert set(captured["headers"]) == {"Subject", "From", "To", "X-Signal-Case-Ref", "Content-Type", "Content-Transfer-Encoding", "MIME-Version"}
    assert "operator-cli-signed-out" not in captured["raw_msg"]
    assert "X-Signal-Idempotency-Key" not in captured["raw_msg"]


def test_escalation_failover_proceeds_after_earlier_stage_failures() -> None:
    """Defect class: failed earlier-stage deliveries exhaust a shared counter and suppress CTO or missed-target escalation (F10)."""
    from lu_machinery.signals.ledger import reconstruct_cases_from_rows

    reg = load_registry(check_imports=False, check_runbooks=False)
    spec = reg.by_id("monitor-api-unhealthy")
    assert spec is not None
    t0 = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)

    # Simulate failed stage-1 owner_lane deliveries at minutes 0, 5, and 9 (exhausting stage 1 retries).
    rows: list[dict[str, Any]] = [
        {
            "case_id": "monitor-api-unhealthy:occ-f10",
            "case_ref": "SIG-F10000000001",
            "signal_id": spec.id,
            "subject": "monitor-api",
            "occurrence_id": "occ-f10",
            "event": "observed",
            "actor": "signal-loop",
            "metadata": {"owner": spec.owner},
            "occurred_at": t0,
        }
    ]
    for minute in (0, 5, 9):
        rows.append(
            {
                "case_id": "monitor-api-unhealthy:occ-f10",
                "case_ref": "SIG-F10000000001",
                "signal_id": spec.id,
                "subject": "monitor-api",
                "occurrence_id": "occ-f10",
                "event": "escalated",
                "actor": "signal-loop",
                "metadata": {"stage": 1, "target": "owner_lane", "delivery_ok": False},
                "occurred_at": t0 + timedelta(minutes=minute),
            }
        )
    case_after_s1_fails = reconstruct_cases_from_rows(rows)["monitor-api-unhealthy:occ-f10"]
    assert case_after_s1_fails.escalation_stage == 0
    assert case_after_s1_fails.failed_attempts_for_stage(1) == 3

    # At minute 15, CTO stage (stage 2) MUST be selected despite stage 1 exhausting retries!
    d15 = evaluate_escalation(spec=spec, case=case_after_s1_fails, now=t0 + timedelta(minutes=15))
    assert d15.should_notify is True
    assert d15.stage == 2
    assert d15.target == "cto"
    assert d15.reason_code == "act_now_escalate_cto_10m"

    # Even if CTO (stage 2) also fails 3 times, minute 30 MUST fail over to owner_channel (stage 3).
    for minute in (10, 15, 20):
        rows.append(
            {
                "case_id": "monitor-api-unhealthy:occ-f10",
                "case_ref": "SIG-F10000000001",
                "signal_id": spec.id,
                "subject": "monitor-api",
                "occurrence_id": "occ-f10",
                "event": "escalated",
                "actor": "signal-loop",
                "metadata": {"stage": 2, "target": "cto", "delivery_ok": False},
                "occurred_at": t0 + timedelta(minutes=minute),
            }
        )
    case_after_s2_fails = reconstruct_cases_from_rows(rows)["monitor-api-unhealthy:occ-f10"]
    d30 = evaluate_escalation(spec=spec, case=case_after_s2_fails, now=t0 + timedelta(minutes=30))
    assert d30.should_notify is True
    assert d30.stage == 3
    assert d30.target == "owner_channel"

    # Even if stage 3 and stage 4 fail, minute 65 MUST select stage 5 with missed_target=True!
    for stg, mins in ((3, (30, 35, 40)), (4, (45, 50, 55))):
        for minute in mins:
            rows.append(
                {
                    "case_id": "monitor-api-unhealthy:occ-f10",
                    "case_ref": "SIG-F10000000001",
                    "signal_id": spec.id,
                    "subject": "monitor-api",
                    "occurrence_id": "occ-f10",
                    "event": "escalated",
                    "actor": "signal-loop",
                    "metadata": {"stage": stg, "target": "owner_channel", "delivery_ok": False},
                    "occurred_at": t0 + timedelta(minutes=minute),
                }
            )
    case_after_s4_fails = reconstruct_cases_from_rows(rows)["monitor-api-unhealthy:occ-f10"]
    d65 = evaluate_escalation(spec=spec, case=case_after_s4_fails, now=t0 + timedelta(minutes=65))
    assert d65.should_notify is True
    assert d65.stage == 5
    assert d65.target == "owner_channel"
    assert d65.missed_target is True

    # F10 (this-week): 3 failed SMTP deliveries at 36h exhaust that window (37h),
    # then resume with a fresh retry budget at subsequent daily windows (48h, 72h, 168h).
    tw_spec = reg.by_id("telemetry-completeness")
    assert tw_spec is not None
    tw_rows: list[dict[str, Any]] = [
        {
            "case_id": "telemetry-completeness:occ-tw-f10",
            "case_ref": "SIG-F10000000002",
            "signal_id": tw_spec.id,
            "subject": "unknown-share:lead_time_p50_s",
            "occurrence_id": "occ-tw-f10",
            "event": "observed",
            "actor": "signal-loop",
            "metadata": {"owner": tw_spec.owner},
            "occurred_at": t0,
        }
    ]
    for offset_min in (0, 5, 10):
        tw_rows.append(
            {
                "case_id": "telemetry-completeness:occ-tw-f10",
                "case_ref": "SIG-F10000000002",
                "signal_id": tw_spec.id,
                "subject": "unknown-share:lead_time_p50_s",
                "occurrence_id": "occ-tw-f10",
                "event": "escalated",
                "actor": "signal-loop",
                "metadata": {"stage": 3, "target": "owner_channel", "delivery_ok": False},
                "occurred_at": t0 + timedelta(hours=36, minutes=offset_min),
            }
        )
    tw_case = reconstruct_cases_from_rows(tw_rows)["telemetry-completeness:occ-tw-f10"]
    d37 = evaluate_escalation(spec=tw_spec, case=tw_case, now=t0 + timedelta(hours=37))
    assert d37.should_notify is False and d37.reason_code == "stage_retries_exhausted"
    for resume_hour in (48, 72, 168):
        d_res = evaluate_escalation(spec=tw_spec, case=tw_case, now=t0 + timedelta(hours=resume_hour))
        assert d_res.should_notify is True and d_res.stage == 3 and d_res.target == "owner_channel"

    # F10 (expired acknowledgement on this-week): bounded retry within window, refreshes next day, stops after delivery.
    ack_rows: list[dict[str, Any]] = [
        {
            "case_id": "telemetry-completeness:occ-ack-f10",
            "case_ref": "SIG-F10000000003",
            "signal_id": tw_spec.id,
            "subject": "unknown-share:lead_time_p50_s",
            "occurrence_id": "occ-ack-f10",
            "event": "observed",
            "actor": "signal-loop",
            "metadata": {"owner": tw_spec.owner},
            "occurred_at": t0,
        },
        {
            "case_id": "telemetry-completeness:occ-ack-f10",
            "case_ref": "SIG-F10000000003",
            "signal_id": tw_spec.id,
            "subject": "unknown-share:lead_time_p50_s",
            "occurrence_id": "occ-ack-f10",
            "event": "acknowledged",
            "actor": "codex-monitor",
            "metadata": {"follow_through_deadline_at": (t0 + timedelta(hours=4)).isoformat()},
            "occurred_at": t0 + timedelta(minutes=10),
        },
    ]
    for offset_min in (0, 5, 10):
        ack_rows.append(
            {
                "case_id": "telemetry-completeness:occ-ack-f10",
                "case_ref": "SIG-F10000000003",
                "signal_id": tw_spec.id,
                "subject": "unknown-share:lead_time_p50_s",
                "occurrence_id": "occ-ack-f10",
                "event": "escalated",
                "actor": "signal-loop",
                "reason_code": "ack_follow_through_expired",
                "metadata": {"stage": 3, "target": "cto", "delivery_ok": False},
                "occurred_at": t0 + timedelta(hours=4, minutes=offset_min),
            }
        )
    ack_case = reconstruct_cases_from_rows(ack_rows)["telemetry-completeness:occ-ack-f10"]
    assert evaluate_escalation(spec=tw_spec, case=ack_case, now=t0 + timedelta(hours=5)).reason_code == "stage_retries_exhausted"
    d_ack_next = evaluate_escalation(spec=tw_spec, case=ack_case, now=t0 + timedelta(hours=28))
    assert d_ack_next.should_notify is True and d_ack_next.reason_code == "ack_follow_through_expired"
    # Once delivered, expired ack stops re-firing every tick.
    ack_rows.append(
        {
            "case_id": "telemetry-completeness:occ-ack-f10",
            "case_ref": "SIG-F10000000003",
            "signal_id": tw_spec.id,
            "subject": "unknown-share:lead_time_p50_s",
            "occurrence_id": "occ-ack-f10",
            "event": "escalated",
            "actor": "signal-loop",
            "reason_code": "ack_follow_through_expired",
            "metadata": {"stage": 3, "target": "cto", "delivery_ok": True},
            "occurred_at": t0 + timedelta(hours=28),
        }
    )
    ack_done = reconstruct_cases_from_rows(ack_rows)["telemetry-completeness:occ-ack-f10"]
    assert evaluate_escalation(spec=tw_spec, case=ack_done, now=t0 + timedelta(hours=29)).should_notify is False


def test_heartbeat_skips_network_request_if_setup_consumes_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: heartbeat issues HTTP HEAD request after TLS/opener setup exhausts tick deadline (F6)."""
    import urllib.request

    opened = 0

    class _CountingOpener:
        def open(self, *_args: Any, **_kwargs: Any) -> Any:
            nonlocal opened
            opened += 1
            raise AssertionError("opener.open must not be called after deadline expired during setup")

    monkeypatch.setattr(urllib.request, "build_opener", lambda *_handlers: _CountingOpener())
    clock_samples = iter([9.99, 10.02])
    ok, detail = ping_external_heartbeat(
        url="https://heartbeat.example.invalid/ping-secret",
        method="HEAD",
        timeout_s=5.0,
        deadline_monotonic=10.00,
        monotonic_fn=lambda: next(clock_samples, 10.02),
    )
    assert ok is False
    assert detail == "heartbeat_deadline_exceeded"
    assert opened == 0



def test_missing_generic_channel_does_not_swallow_or_duplicate_a_monitor_notice(tmp_path: Path) -> None:
    from lu_machinery.fleet_comms.authority import AuthorityService

    plane = tmp_path / "plane"
    notifier = FleetCommsNotifier(plane_root=plane)
    channel, recipient = resolve_lane_recipient("monitor")

    def send(key: str, body: str = "Page list unavailable") -> DeliveryReceipt:
        return notifier.send(
            recipient=recipient, channel=channel, body=body,
            idempotency_key=key, correlation_id="signal:pages",
        )

    direct = send("first")
    assert direct.ok and direct.receipt_id
    assert send("first").receipt_id == direct.receipt_id
    with AuthorityService(root=plane) as service:
        lease = service.claim_next_delivery("codex-monitor", "test-reader")
        assert lease is not None and lease.delivery.message_id == direct.receipt_id
        body = service.read_delivery_body(
            lease.delivery.delivery_id, worker_id="test-reader", fence_token=lease.fence_token,
        )
        assert body == "Page list unavailable"
        assert service.acknowledge_delivery(
            lease.delivery.delivery_id, worker_id="test-reader", fence_token=lease.fence_token,
        ).state == "acknowledged"
        assert service.claim_next_delivery("codex-monitor", "test-reader") is None
        configured = service.create_channel(channel)

    # Creating the channel between retries must neither strand nor duplicate the direct send.
    assert send("first").receipt_id == direct.receipt_id
    assert not send("first", "Different notice").ok
    with AuthorityService(root=plane) as service:
        assert service.claim_next_delivery("codex-monitor", "test-reader") is None
    routed = send("second")
    assert routed.ok and routed.receipt_id
    with AuthorityService(root=plane) as service:
        assert service.get_message(routed.receipt_id).channel_id == configured.channel_id
