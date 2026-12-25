"""Exercise the seat CLI against a real isolated authority store."""

from __future__ import annotations

import hashlib
import io
import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from lu_machinery import state_paths
from lu_machinery.fleet_comms import cli
from lu_machinery.fleet_comms.authority import AuthorityService, AuthorityServiceError
from lu_machinery.fleet_comms.cli import EXIT_ERROR, EXIT_NOT_FOUND, EXIT_OK, main
from tests.host_context.conftest import host_layout as host_layout

pytestmark = pytest.mark.usefixtures("placeholder_seats_registered")
SUPERVISORY_INBOX = "supervisor:epic:9999"


@pytest.fixture
def plane(tmp_path, monkeypatch):
    root = tmp_path / "plane"
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(root))
    # Delivery operations must not depend on the legacy broker.
    monkeypatch.setenv("AB_DB_PATH", str(tmp_path / "unused-legacy.db"))
    return root


def publish(root, *, kind="message", recipient="codex"):
    with AuthorityService(root=root) as service:
        return service.publish_message(
            sender="operator", body="private body sentinel", recipients=(recipient,),
            kind=kind, idempotency_key="delivery-cli-test",
        )


def test_path_only_report_would_be_lost_when_its_file_is_deleted(plane, capsys, monkeypatch):
    path = plane.parent / "report.txt"
    path.write_text("Report content belongs in the message body.")
    body = f" \t{path}:12\n"
    assert main(["channel", "create", "reports"]) == EXIT_OK
    capsys.readouterr()
    monkeypatch.setattr("sys.stdin", io.StringIO(body))
    assert main([
        "channel", "publish", "reports", "-", "--sender", "operator", "--source", "test",
        "--recipient", "codex", "--idempotency-key", "path-only-report",
    ]) == EXIT_ERROR
    output = capsys.readouterr()
    assert "message_body_path_only: put the content in the message body" in output.err
    with AuthorityService(root=plane) as service:
        with pytest.raises(AuthorityServiceError, match="message_body_path_only"):
            service.publish_message(sender="operator", body=body, recipients=("codex",))
        assert service.store.connection.execute("SELECT COUNT(*) FROM comms_messages").fetchone()[0] == 0
        assert service.claim_next_delivery("codex", "seat-1") is None

    report = f" \nReport complete; evidence is in {path}:12.\n"
    monkeypatch.setattr("sys.stdin", io.StringIO(report))
    assert main([
        "channel", "publish", "reports", "-", "--sender", "operator", "--source", "test",
        "--recipient", "codex", "--idempotency-key", "report-with-citation",
    ]) == EXIT_OK
    capsys.readouterr()
    path.unlink()
    delivery = claim(capsys)
    assert read_body(capsys, delivery)["body"] == report


def invoke(capsys, *args, expected=EXIT_OK):
    assert main(["deliveries", *args]) == expected
    output = capsys.readouterr()
    assert output.err == ""
    assert "private body sentinel" not in output.out
    payload = json.loads(output.out)
    assert payload["content_included"] is False
    return payload


def test_lost_wake_on_restart_with_already_queued_delivery(plane, capsys, monkeypatch):
    message = publish(plane)
    monkeypatch.setattr(cli, "sleep", lambda _: pytest.fail("wait slept past queued mail"))
    result = invoke(capsys, "wait", "--recipient", "codex", "--timeout", "60")
    assert result["result"] == "pending"
    assert result["ids"] == [message.message_id]
    assert result["count"] == 1
    assert invoke(capsys, "status", message.delivery_ids[0])["state"] == "queued"


def test_lost_wake_when_mail_arrives_during_wait(plane, capsys, monkeypatch):
    with AuthorityService(root=plane):
        pass
    published = []

    def deliver(seconds):
        assert 0 < seconds <= 1 and not published
        published.append(publish(plane))

    monkeypatch.setattr(cli, "sleep", deliver)
    result = invoke(capsys, "wait", "--recipient", "codex", "--timeout", "60")
    assert result["result"] == "pending"
    assert result["ids"] == [published[0].message_id]


def test_lost_wake_timeout_ignores_other_inboxes_and_bounds_final_sleep(plane, capsys, monkeypatch):
    publish(plane, recipient="other")
    ticks = iter([0.0, 0.0, 1.0, 1.25])
    sleeps = []
    monkeypatch.setattr(cli, "monotonic", lambda: next(ticks))
    monkeypatch.setattr(cli, "sleep", sleeps.append)
    result = invoke(capsys, "wait", "--recipient", "codex", "--timeout", "1.25")
    assert result["result"] == "timeout"
    assert result["count"] == 0
    assert sleeps == [1.0, 0.25]


def test_lost_wake_unavailable_store_cannot_look_like_timeout(plane, capsys):
    result = invoke(capsys, "wait", "--recipient", "codex", "--timeout", "0", expected=EXIT_ERROR)
    assert result["result"] == "unknown"
    assert result["reason"] == "pending_delivery_store_unavailable"
    assert result["count"] is None
    assert not plane.exists()


@pytest.mark.parametrize("timeout", ["-1", "nan", "inf"])
def test_invalid_timeout_cannot_leave_wait_unbounded(plane, capsys, timeout):
    with pytest.raises(SystemExit) as exc:
        main(["deliveries", "wait", "--recipient", "codex", "--timeout", timeout])
    assert exc.value.code == cli.EXIT_USAGE
    assert "finite and non-negative" in capsys.readouterr().err


def claim(capsys, *, worker="seat-1", recipient="codex", expected=EXIT_OK):
    return invoke(
        capsys, "claim", "--recipient", recipient, "--worker-id", worker, expected=expected,
    )


def test_expire_stale_preserves_fresh_historical_alias_delivery(plane, capsys, monkeypatch):
    """Defect class: expire-stale expires a fresh delivery to a historical alias."""
    from lu_machinery.fleet_comms import authority

    load_roster = authority._load_roster

    def roster():
        names, complete = load_roster()
        return names - {"cursor"}, complete

    # The fixture registers bare providers for other delivery tests.
    monkeypatch.setattr(authority, "_load_roster", roster)
    alias = "cursor-monitor"
    unregistered = "unregistered-fixture-recipient"
    delivery_ids = {}
    with AuthorityService(root=plane) as service, service._write_transaction():
        for recipient in (alias, unregistered):
            message = service._publish_message_tx(
                sender="operator", body="historical fixture", channel=None, targets=None, kind="message",
                imported_recipients=(recipient,), imported_source="test-legacy",
                idempotency_key=f"legacy-{recipient}",
            )
            delivery_ids[recipient] = message.delivery_ids[0]

    assert invoke(capsys, "pending", "--recipient", alias)["count"] == 1
    for name in ("cursor", unregistered):
        assert invoke(capsys, "pending", "--recipient", name, expected=EXIT_ERROR)["reason"] == (
            "recipient_not_registered"
        )

    dry = invoke(capsys, "expire-stale")
    assert dry["unreadable_expired"] is None
    for delivery_id in delivery_ids.values():
        assert invoke(capsys, "status", delivery_id)["state"] == "queued"

    applied = invoke(capsys, "expire-stale", "--apply")
    assert invoke(capsys, "status", delivery_ids[alias])["state"] == "queued"
    assert invoke(capsys, "status", delivery_ids[unregistered])["state"] == "expired"
    assert dry["matched"] == applied["expired"] == 0
    expected_unreadable = {
        "deliveries": 1,
        "recipient_not_registered": 1,
        "recipient_settled": 0,
        "subscriptions": 0,
        "roster_complete": True,
    }
    assert dry["unreadable"] == applied["unreadable_expired"] == expected_unreadable
    assert invoke(capsys, "pending", "--recipient", alias)["count"] == 1
    assert claim(capsys, recipient=alias)["delivery_id"] == delivery_ids[alias]
    assert claim(capsys, recipient=unregistered, expected=EXIT_ERROR)["error"] == "recipient_not_registered"


@pytest.mark.parametrize("operation", ["receive", "claim"])
def test_receive_and_claim_on_empty_inbox_exit_zero_with_null_delivery(plane, capsys, operation):
    """Defect class: a normal empty answer exits non-zero, so every idle inbox check reads as a failed command."""
    result = invoke(capsys, operation, "--recipient", "codex", "--worker-id", "seat-1")
    assert result == {"delivery": None, "content_included": False}


def fenced(operation, delivery, *, worker="seat-1", token=None):
    return [
        operation, delivery["delivery_id"], "--worker-id", worker,
        "--fence-token", str(delivery["fence_token"] if token is None else token),
    ]


def test_delivery_claim_status_ack_and_idempotent_ack(plane, capsys):
    message = publish(plane)
    delivery = claim(capsys)
    assert delivery["delivery_id"] == message.delivery_ids[0]
    assert delivery["message_id"] == message.message_id
    assert delivery["body_artifact_id"] == message.body_artifact_id
    assert delivery["content_sha256"] == hashlib.sha256(b"private body sentinel").hexdigest()
    assert delivery["fence_token"] == 1
    assert delivery["lease_owner"] == "seat-1"
    assert delivery["state"] == "running"
    status = invoke(capsys, "status", delivery["delivery_id"])
    assert status["state"] == "running"
    first = invoke(capsys, *fenced("ack", delivery))
    assert first["state"] == "acknowledged"
    assert invoke(capsys, *fenced("ack", delivery)) == first
    assert invoke(capsys, "status", delivery["delivery_id"]) == first
    assert claim(capsys)["delivery"] is None
    assert not (plane.parent / "unused-legacy.db").exists()


def test_delivery_recipient_and_worker_mismatch_fail_closed(plane, capsys):
    message = publish(plane)
    assert claim(capsys, recipient="other")["delivery"] is None
    assert invoke(capsys, "status", message.delivery_ids[0])["state"] == "queued"
    delivery = claim(capsys)
    assert claim(capsys, worker="other")["delivery"] is None
    result = invoke(capsys, *fenced("ack", delivery, worker="other"), expected=EXIT_ERROR)
    assert result["error"] == "stale_delivery_lease"
    assert invoke(capsys, "status", delivery["delivery_id"])["state"] == "running"


def test_delivery_ack_artifact_and_conflicting_replay(plane, capsys):
    message = publish(plane)
    delivery = claim(capsys)
    args = [*fenced("ack", delivery), "--acknowledgment-artifact-id"]
    result = invoke(capsys, *args, "missing", expected=EXIT_ERROR)
    assert result["error"] == "artifact_not_found"
    first = invoke(capsys, *args, message.body_artifact_id)
    assert first["acknowledgment_artifact_id"] == message.body_artifact_id
    assert first["terminal_sha256"] == message.content_sha256
    assert invoke(capsys, *args, message.body_artifact_id) == first
    result = invoke(capsys, *fenced("ack", delivery), expected=EXIT_ERROR)
    assert result["error"] == "terminalization_conflict"


def test_delivery_ack_refuses_retention_removed_artifact_without_losing_lease(plane, capsys):
    """#12573, CTO-approved: an unreadable artifact must not acknowledge a delivery."""
    from datetime import UTC, datetime, timedelta

    with AuthorityService(root=plane) as service:
        done = service.publish_message(sender="operator", body="old body", recipients=("codex",))
        lease = service.claim_next_delivery("codex", "old-seat")
        service.acknowledge_delivery(
            lease.delivery.delivery_id, worker_id="old-seat", fence_token=lease.fence_token
        )
        assert service.store.expire_message_blobs(
            apply=True, now=datetime.now(UTC) + timedelta(days=60)
        ).removed == 1
        assert not service.store.get(done.body_artifact_id).blob_path.is_file()
    live = publish(plane)
    delivery = claim(capsys)
    status_before = invoke(capsys, "status", delivery["delivery_id"])
    with AuthorityService(root=plane) as service:
        attempt_before = dict(service._conn.execute(
            "SELECT * FROM authority_delivery_attempts WHERE delivery_id = ?",
            (delivery["delivery_id"],),
        ).fetchone())
    args = [*fenced("ack", delivery), "--acknowledgment-artifact-id"]
    result = invoke(capsys, *args, done.body_artifact_id, expected=EXIT_ERROR)
    assert result == {"content_included": False, "error": "artifact_expired"}
    assert invoke(capsys, "status", delivery["delivery_id"]) == status_before
    with AuthorityService(root=plane) as service:
        assert dict(service._conn.execute(
            "SELECT * FROM authority_delivery_attempts WHERE delivery_id = ?",
            (delivery["delivery_id"],),
        ).fetchone()) == attempt_before
    assert invoke(capsys, *args, live.body_artifact_id)["state"] == "acknowledged"


def test_delivery_stale_fence_after_reclaim(plane, capsys):
    publish(plane)
    # An expired real lease avoids sleeps and proves a previous worker is fenced.
    with AuthorityService(root=plane) as service:
        old = service.claim_next_delivery("codex", "old-seat", now="2000-01-01T00:00:00Z")
    current = claim(capsys)
    assert current["fence_token"] > old.fence_token
    result = invoke(
        capsys, *fenced("ack", current, worker="old-seat", token=old.fence_token),
        expected=EXIT_ERROR,
    )
    assert result["error"] == "stale_delivery_lease"
    result = invoke(capsys, *fenced("ack", current, token=old.fence_token), expected=EXIT_ERROR)
    assert result["error"] == "stale_delivery_lease"
    assert invoke(capsys, *fenced("ack", current))["state"] == "acknowledged"


def test_supervisory_delivery_requires_current_consumption(plane, capsys):
    with pytest.raises(AuthorityServiceError, match="supervisory_recipient_required"):
        publish(plane, kind="supervisory-request")
    publish(plane, kind="supervisory-request", recipient=SUPERVISORY_INBOX)
    delivery = claim(capsys, recipient=SUPERVISORY_INBOX)
    result = invoke(capsys, *fenced("ack", delivery), expected=EXIT_ERROR)
    assert result["error"] == "supervisory_consumption_required"
    for overrides in ({"worker": "other"}, {"token": 0}):
        invoke(
            capsys, *fenced("consume", delivery, **overrides),
            "--driver-generation", "gen-1", expected=EXIT_ERROR,
        )
    result = invoke(capsys, *fenced("ack", delivery), expected=EXIT_ERROR)
    assert result["error"] == "supervisory_consumption_required"
    consumption = [*fenced("consume", delivery), "--driver-generation", "gen-1"]
    receipt = invoke(capsys, *consumption)
    assert receipt["driver_generation"] == "gen-1"
    assert receipt["replay"] is False
    assert receipt["reconciliation"] is False
    assert invoke(capsys, *consumption)["replay"] is True
    first = invoke(capsys, *fenced("ack", delivery))
    assert first["state"] == "acknowledged"
    assert invoke(capsys, *fenced("ack", delivery)) == first


def test_supervisory_delivery_successor_must_reconcile_and_consume(plane, capsys):
    publish(plane, kind="supervisory-request", recipient=SUPERVISORY_INBOX)
    with AuthorityService(root=plane) as service:
        old = service.claim_next_delivery(SUPERVISORY_INBOX, "old-seat", now="2000-01-01T00:00:00Z")
        service.record_supervisory_consumption(
            old.delivery.delivery_id, worker_id="old-seat", fence_token=old.fence_token,
            driver_generation="old-gen", now="2000-01-01T00:00:01Z",
        )
    current = claim(capsys, recipient=SUPERVISORY_INBOX)
    result = invoke(capsys, *fenced("ack", current), expected=EXIT_ERROR)
    assert result["error"] == "supervisory_consumption_required"
    receipt = invoke(capsys, *fenced("consume", current), "--driver-generation", "new-gen")
    assert receipt["reconciliation"] is True
    assert receipt["reconciled_generation"] == "old-gen"
    assert invoke(capsys, *fenced("ack", current))["state"] == "acknowledged"


def test_delivery_consume_rejects_ordinary_message(plane, capsys):
    publish(plane)
    delivery = claim(capsys)
    result = invoke(
        capsys, *fenced("consume", delivery), "--driver-generation", "gen-1", expected=EXIT_ERROR,
    )
    assert result["error"] == "not_supervisory_delivery"


def test_delivery_control_plane_refusal_is_sanitized(plane, monkeypatch, capsys):
    from lu_machinery.control_plane.storage import ControlPlaneUnsupportedComponentError

    def refuse(*_args, **_kwargs):
        raise ControlPlaneUnsupportedComponentError("private storage configuration")

    monkeypatch.setattr("lu_machinery.fleet_comms.authority.assert_component_supported", refuse)
    result = invoke(capsys, "status", "missing", expected=EXIT_ERROR)
    assert result["error"] == "delivery_store_unavailable"
    assert "private storage" not in json.dumps(result)


@pytest.mark.parametrize("operation", ["status", "ack", "consume"])
def test_delivery_missing_id(plane, capsys, operation):
    args = [operation, "missing"]
    if operation != "status":
        args += ["--worker-id", "seat-1", "--fence-token", "1"]
    if operation == "consume":
        args += ["--driver-generation", "gen-1"]
    assert invoke(capsys, *args, expected=EXIT_NOT_FOUND)["error"] == "delivery_not_found"


@pytest.mark.parametrize("flag", ["--lease-seconds", "--max-attempts"])
def test_delivery_claim_invalid_limits(plane, capsys, flag):
    publish(plane)
    result = invoke(
        capsys, "claim", "--recipient", "codex", "--worker-id", "seat-1", flag, "0",
        expected=EXIT_ERROR,
    )
    assert result["error"] == "lease_and_max_attempts_must_be_positive"
    assert claim(capsys)["attempt_count"] == 1


def test_delivery_storage_error_does_not_leak_path(tmp_path, capsys):
    root = tmp_path / "private-path-sentinel"
    root.write_text("not a directory")
    result = invoke(capsys, "status", "missing", "--root", str(root), expected=EXIT_ERROR)
    assert result["error"] == "delivery_store_unavailable"
    assert "private-path-sentinel" not in json.dumps(result)


@pytest.mark.parametrize("operation", [None, "wait", "claim", "receive-all", "settle", "status", "consume", "ack"])
def test_delivery_cli_help(operation):
    args = [sys.executable, "-m", "lu_machinery.fleet_comms", "deliveries"]
    if operation:
        args.append(operation)
    result = subprocess.run([*args, "--help"], capture_output=True, text=True, check=False, timeout=30)
    assert result.returncode == 0
    for section in ("Examples:", "Outputs:", "Exit codes:", "Related:"):
        assert section in result.stdout
    if operation is None:
        assert "expire-stale" in result.stdout
        assert "one summary notification" in result.stdout
    assert result.stderr == ""


def test_delivery_cli_subprocess_claim_ack_and_usage(plane, host_layout):
    """A child reading its host's default inbox instead of --root loses the fixture's wake."""
    # The child runs the real roster, where only a registered name (not a placeholder seat) is claimable.
    message = publish(plane, recipient="claude-cto")
    command = [sys.executable, "-m", "lu_machinery.fleet_comms", "deliveries"]
    alternate = state_paths.fleet_comms_dir(Path(host_layout.data["state_root"]))
    env = {**host_layout.env, "FLEET_COMMS_ROOT": str(alternate)}
    result = subprocess.run(
        [*command, "wait", "--recipient", "claude-cto", "--timeout", "0", "--root", str(plane)],
        env=env, capture_output=True, text=True, check=False, timeout=30,
    )
    assert result.returncode == EXIT_OK
    assert json.loads(result.stdout)["ids"] == [message.message_id]
    result = subprocess.run(
        [*command, "claim", "--recipient", "claude-cto", "--worker-id", "seat-1", "--root", str(plane)],
        env=env, capture_output=True, text=True, check=False, timeout=30,
    )
    assert result.returncode == EXIT_OK
    delivery = json.loads(result.stdout)
    assert delivery["delivery_id"] == message.delivery_ids[0]
    result = subprocess.run(
        [*command, *fenced("ack", delivery), "--root", str(plane)],
        env=env, capture_output=True, text=True, check=False, timeout=30,
    )
    assert result.returncode == EXIT_OK
    assert json.loads(result.stdout)["state"] == "acknowledged"
    for operation, args in (("claim", []), ("ack", [message.delivery_ids[0]]),
                            ("consume", fenced("consume", delivery)[1:])):
        result = subprocess.run([*command, operation, *args], env=env, capture_output=True, text=True, check=False, timeout=30)
        assert result.returncode == 2
        assert "required" in result.stderr


def read_body(capsys, delivery, *, worker="seat-1", token=None, expected=EXIT_OK):
    assert main(["deliveries", *fenced("read", delivery, worker=worker, token=token)]) == expected
    output = capsys.readouterr()
    assert output.err == ""
    return json.loads(output.out)


@pytest.mark.parametrize(
    ("raw", "context_only"),
    [
        pytest.param('{"entry":NaN}', False, id="nan"),
        pytest.param('{"entry":Infinity}', False, id="infinity"),
        pytest.param('{"entry":1e999}', False, id="numeric-overflow"),
        pytest.param('{"entry":"first","entry":"last"}', False, id="duplicate-key"),
        pytest.param('{"entry":42}', True, id="non-string-context-value"),
    ],
)
def test_delivery_readers_reject_malformed_stored_metadata(plane, capsys, raw, context_only):
    """Defect class: a malformed stored metadata value is silently accepted."""
    provenance = {"entry": {"values": [None, False, 1.5]}}
    revisions = {"entry": "revision-1"}
    with AuthorityService(root=plane) as service:
        channel = service.create_channel("metadata-test", metadata=provenance)
        service.subscribe(channel.name, ("codex",), metadata=provenance)
        message = service.publish_message(
            sender="operator", body="private body sentinel", channel=channel.name,
            provenance=provenance, context_revisions=revisions,
        )
        valid = service.get_message(message.message_id)
        assert valid.provenance == provenance
        assert valid.context_revisions == revisions
        assert service.get_channel(channel.name).metadata == provenance
        # This fixture alone simulates corruption after the immutable row was written.
        with service._write_transaction():
            service._conn.execute("DROP TRIGGER authority_message_metadata_immutable_update")
    delivery = claim(capsys)
    assert read_body(capsys, delivery)["body"] == "private body sentinel"

    message_metadata = [("context_revisions", raw, json.dumps(provenance))]
    if not context_only:
        message_metadata.append(("provenance", json.dumps(revisions), raw))
    for field, revision_json, provenance_json in message_metadata:
        with AuthorityService(root=plane) as service:
            with service._write_transaction():
                service._conn.execute(
                    """UPDATE authority_message_metadata
                       SET context_revisions_json = ?, provenance_json = ? WHERE message_id = ?""",
                    (revision_json, provenance_json, message.message_id),
                )
            error = f"{field}_corrupt"
            with pytest.raises(AuthorityServiceError, match=rf"^{error}$"):
                service.get_message(message.message_id)
        expected = {"content_included": False, "error": error}
        assert read_body(capsys, delivery, expected=EXIT_ERROR) == expected
        assert invoke(
            capsys, "receive", "--recipient", "codex", "--worker-id", "seat-1", expected=EXIT_ERROR,
        ) == expected

    if not context_only:
        with AuthorityService(root=plane) as service:
            with service._write_transaction():
                service._conn.execute(
                    "UPDATE authority_channel_subscribers SET metadata_json = ? WHERE channel_id = ? AND recipient = ?",
                    (raw, channel.channel_id, "codex"),
                )
                service._conn.execute(
                    "UPDATE authority_channels SET metadata_json = ? WHERE channel_id = ?", (raw, channel.channel_id),
                )
            with pytest.raises(AuthorityServiceError, match=r"^subscriber_metadata_corrupt$"):
                service.subscribe(channel.name, ("codex",))
            with pytest.raises(AuthorityServiceError, match=r"^channel_metadata_corrupt$"):
                service.get_channel(channel.name)
            with pytest.raises(AuthorityServiceError, match=r"^channel_metadata_corrupt$"):
                service.create_channel(channel.name)


def test_delivery_read_returns_body_only_to_the_current_lease_holder(plane, capsys):
    publish(plane)
    delivery = claim(capsys)
    for overrides in ({"worker": "other"}, {"token": delivery["fence_token"] + 1}):
        result = read_body(capsys, delivery, expected=EXIT_ERROR, **overrides)
        assert result == {"content_included": False, "error": "stale_delivery_lease"}
    held = read_body(capsys, delivery)
    assert held["body"] == "private body sentinel"
    assert held["content_included"] is True
    invoke(capsys, *fenced("ack", delivery))
    result = read_body(capsys, delivery, expected=EXIT_ERROR)
    assert result == {"content_included": False, "error": "stale_delivery_lease"}


def test_delivery_read_missing_body_file_is_storage_error(plane, capsys):
    publish(plane)
    delivery = claim(capsys)
    body_files = [path for path in (plane / "blobs").rglob("*") if path.is_file()]
    assert body_files
    for path in body_files:
        path.unlink()
    result = read_body(capsys, delivery, expected=EXIT_ERROR)
    assert result == {"content_included": False, "error": "delivery_store_unavailable"}
    assert "body" not in result
    assert "private body sentinel" not in json.dumps(result)


def test_lost_claim_output_receive_recovers_same_lease_without_burning_attempts(plane, capsys):
    """A discarded flat claim must not make a coordinator reply look absent."""
    with AuthorityService(root=plane) as service:
        message = service.publish_message(
            sender="claude-cto", body="Apply option B", recipients=("worker-task",),
        )
    claimed = claim(capsys, recipient="worker-task")
    assert claimed.get("delivery") is None  # The old loop mistook this success for an empty inbox.
    args = ["receive", "--recipient", "worker-task", "--worker-id", "seat-1"]
    for _ in range(2):
        assert main(["deliveries", *args]) == EXIT_OK
        output = capsys.readouterr()
        assert output.err == ""
        received = json.loads(output.out)
        assert received["content_included"] is True
        delivery = received["delivery"]
        assert delivery["body"] == "Apply option B"
        assert delivery["sender"] == "claude-cto"
        assert delivery["kind"] == "message"
        assert delivery["delivery_id"] == message.delivery_ids[0]
        assert delivery["fence_token"] == claimed["fence_token"]
        assert delivery["attempt_count"] == 1
        assert delivery["lease_expires_at"] == claimed["lease_expires_at"]
        assert delivery["state"] == "running"
    assert main(["deliveries", "receive", "--recipient", "worker-task", "--worker-id", "other"]) == EXIT_OK
    assert json.loads(capsys.readouterr().out) == {"delivery": None, "content_included": False}
    assert invoke(capsys, *fenced("ack", delivery))["state"] == "acknowledged"
    assert main(["deliveries", *args]) == EXIT_OK
    assert json.loads(capsys.readouterr().out) == {"delivery": None, "content_included": False}


def test_unreadable_coordinator_reply_reports_typed_error_to_both_parties_once(plane, capsys):
    """Read failure cannot leave only a worker-local error and an eventual silent dead letter."""
    with AuthorityService(root=plane) as service:
        message = service.publish_message(
            sender="claude-cto", body="private body sentinel", recipients=("worker-task",),
        )
        service.store.get(message.body_artifact_id).blob_path.unlink()
    delivery = claim(capsys, recipient="worker-task")
    for args in (
        fenced("read", delivery),
        ["receive", "--recipient", "worker-task", "--worker-id", "seat-1"],
    ):
        assert invoke(capsys, *args, expected=EXIT_ERROR) == {
            "content_included": False, "error": "coordinator_reply_read_failed",
        }
    with AuthorityService(root=plane) as service:
        # Subsequent exhaustion must not send a second notice for the same original delivery.
        service.reclaim_expired_deliveries(now="2099-01-01T00:00:00Z", max_attempts=1)
        notices = service.store.connection.execute(
            "SELECT message_id FROM comms_messages WHERE kind = 'delivery-error'",
        ).fetchall()
        assert len(notices) == 1
        notice = service.get_message(notices[0]["message_id"])
        assert notice.sender == "fleet-comms"
        assert notice.in_reply_to == message.message_id
        assert json.loads(service.read_message_body(notice.message_id)) == {
            "error": "coordinator_reply_delivery_failed",
            "reason_code": "read_failed",
            "delivery_id": delivery["delivery_id"],
            "message_id": message.message_id,
            "recipient": "worker-task",
        }
        assert {service.get_delivery(d).recipient for d in notice.delivery_ids} == {
            "worker-task", "claude-cto",
        }


def test_cross_recipient_reclaim_does_not_apply_another_callers_attempt_budget(plane):
    """Defect class: a cross-recipient reclaim applies another caller's attempt budget (#1832)."""
    with AuthorityService(root=plane) as service:
        message = service.publish_message(
            sender="claude-cto", body="long-budget delivery", recipients=("worker-task",),
        )
        delivery_id = message.delivery_ids[0]
        for minute in (0, 10, 20):
            lease = service.claim_next_delivery(
                "worker-task", "seat-a", lease_seconds=60, max_attempts=20,
                now=f"2000-01-01T00:{minute:02}:00Z",
            )
            assert lease is not None and lease.delivery.delivery_id == delivery_id
            # The lease has expired; another recipient's consumer claims with the default budget.
            assert service.claim_next_delivery(
                "codex", "seat-b", now=f"2000-01-01T00:{minute + 5:02}:00Z",
            ) is None
            assert service.get_delivery(delivery_id).state != "dead_lettered"
        assert service.reclaim_expired_deliveries(
            recipient="worker-task", max_attempts=20, now="2000-01-01T00:30:00Z",
        ) == 1
        requeued = service.get_delivery(delivery_id)
        assert (requeued.state, requeued.attempt_count) == ("queued", 3)
        assert service.store.connection.execute(
            "SELECT COUNT(*) FROM authority_dead_letters WHERE delivery_id = ?", (delivery_id,),
        ).fetchone()[0] == 0


def test_exhausted_unacknowledged_reply_notifies_once_without_recursive_alerts(plane, capsys):
    """An abandoned reply must produce one notice to both parties, even if notices are abandoned."""
    with AuthorityService(root=plane) as service:
        message = service.publish_message(
            sender="claude-cto", body="Apply option B", recipients=("worker-task",),
        )
        for minute in (0, 5, 10):
            lease = service.claim_next_delivery(
                "worker-task", "seat-1", now=f"2000-01-01T00:{minute:02}:00Z",
            )
            assert lease.delivery.delivery_id == message.delivery_ids[0]
        assert service.reclaim_expired_deliveries(recipient="worker-task", now="2000-01-01T00:15:00Z") == 1
        assert service.reclaim_expired_deliveries(recipient="worker-task", now="2000-01-01T00:15:00Z") == 0
        assert service.get_delivery(message.delivery_ids[0]).state == "dead_lettered"
        assert service.store.connection.execute(
            "SELECT COUNT(*) FROM comms_messages WHERE kind = 'delivery-error'",
        ).fetchone()[0] == 1
    for recipient in ("worker-task", "claude-cto"):
        assert main([
            "deliveries", "receive", "--recipient", recipient, "--worker-id", recipient,
        ]) == EXIT_OK
        notice = json.loads(capsys.readouterr().out)["delivery"]
        assert notice["kind"] == "delivery-error"
        assert json.loads(notice["body"]) == {
            "error": "coordinator_reply_delivery_failed",
            "reason_code": "attempts_exhausted",
            "delivery_id": message.delivery_ids[0],
            "message_id": message.message_id,
            "recipient": "worker-task",
        }
    with AuthorityService(root=plane) as service:
        assert service.reclaim_expired_deliveries(now="2099-01-01T00:00:00Z", max_attempts=1) == 2
        assert service.store.connection.execute(
            "SELECT COUNT(*) FROM comms_messages WHERE kind = 'delivery-error'",
        ).fetchone()[0] == 1
        first = service.publish_message(
            sender="claude-cto", body="old one", recipients=("worker-task",),
            created_at="2020-01-01T00:00:00Z", idempotency_key="old-one",
        )
        second = service.publish_message(
            sender="claude-cto", body="old two", recipients=("worker-task",),
            created_at="2020-01-01T00:00:00Z", idempotency_key="old-two",
        )
        service.store.connection.execute(
            "UPDATE authority_deliveries SET recipient = ? WHERE delivery_id = ?",
            ("claude-cto-session", second.delivery_ids[0]),
        )
        service.store.connection.commit()
        # Genuine deadline misses, too young for the cleanup, expire in the same batch. The one
        # to a stored session-CTO name must not roll the batch back through its refused notice.
        genuine = service.publish_message(
            sender="claude-cto", body="due", recipients=("worker-task",),
            created_at="2020-01-09T00:00:00Z", idempotency_key="genuine-due",
        )
        session = service.publish_message(
            sender="claude-cto", body="due to session", recipients=("worker-task",),
            created_at="2020-01-09T00:00:00Z", idempotency_key="genuine-session-due",
        )
        service.store.connection.execute(
            "UPDATE authority_deliveries SET deadline_at = ? WHERE delivery_id IN (?, ?)",
            ("2020-01-09T12:00:00Z", genuine.delivery_ids[0], session.delivery_ids[0]),
        )
        service.store.connection.execute(
            "UPDATE authority_deliveries SET recipient = ? WHERE delivery_id = ?",
            ("claude-cto-session", session.delivery_ids[0]),
        )
        service.store.connection.commit()
        assert service.count_undelivered(now="2020-01-10T00:00:00Z") == 2
        before = {
            (row["state"], row["deadline_at"], row["updated_at"])
            for row in service.store.connection.execute(
                "SELECT state, deadline_at, updated_at FROM authority_deliveries",
            )
        }
        assert service.count_undelivered(now="2020-01-10T00:00:00Z") == 2
        after_dry = {
            (row["state"], row["deadline_at"], row["updated_at"])
            for row in service.store.connection.execute(
                "SELECT state, deadline_at, updated_at FROM authority_deliveries",
            )
        }
        assert after_dry == before
        assert service.expire_undelivered(now="2020-01-10T00:00:00Z") == 4
        assert service.get_delivery(first.delivery_ids[0]).state == "expired"
        assert service.get_delivery(second.delivery_ids[0]).state == "expired"
        assert service.read_message_body(first.message_id) == "old one"
        reasons = dict(service.store.connection.execute(
            "SELECT delivery_id, reason_code FROM authority_dead_letters WHERE delivery_id IN (?, ?, ?, ?)",
            (first.delivery_ids[0], second.delivery_ids[0], genuine.delivery_ids[0], session.delivery_ids[0]),
        ).fetchall())
        assert reasons == {
            first.delivery_ids[0]: "expired_by_cleanup",
            second.delivery_ids[0]: "expired_by_cleanup",
            genuine.delivery_ids[0]: "deadline_expired",
            session.delivery_ids[0]: "deadline_expired",
        }
        notices = service.store.connection.execute(
            "SELECT message_id FROM comms_messages WHERE kind = 'delivery-error'",
        ).fetchall()
        bodies = [json.loads(service.read_message_body(row["message_id"])) for row in notices]
        # Cleanup rows share one summary; each genuine miss keeps its own notice.
        assert len(notices) == 4
        summary = {
            "error": "coordinator_reply_delivery_failed",
            "reason_code": "expired_by_cleanup",
            "expired_count": 2,
        }
        assert summary in bodies
        summary_message = service.get_message(notices[bodies.index(summary)]["message_id"])
        assert {service.get_delivery(d).recipient for d in summary_message.delivery_ids} == {"claude-cto"}
        for missed, recipient, notified in (
            (genuine, "worker-task", {"worker-task", "claude-cto"}),
            (session, "claude-cto-session", {"claude-cto"}),
        ):
            notice = {
                "error": "coordinator_reply_delivery_failed",
                "reason_code": "deadline_expired",
                "delivery_id": missed.delivery_ids[0],
                "message_id": missed.message_id,
                "recipient": recipient,
            }
            assert notice in bodies
            notice_message = service.get_message(notices[bodies.index(notice)]["message_id"])
            assert notice_message.in_reply_to == missed.message_id
            assert {service.get_delivery(d).recipient for d in notice_message.delivery_ids} == notified


def batch(capsys, *args, expected=EXIT_OK):
    assert main(["deliveries", *args]) == expected
    output = capsys.readouterr()
    assert output.err == ""
    return json.loads(output.out)


def fill(plane, *messages, recipient="claude-cto"):
    """Publish (body, kind) pairs in this order; their delivery ids."""
    with AuthorityService(root=plane) as service:
        return [service.publish_message(
            sender="worker-1", body=body, recipients=(recipient,), kind=kind, idempotency_key=f"fill-{body}",
            created_at=f"2026-12-23T10:00:{second:02d}Z", deadline_at="2099-01-01T00:00:00Z",
        ).delivery_ids[0] for second, (body, kind) in enumerate(messages)]


ALL = ("receive-all", "--recipient", "claude-cto", "--worker-id", "seat-1")


def test_batch_receive_and_settle_keep_the_lease_fence_and_audit_row_of_each_message(plane, capsys):
    """Defect class: a batch shares one lease or fence, or leaves a message without its attempt row."""
    ids = fill(plane, ("one", "message"), ("two", "request"), ("three", "message"))
    first = batch(capsys, *ALL, "--limit", "2")
    assert [row["body"] for row in first["deliveries"]] == ["one", "two"] and first["count"] == 2
    rows = batch(capsys, *ALL)["deliveries"]
    assert [row["delivery_id"] for row in rows] == ids  # the two still held, then the one that waited
    assert [row["attempt_count"] for row in rows] == [1, 1, 1]
    digest = hashlib.sha256(b"outcomes").hexdigest()
    settle = ["settle", *(f"{row['delivery_id']}:{row['fence_token']}" for row in rows), "--worker-id", "seat-1"]
    settled = batch(capsys, *settle, "--sha256", digest)
    assert settled["count"] == 3 and settled["errors"] == 0
    assert {row["effect_sha256"] for row in settled["settled"]} == {digest}
    with AuthorityService(root=plane) as service:
        attempts = service.store.connection.execute(
            "SELECT delivery_id, fence_token, state FROM authority_delivery_attempts").fetchall()
        assert sorted(map(tuple, attempts)) == sorted((did, 1, "acknowledged") for did in ids)
    assert batch(capsys, *ALL) == {"deliveries": [], "count": 0, "errors": 0, "content_included": False}


def test_batch_mail_comes_back_when_the_reader_dies_before_settling(plane, capsys):
    """Defect class: a crash between reading and settling loses the mail, or an old fence still settles it."""
    (settled_id, lost_id) = fill(plane, ("done", "message"), ("lost", "message"))
    with AuthorityService(root=plane) as service:
        leases = service.claim_deliveries("claude-cto", "seat-1", lease_seconds=60, max_attempts=3, now="2026-12-23T11:00:00Z")
        service.acknowledge_delivery(settled_id, worker_id="seat-1", fence_token=1, now="2026-12-23T11:00:30Z")
        assert [lease.delivery.delivery_id for lease in leases] == [settled_id, lost_id]
        assert service.claim_deliveries("claude-cto", "seat-2", lease_seconds=60, max_attempts=3, now="2026-12-23T11:00:59Z") == []
    (row,) = batch(capsys, "receive-all", "--recipient", "claude-cto", "--worker-id", "seat-2")["deliveries"]
    assert (row["delivery_id"], row["body"], row["fence_token"]) == (lost_id, "lost", 2)
    late = batch(capsys, "settle", f"{lost_id}:1", "--worker-id", "seat-1", expected=EXIT_ERROR)
    assert late["settled"] == [{"delivery_id": lost_id, "error": "stale_delivery_lease"}]
    assert batch(capsys, "settle", f"{lost_id}:2", "--worker-id", "seat-2")["settled"][0]["state"] == "acknowledged"


def test_batch_problem_with_one_message_neither_hides_nor_settles_another(plane, capsys):
    """Defect class: one unreadable body hides the rest, or one refused item stops or fakes the others."""
    bad, good = fill(plane, ("unreadable", "message"), ("fine", "message"))
    with AuthorityService(root=plane) as service:
        message = service.get_message(service.get_delivery(bad).message_id)
        service.store.get(message.body_artifact_id).blob_path.unlink()
    received = batch(capsys, *ALL, expected=EXIT_ERROR)
    assert received["errors"] == 1 and set(received["deliveries"][0]) == {"delivery_id", "error"}
    assert received["deliveries"][1]["body"] == "fine"
    result = batch(capsys, "settle", f"{good}:9", "missing:1", f"{good}:1", "--worker-id", "seat-1", expected=EXIT_ERROR)
    assert [row.get("error") for row in result["settled"]] == ["stale_delivery_lease", "delivery_not_found", None]
    assert invoke(capsys, "status", bad)["state"] == "running"


def test_batch_limit_is_not_used_up_by_unreadable_or_newly_returned_mail(plane, capsys):
    """Defect class: a small batch never gets past an unreadable message, or drops the reader's own lease."""
    bad, returned, held = fill(plane, ("unreadable", "question"), ("returned", "message"), ("held", "message"))
    with AuthorityService(root=plane) as service:
        message = service.get_message(service.get_delivery(bad).message_id)
        service.store.get(message.body_artifact_id).blob_path.unlink()
        service.store.connection.execute(
            "UPDATE authority_deliveries SET attempt_count = 1, fence_token = 1 WHERE delivery_id = ?", (returned,))
        service.store.connection.execute(
            "UPDATE authority_deliveries SET state = 'running', lease_owner = 'seat-1', fence_token = 1,"
            " lease_expires_at = '2099-01-01T00:00:00Z' WHERE delivery_id = ?", (held,))
        service.store.connection.commit()
    for limit, readable in (("1", ["held"]), ("1", ["held"]), ("2", ["held", "returned"])):
        rows = batch(capsys, *ALL, "--limit", limit, expected=EXIT_ERROR)["deliveries"]
        assert [row["body"] for row in rows if "body" in row] == readable
        assert [row["delivery_id"] for row in rows if "error" in row] == [bad]


def test_batch_retry_does_not_overclaim_questions_arriving_after_an_unreadable_body(plane, capsys, monkeypatch):
    """New questions can displace earlier leases on retry and leave excess mail leased to the reader."""
    bad, first = fill(plane, ("unreadable", "message"), ("first", "message"))
    with AuthorityService(root=plane) as service:
        message = service.get_message(service.get_delivery(bad).message_id)
        service.store.get(message.body_artifact_id).blob_path.unlink()

    questions = []
    claim = AuthorityService.claim_deliveries

    def claim_then_publish(*args, **kwargs):
        leases = claim(*args, **kwargs)
        if not questions:
            questions.extend(fill(plane, ("next", "question"), ("later", "question"), ("last", "question")))
        return leases

    monkeypatch.setattr(AuthorityService, "claim_deliveries", claim_then_publish)
    rows = batch(capsys, *ALL, "--limit", "2", expected=EXIT_ERROR)["deliveries"]
    assert [row["delivery_id"] for row in rows if "error" in row] == [bad]
    assert [row["delivery_id"] for row in rows if "body" in row] == [first, questions[0]]
    with AuthorityService(root=plane) as service:
        for delivery_id in questions[1:]:
            waiting = service.get_delivery(delivery_id)
            assert (waiting.state, waiting.lease_owner, waiting.attempt_count) == ("queued", None, 0)


def test_batch_settle_keeps_an_outcome_recorded_by_an_earlier_session(plane, capsys):
    """Defect class: settling replaces the outcome a predecessor recorded, so its proof is lost."""
    (delivery_id,) = fill(plane, ("order", "message"))
    batch(capsys, *ALL)
    earlier, later = (hashlib.sha256(text).hexdigest() for text in (b"earlier", b"later"))
    invoke(capsys, "effect", delivery_id, "--worker-id", "seat-1", "--fence-token", "1", "--sha256", earlier)
    result = batch(capsys, "settle", f"{delivery_id}:1", "--worker-id", "seat-1", "--sha256", later)
    assert result["settled"] == [{"delivery_id": delivery_id, "effect_sha256": earlier, "state": "acknowledged"}]


def test_question_marked_by_its_sender_is_read_first(plane, capsys):
    """Defect class: a worker waits behind notices, or text that looks like a question jumps the order."""
    fill(plane, ("notice", "message"), ("question: only in the text", "message"), ("which option?", "question"))
    bodies = [row["body"] for row in batch(capsys, *ALL)["deliveries"]]
    assert bodies == ["which option?", "notice", "question: only in the text"]


def test_batch_commands_on_a_peer_refuse_instead_of_reading_a_local_store(plane, capsys, monkeypatch):
    """Defect class: a peer opens its own empty store and reports an empty inbox."""
    monkeypatch.setenv("LU_FLEET_COMMS_RELAY", "main-relay")
    for args in (ALL, ("settle", "delivery:1", "--worker-id", "seat-1")):
        assert main(["deliveries", *args]) == EXIT_ERROR
        assert "run on the main server" in capsys.readouterr().err
    assert not plane.exists()


def test_delivery_commands_do_not_load_the_github_metrics_modules():
    """Defect class: every mail command pays for modules only github-metrics needs."""
    code = "import sys, lu_machinery.fleet_comms.cli; print('lu_machinery.review.reviewer_resolver' in sys.modules)"
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True, timeout=60)
    assert result.stdout.strip() == "False"


def notice(plane, text, *, key=None, now=None):
    with AuthorityService(root=plane) as service:
        return service.publish_notice(sender="dispatcher", recipient="claude-cto", body=text,
                                      idempotency_key=key or text, now=now)


def test_notices_wait_in_one_digest_that_grows_until_it_is_read(plane, capsys):
    """Defect class: each notice is a message of its own, a retry adds it twice, or a replaced digest drops one."""
    first = notice(plane, "one")
    assert notice(plane, "two").delivery_ids == first.delivery_ids
    notice(plane, "two")
    with pytest.raises(AuthorityServiceError, match="idempotency_key_reused"):
        notice(plane, "other text", key="two")
    (row,) = batch(capsys, *ALL)["deliveries"]
    assert row["kind"] == "notice-digest"
    assert [row["body"].count(f"dispatcher] {text}") for text in ("one", "two")] == [1, 1]


def test_notice_after_the_digest_was_claimed_starts_a_new_one(plane, capsys):
    """Defect class: a digest changes under its reader, so a notice is settled that nobody read."""
    notice(plane, "read")
    (held,) = batch(capsys, *ALL)["deliveries"]
    late = notice(plane, "late")
    assert late.delivery_ids != (held["delivery_id"],)
    batch(capsys, "settle", f"{held['delivery_id']}:{held['fence_token']}", "--worker-id", "seat-1")
    (row,) = batch(capsys, *ALL)["deliveries"]
    assert "late" in row["body"] and "dispatcher] read" not in row["body"]


def test_digest_returned_by_a_dead_reader_keeps_its_notices_and_takes_no_new_ones(plane, capsys):
    """Defect class: a crash loses the notices, or an outcome recorded before it covers a notice that came later."""
    start = datetime.now(UTC) - timedelta(hours=1)
    at = [(start + timedelta(minutes=minute)).isoformat() for minute in range(5)]
    notice(plane, "before", now=at[0])
    with AuthorityService(root=plane) as service:
        (lease,) = service.claim_deliveries(
            "claude-cto", "seat-1", lease_seconds=60, max_attempts=3, now=at[1])
        service.reclaim_expired_deliveries(recipient="claude-cto", now=at[3])
    late = notice(plane, "after", now=at[3])
    assert notice(plane, "last", now=at[4]).delivery_ids == late.delivery_ids
    stale = batch(capsys, "settle", f"{lease.delivery.delivery_id}:1", "--worker-id", "seat-1", expected=EXIT_ERROR)
    assert stale["settled"][0]["error"] == "stale_delivery_lease"
    back, new = batch(capsys, *ALL)["deliveries"]
    assert (back["delivery_id"], back["fence_token"]) == (lease.delivery.delivery_id, 2)
    assert "before" in back["body"] and "after" not in back["body"]
    assert "after" in new["body"] and "last" in new["body"] and "before" not in new["body"]


def test_nobody_else_can_write_or_feed_a_digest(plane, capsys):
    """Defect class: a message that takes the digest's kind hides from the unread count, or the next notice adopts its text."""
    with AuthorityService(root=plane) as service:
        for kind in ("notice-digest", " notice-digest ", "\tnotice-digest\n"):
            with pytest.raises(AuthorityServiceError, match="notice_digest_kind_reserved"):
                service.publish_message(sender="fleet-comms", body="planted", recipients=("claude-cto",), kind=kind)
        # A waiting row of that kind from another sender, as an import replays it.
        with service._write_transaction():
            planted = service._publish_message_tx(
                sender="codex", body="planted", channel=None, targets=None, kind="notice-digest", idempotency_key="old",
                imported_recipients=("claude-cto",), imported_source="test-legacy", deadline_at="2099-01-01T00:00:00Z")
    own = notice(plane, "own")
    assert own.delivery_ids != planted.delivery_ids
    rows = {row["delivery_id"]: row["body"] for row in batch(capsys, *ALL)["deliveries"]}
    assert rows[planted.delivery_ids[0]] == "planted" and "planted" not in rows[own.delivery_ids[0]]


def test_a_waiting_digest_is_no_mail_that_wakes_a_seat(plane, capsys):
    """Defect class: a reader that wakes a seat on the unread count takes a digest for mail that is due now."""
    from lu_machinery.ops.context_guard import unread_reader

    pending = ("pending", "--recipient", "claude-cto")
    notice(plane, "quiet")
    quiet = batch(capsys, *pending)
    assert (quiet["count"], quiet["ids"], quiet["notice_digests"]) == (0, [], 1)
    assert batch(capsys, "wait", "--recipient", "claude-cto", "--timeout", "0")["result"] == "timeout"
    assert unread_reader(plane, pytest.fail)("claude-cto") == 0
    fill(plane, ("due", "message"))
    due = batch(capsys, *pending)
    assert (due["count"], len(due["ids"]), due["truncated"], due["notice_digests"]) == (1, 1, False, 1)
    assert len(batch(capsys, *ALL)["deliveries"]) == 2


def test_stop_preempts_a_held_letter_and_questions_and_reports_remaining_mail(plane, capsys):
    """A receive that resumes its old lease first can hide a newer stop indefinitely."""
    with AuthorityService(root=plane) as service:
        service.create_channel("orders")
    fill(plane, ("older", "message"), recipient="worker-task")
    older = claim(capsys, recipient="worker-task")
    fill(plane, ("later", "question"), recipient="worker-task")
    assert main(["channel", "publish", "orders", "pause", "--kind", "stop", "--sender", "operator",
                 "--recipient", "worker-task", "--idempotency-key", "pause-1"]) == EXIT_OK
    capsys.readouterr()
    args = ("receive", "--recipient", "worker-task", "--worker-id", "seat-1")
    got = batch(capsys, *args)
    assert got["delivery"]["body"] == "pause" and got["waiting"] == 2
    assert invoke(capsys, *fenced("ack", got["delivery"]))["state"] == "acknowledged"
    rows = batch(capsys, "receive-all", *args[1:])["deliveries"]
    assert [row["body"] for row in rows] == ["later", "older"]
    assert rows[-1]["fence_token"] == older["fence_token"]


def test_stop_cannot_be_acknowledged_from_a_body_free_claim(plane, capsys):
    """Claim gives a fence but no order, so acknowledging it would defeat every stop check."""
    publish(plane, kind="stop")
    letter = claim(capsys)
    assert invoke(capsys, *fenced("ack", letter), expected=EXIT_ERROR)["error"] == "stop_read_required"
    assert read_body(capsys, letter)["body"] == "private body sentinel"
    assert invoke(capsys, *fenced("ack", letter))["state"] == "acknowledged"


def test_stop_precedes_question_in_batch_after_expired_last_attempt(plane, capsys):
    """A lost final lease must not silently release a stopped task."""
    fill(plane, ("pause", "stop"))
    with AuthorityService(root=plane) as service:
        service.claim_next_delivery("claude-cto", "lost", now="2000-01-01T00:00:00Z", max_attempts=1)
    fill(plane, ("later", "question"))
    rows = batch(capsys, *ALL, "--max-attempts", "1")["deliveries"]
    assert [row["body"] for row in rows] == ["pause", "later"]


@pytest.mark.parametrize("review", [False, True])
def test_unread_stop_prevents_child_and_review_dispatch(plane, capsys, monkeypatch, review):
    from lu_machinery.dispatcher import cli as dispatcher

    publish(plane, kind="stop", recipient="worker-task")
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", "worker-task")
    monkeypatch.setattr(dispatcher, "_dispatch", lambda *args: 0)
    args = ["dispatch", "--agent", "codex", "--model", "gpt-6.2-sol"]
    if review:
        args += ["--require-review-verdict", "--pr", "42"]
    assert dispatcher.main(args) == 2
    assert "deliveries receive --recipient worker-task --worker-id worker-task" in capsys.readouterr().err


@pytest.mark.parametrize("automatic", [False, True])
def test_unread_order_stops_manual_and_automatic_verdict_recording(plane, monkeypatch, automatic):
    from lu_machinery.review import record_cf_verdict as recorder

    publish(plane, kind="stop", recipient="worker-task")
    task = {"parent_task_id": "worker-task"} if automatic else {}
    if not automatic:
        monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", "worker-task")
    monkeypatch.setattr(recorder, "_task", lambda *_: (task, ""))
    with pytest.raises(recorder.RecordError, match="deliveries receive --recipient worker-task"):
        recorder.record("review", task_root=plane, lock_root=plane)


@pytest.mark.parametrize("unavailable", [False, True])
def test_push_refuses_unconsumed_stop_or_missing_store_without_stopping_commits(
    plane, monkeypatch, capsys, unavailable,
):
    from lu_machinery.dispatcher import ownership

    if not unavailable:
        publish(plane, kind="stop", recipient="worker-task")
    monkeypatch.setenv(ownership.TASK_ID_ENV, "worker-task")
    monkeypatch.setattr(ownership, "_task_record", lambda _: {"task_id": "worker-task", "owned_paths": ["docs"]})
    monkeypatch.setattr(ownership, "_staged_paths", lambda _: ["docs/guide.md"])
    monkeypatch.setattr(ownership, "_pushed_paths", lambda *_: ["docs/guide.md"])
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert ownership.main(["--worktree", str(plane), "staged"]) == 0
    assert ownership.main(["--worktree", str(plane), "push"]) == 1
    assert ("STOP_STATUS_UNKNOWN" if unavailable else "deliveries receive") in capsys.readouterr().err


def test_stop_precedes_ordinary_seat_wake_and_never_auto_files(plane):
    """A routine-looking stop cannot disappear into the journal without waking the seat."""
    from lu_machinery.fleet_comms import seat_wait

    fill(plane, ("older", "message"), ("pause", "stop"))
    candidates = seat_wait._list_open_deliveries(plane, "claude-cto", now_iso="2026-12-24T00:00:00Z")
    assert [c.kind for c in candidates] == ["stop", "message"]


def test_settlement_push_cannot_bypass_unread_order_by_skipping_git_hooks(plane, monkeypatch):
    from lu_machinery.orchestration import dispatch_settle

    publish(plane, kind="stop", recipient="worker-task")
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", "worker-task")
    calls = []

    def git(_path, *args, **kwargs):
        calls.append(args[0])
        return {"symbolic-ref": "refs/heads/topic", "rev-parse": "1" * 40,
                "remote": "https://github.com/example/unit.git"}.get(args[0], "")

    monkeypatch.setattr(dispatch_settle.write_boundary, "_git", git)
    monkeypatch.setattr(dispatch_settle, "verification_credentials", lambda url: [])
    result = dispatch_settle.push_and_maybe_open_pr(plane, "topic", open_pr=False, title=None, body=None)
    assert "push" not in calls
    assert "deliveries receive --recipient worker-task" in result[0]


def test_reclaimed_stop_requires_a_fresh_read_before_ack(plane):
    """Reading the order under a previous fence cannot count as the new reader's receipt."""
    (did,) = fill(plane, ("pause", "stop"))
    with AuthorityService(root=plane) as service:
        first = service.claim_next_delivery("claude-cto", "first")
        service.read_delivery_body(did, worker_id="first", fence_token=first.fence_token)
        second = service.claim_next_delivery("claude-cto", "second", now="2098-01-01T00:00:00Z")
        with pytest.raises(AuthorityServiceError, match="stop_read_required"):
            service.acknowledge_delivery(did, worker_id="second", fence_token=second.fence_token)
        service.read_delivery_body(did, worker_id="second", fence_token=second.fence_token)
        service.acknowledge_delivery(did, worker_id="second", fence_token=second.fence_token)


def test_unread_stop_blocks_republication_of_withheld_findings(plane, monkeypatch):
    from lu_machinery.review import record_cf_verdict as recorder

    publish(plane, kind="stop", recipient="worker-task")
    monkeypatch.setattr(recorder, "_task", lambda *_: ({"parent_task_id": "worker-task"}, ""))
    with pytest.raises(recorder.RecordError, match="STOP_UNREAD"):
        recorder.republish_withheld("review", pr_number=1, task_root=plane, lock_root=plane)


def test_deadline_and_lost_lease_cannot_strand_a_live_workers_stop(plane, capsys):
    """A stop must remain readable after expiry, while ordinary mail still expires."""
    from lu_machinery.fleet_comms import authority

    task = "worker-task"
    with AuthorityService(root=plane) as service:
        for kind in ("stop", "message"):
            service.publish_message(sender="operator", recipients=(task,), kind=kind, body=kind,
                                    deadline_at="2000-01-02T00:00:00Z", created_at="2000-01-01T00:00:00Z")
        first = service.claim_next_delivery(task, "lost", now="2000-01-01T01:00:00Z", max_attempts=1)
        service.reclaim_expired_deliveries(recipient=task, max_attempts=1)
    assert authority.stop_refusal(task, landing=True).startswith("STOP_UNREAD")
    letter = batch(capsys, "receive", "--recipient", task, "--worker-id", "seat-1")
    assert letter["delivery"] is not None
    assert letter["delivery"]["body"] == "stop" and letter["waiting"] == 0
    assert letter["delivery"]["fence_token"] > first.fence_token
    invoke(capsys, *fenced("ack", letter["delivery"]))
    assert authority.stop_refusal(task, landing=True) is None


def test_settled_parents_expired_stop_cannot_strand_another_recorders_review(plane, monkeypatch):
    """The recorder can proceed for a settled parent, but a stop for the recorder still blocks."""
    from lu_machinery.fleet_comms import authority
    from lu_machinery.review import record_cf_verdict as recorder

    parent = "task-parent"
    monkeypatch.setattr(authority, "_recipient_standing", lambda name, _: "live_task" if name == parent else "registered")
    order = publish(plane, kind="stop", recipient=parent)
    monkeypatch.setattr(authority, "_task_standing", lambda name: "settled" if name == parent else None)
    monkeypatch.setattr(authority, "_recipient_standing", lambda name, _: "settled_task" if name == parent else "registered")
    with AuthorityService(root=plane) as service:
        service.reclaim_expired_deliveries()
        assert service.get_delivery(order.delivery_ids[0]).state == "expired"
    monkeypatch.setattr(recorder, "_task", lambda *_: ({"parent_task_id": parent}, ""))
    monkeypatch.setattr(recorder, "is_pr_review_dispatch", lambda _: False)
    monkeypatch.setenv("LEARN_UKRAINIAN_DISPATCH_TASK_ID", "current-recorder")
    with pytest.raises(recorder.RecordError, match="was not dispatched as a PR review"):
        recorder.record("review", task_root=plane, lock_root=plane)
    with AuthorityService(root=plane) as service:
        service.publish_message(sender="operator", recipients=("current-recorder",), body="Pause", kind="stop")
    with pytest.raises(recorder.RecordError, match="STOP_UNREAD"):
        recorder.record("review", task_root=plane, lock_root=plane)
