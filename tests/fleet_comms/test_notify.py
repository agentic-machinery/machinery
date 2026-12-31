"""Durable delivery, retry and SMTP transport for Fleet notifications."""

from __future__ import annotations

import ssl
from pathlib import Path
from typing import Any

import pytest

from lu_machinery.fleet_comms.bottleneck_alerts import ALERT_CHANNEL
from lu_machinery.fleet_comms.notify import (
    DeliveryReceipt,
    FleetCommsNotifier,
    RenderedExternalAlert,
    StandaloneEmailNotifier,
)


def test_fleet_comms_notifier_publishes_durable_message_and_returns_receipt(tmp_path: Path) -> None:
    """Defect class: FleetCommsNotifier passes invalid AuthorityService arguments or mishandles AuthorityMessage."""
    from lu_machinery.fleet_comms.authority import AuthorityService

    plane = tmp_path / "plane"
    with AuthorityService(root=plane) as svc:
        svc.create_channel("cto", subscribers=("claude-cto",))

    notifier = FleetCommsNotifier(plane_root=plane)
    receipt = notifier.send(
        recipient="claude-cto",
        channel="cto",
        body="Worker stopped producing output",
        idempotency_key="worker-quiet-1",
        correlation_id="worker:quiet",
    )
    assert receipt.ok, receipt.error
    assert receipt.receipt_id is not None and receipt.receipt_id.startswith("message_")
    assert receipt.channel == "fleet-comms:cto"
    assert receipt.recipient == "claude-cto"

    # Exact repeat with the same idempotency_key returns the same durable message_id without duplicating.
    repeat = notifier.send(
        recipient="claude-cto",
        channel="cto",
        body="Worker stopped producing output",
        idempotency_key="worker-quiet-1",
        correlation_id="worker:quiet",
    )
    assert repeat.ok
    assert repeat.receipt_id == receipt.receipt_id


def test_smtp_notifier_omits_internal_headers_verifies_tls_and_refuses_plaintext_auth(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Defect class: SMTP egress leaks internal signal ID in headers, skips TLS cert verification, or authenticates in plaintext (AC-05, F3, F4)."""
    alert = RenderedExternalAlert("Sign-in reminder", "Please sign in again.")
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
        idempotency_key="login:fixture-account:occ-1234",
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
        idempotency_key="login:fixture-account:occ-1234",
    )
    assert ok_receipt.ok
    ctx = captured["tls_context"]
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True
    assert set(captured["headers"]) == {"Subject", "From", "To", "X-Signal-Case-Ref", "Content-Type", "Content-Transfer-Encoding", "MIME-Version"}
    assert "fixture-account" not in captured["raw_msg"]
    assert "X-Signal-Idempotency-Key" not in captured["raw_msg"]


def test_missing_generic_channel_does_not_swallow_or_duplicate_a_monitor_notice(tmp_path: Path) -> None:
    from lu_machinery.fleet_comms.authority import AuthorityService

    plane = tmp_path / "plane"
    notifier = FleetCommsNotifier(plane_root=plane)
    channel, recipient = ALERT_CHANNEL, "codex-monitor"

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
