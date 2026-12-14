"""Unit coverage for the supervisory wake watcher (Fleet Comms authority)."""

from __future__ import annotations

import io
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from lu_machinery import agent_identity
from lu_machinery.ai_agent_bridge import _inbox_watch
from tests.ai_agent_bridge.conftest import bridge_wake_dir  # noqa: F401
from tests.helpers.product_tree import configured_roots  # noqa: F401

pytestmark = pytest.mark.usefixtures("configured_roots", "bridge_wake_dir")


def test_duplicate_watcher_lock_blocks_second_start(tmp_path: Path):
    """A second process cannot own the same canonical agent-slot watcher lock."""
    lock_dir = tmp_path / "locks"
    first = _inbox_watch.acquire_watcher_lock("grok", lock_dir)
    try:
        with pytest.raises(_inbox_watch.WatcherAlreadyRunningError, match="already running"):
            _inbox_watch.acquire_watcher_lock("grok-build", lock_dir)
    finally:
        first.release()

    _inbox_watch.acquire_watcher_lock("grok-build", lock_dir).release()


@pytest.fixture
def legacy_monitor_roster(tmp_path: Path, monkeypatch):
    """The live roster with grok-monitor unregistered, as before #10835 made it a slot.

    Only Grok has dual-read aliases (grok-build), so the legacy monitor path is
    exercised on that provider with the monitor roster the #7597 sessions saw.
    """
    assignments = yaml.safe_load(agent_identity.ASSIGNMENTS_PATH.read_text(encoding="utf-8"))
    assignments["assignments"]["monitor"]["slots"] = ["muse-monitor"]
    roster = tmp_path / "area_assignments.yaml"
    roster.write_text(yaml.safe_dump(assignments), encoding="utf-8")
    monkeypatch.setattr(agent_identity, "ASSIGNMENTS_PATH", roster)
    return roster


def test_recipients_for_agent_resolves_phantom_empty_roster_identity(legacy_monitor_roster):
    """A phantom {provider}-{empty-slots-area} identity resolves to provider aliases (#7597)."""
    recipients = _inbox_watch.recipients_for_agent("grok-monitor")
    assert recipients == ("grok", "grok-build")
    assert "grok-monitor" not in recipients
    assert _inbox_watch.canonical_slot("grok-monitor") == "grok"


def test_recipients_for_registered_grok_monitor_slot_is_dedicated():
    """With grok-monitor registered (#10835) its watcher reads only its own slot."""
    assert _inbox_watch.recipients_for_agent("grok-monitor") == ("grok-monitor",)
    assert _inbox_watch.recipients_for_agent("codex-monitor") == ("codex",)


def test_live_supervisory_retries_outages_until_prepared(capsys):
    from lu_machinery.session_supervisor.remote import RemoteUnavailableError, RemoteUnreachableError

    request = _inbox_watch.SupervisoryRequest("delivery-test", "epic:9999", "restart", 1)
    with (
        patch("lu_machinery.session_streams.hooks.lease_from_environment"),
        patch("lu_machinery.fleet_comms.authority.AuthorityService"),
        patch("lu_machinery.session_supervisor.SessionSupervisor"),
        patch.object(_inbox_watch, "consume_supervisory_event", side_effect=[
            RemoteUnreachableError("hostile $(secret)"),
            RemoteUnavailableError("hostile $(secret)"),
            None,
            request,
        ]) as consume,
        patch.object(_inbox_watch.time, "sleep") as sleep,
    ):
        assert _inbox_watch.run_live_supervisory_watcher(interval_seconds=0.25) == 75
    assert consume.call_count == 4
    assert [call.args[0] for call in sleep.call_args_list] == [0.25, 0.5, 0.25]
    captured = capsys.readouterr()
    assert captured.out == "delivery-test\n"
    assert captured.err.count("Monitor API unreachable") == 1
    assert "Monitor API recovered" in captured.err
    assert "secret" not in captured.err


@pytest.mark.parametrize("action", ["cto-handoff", "wake", "restart"])
def test_monitor_outages_back_off_once_per_episode_before_and_after_claim(action, monkeypatch, capsys):
    """A directed hold must not swallow a Monitor outage or signal an unverified event."""
    from types import SimpleNamespace
    from unittest.mock import Mock

    from lu_machinery.session_supervisor.remote import RemoteUnavailableError, RemoteUnreachableError

    monkeypatch.delenv("LC_CTO_HANDOFF_HELD", raising=False)
    lease = SimpleNamespace(stream_id="epic:1", session_id="source", generation=1)
    receipt = "a" * 64 if action == "cto-handoff" else ""
    request = _inbox_watch.SupervisoryRequest("event", lease.stream_id, action, 1, receipt)
    queued = SimpleNamespace(delivery_id="event", state="queued")
    held = SimpleNamespace(delivery_id="event", state="running", fence_token=7,
                           lease_owner="supervisor:source", lease_expires_at="9999-01-01T00:00:00Z")
    service, supervisor = Mock(), Mock()
    supervisor.remote._lease_payload.return_value = {"generation": 1}
    # First recovery finds no claim. The next outage starts at the recheck
    # after consumption, then the same fenced delivery succeeds on recovery.
    service.claim_next_delivery.side_effect = [None, SimpleNamespace(delivery=held)]
    supervisor.build_capsule.side_effect = [
        *(RemoteUnreachableError("private") for _ in range(6)), None,
        None, RemoteUnavailableError("private"), RemoteUnreachableError("private"),
        None, None, None,
    ]
    with (
        patch("lu_machinery.session_streams.hooks.lease_from_environment", return_value=lease),
        patch("lu_machinery.fleet_comms.authority.AuthorityService") as authority,
        patch("lu_machinery.session_supervisor.SessionSupervisor", return_value=supervisor),
        patch.object(_inbox_watch, "preflight_supervisory_successor", return_value=True),
        patch.object(_inbox_watch, "pending_supervisory_delivery", side_effect=[queued] * 8 + [held] * 2),
        patch.object(_inbox_watch, "read_supervisory_request", return_value=request),
        patch.object(_inbox_watch.time, "sleep") as sleep,
    ):
        authority.return_value.__enter__.return_value = service
        if action == "wake":
            # Acknowledging a wake keeps the watcher polling until the input ends.
            with pytest.raises(StopIteration):
                _inbox_watch.run_live_supervisory_watcher(interval_seconds=30)
            service.act_on_supervisory_delivery.assert_called_once_with(
                "event", acknowledgment=b"already-live", worker_id="supervisor:source", fence_token=7, now=None,
            )
        else:
            assert _inbox_watch.run_live_supervisory_watcher(interval_seconds=30) == 75
            service.act_on_supervisory_delivery.assert_not_called()
    assert [call.args[0] for call in sleep.call_args_list] == [30, 60, 120, 240, 300, 300, 30, 30, 60] + (
        [30] if action == "wake" else []
    )
    assert service.claim_next_delivery.call_count == 2
    assert service.record_supervisory_consumption.call_count == 2
    service.refuse_supervisory_delivery.assert_not_called()
    assert supervisor.handoff_driver.call_count == int(action == "restart")
    captured = capsys.readouterr()
    assert captured.out == {"cto-handoff": "cto-handoff:event:7\n", "wake": "", "restart": "event\n"}[action]
    notices = captured.err.splitlines()
    assert len(notices) == 4
    assert all("unreachable" in line for line in notices[::2])
    assert all("recovered" in line for line in notices[1::2])
    assert "private" not in captured.err


def test_empty_local_queue_does_not_call_monitor():
    service = type("Service", (), {
        "record_supervisory_consumption": lambda *args, **kwargs: None,
        "act_on_supervisory_delivery": lambda *args, **kwargs: None,
        "refuse_supervisory_delivery": lambda *args, **kwargs: None,
        "supervisory_delivery_status": lambda *args, **kwargs: None,
    })()
    supervisor = type("Supervisor", (), {"remote": object(), "build_capsule": lambda **kwargs: None})()
    lease = type("Lease", (), {"stream_id": "epic:1", "session_id": "s"})()
    with patch.object(_inbox_watch, "pending_supervisory_delivery", return_value=None):
        result = _inbox_watch.consume_supervisory_event(service, supervisor, lease)
    assert result is _inbox_watch.MONITOR_NOT_CONTACTED


def test_idle_tick_does_not_clear_a_monitor_outage(capsys):
    from lu_machinery.session_supervisor.remote import RemoteUnavailableError

    def stop_after_idle(_seconds):
        stop_after_idle.calls += 1
        if stop_after_idle.calls >= 2:
            raise RuntimeError("stop after idle tick")

    stop_after_idle.calls = 0
    with (
        patch("lu_machinery.session_streams.hooks.lease_from_environment"),
        patch("lu_machinery.fleet_comms.authority.AuthorityService"),
        patch("lu_machinery.session_supervisor.SessionSupervisor"),
        patch.object(_inbox_watch, "consume_supervisory_event", side_effect=[
            RemoteUnavailableError("down"),
            _inbox_watch.MONITOR_NOT_CONTACTED,
        ]),
        patch.object(_inbox_watch.time, "sleep", side_effect=stop_after_idle),
        pytest.raises(RuntimeError, match="stop after idle tick"),
    ):
        _inbox_watch.run_live_supervisory_watcher(interval_seconds=0.25)
    captured = capsys.readouterr()
    assert captured.err.count("Monitor API unreachable") == 1
    assert "Monitor API recovered" not in captured.err


@pytest.mark.parametrize("result", [75, 2, 76, "permanent", "transient"])
def test_live_supervisory_notifies_only_prepared_wake(result):
    from lu_machinery.session_supervisor.remote import RemoteUnreachableError

    error = None
    if result == "permanent":
        error = ValueError("bad lease")
    elif result == "transient":
        error = RemoteUnreachableError("unreachable")
    with (
        patch("lu_machinery.session_streams.hooks.lease_from_environment") as lease,
        patch.object(_inbox_watch.os, "getppid", return_value=12345),
        patch.object(_inbox_watch.os, "kill") as kill,
        patch.object(_inbox_watch, "run_live_supervisory_watcher", return_value=result, side_effect=error),
    ):
        lease.return_value.holder.process_id = 12345
        expected = 2 if result == "permanent" else 76 if result == "transient" else result
        assert _inbox_watch.main(["grok", "--live-supervisory", "--notify-parent"]) == expected
    if result == 75:
        kill.assert_called_once_with(12345, _inbox_watch.signal.SIGUSR1)
    else:
        kill.assert_not_called()


def test_live_supervisory_rejects_wrong_parent_without_notification():
    with (
        patch("lu_machinery.session_streams.hooks.lease_from_environment") as lease,
        patch.object(_inbox_watch.os, "getppid", return_value=12345),
        patch.object(_inbox_watch.os, "kill") as kill,
        patch.object(_inbox_watch, "run_live_supervisory_watcher") as run,
    ):
        lease.return_value.holder.process_id = 54321
        assert _inbox_watch.main(["grok", "--live-supervisory", "--notify-parent"]) == 2
    kill.assert_not_called()
    run.assert_not_called()


@pytest.mark.parametrize("http_error", [False, True])
def test_monitor_server_failure_is_retryable_without_remote_diagnostics(http_error):
    import urllib.error
    from unittest.mock import MagicMock

    from lu_machinery.session_supervisor.remote import RemoteEpicClient, RemoteUnavailableError

    response = MagicMock()
    response.__enter__.return_value = response
    response.status = 503
    response.read.return_value = b'{"detail":"hostile-secret"}'

    def opener(*args, **kwargs):
        if http_error:
            raise urllib.error.HTTPError("http://localhost", 503, "unavailable", {}, io.BytesIO(response.read()))
        return response

    with pytest.raises(RemoteUnavailableError) as error:
        RemoteEpicClient(opener=opener).health()
    assert str(error.value) == "Monitor API temporarily unavailable (503)"


@pytest.mark.parametrize("damage", [
    "missing", "declined", "receipt", "delivery", "pid", "float", "duplicate", "malformed", "timeout", "failure",
])
def test_keeper_must_attest_exact_current_handoff(damage, monkeypatch, tmp_path):
    """False, ambiguous, stale and late replies never release the predecessor."""
    import json
    import subprocess
    from types import SimpleNamespace
    from unittest.mock import Mock

    from lu_machinery import host_context

    request = _inbox_watch.SupervisoryRequest("delivery-a", "epic:1", "cto-handoff", 1, "a" * 64)
    reply = dict(accepted=True, delivery_id=request.delivery_id, cto_receipt=request.cto_receipt, provider_pid=23)
    reply.update({
        "declined": {"accepted": 1}, "receipt": {"cto_receipt": "b" * 64}, "delivery": {"delivery_id": "other"},
        "pid": {"provider_pid": 25}, "float": {"provider_pid": 23.0},
    }.get(damage, {}))
    output = json.dumps(reply)
    if damage == "duplicate":
        output = '{"accepted":false,' + output[1:]
    if damage == "malformed":
        output = "[]"
    context = Mock(spec=host_context.HostContext)
    context.private_tools = {} if damage == "missing" else {
        "cto-handoff-verify": SimpleNamespace(path=tmp_path / "verifier"),
    }
    monkeypatch.setattr(host_context, "load_host_context", lambda: context)
    run = Mock(return_value=subprocess.CompletedProcess([], int(damage == "failure"), stdout=output.encode()))
    if damage == "timeout":
        run.side_effect = subprocess.TimeoutExpired("verifier", 10)
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(ValueError):
        _inbox_watch.verify_keeper_acceptance(request, 23)
    assert run.call_count == int(damage != "missing")


@pytest.mark.parametrize("short_window", ["claim", "deadline"])
def test_held_handoff_cannot_spend_the_close_window(short_window, monkeypatch, tmp_path, capsys):
    """Late acceptance must not stop a provider whose fenced close can no longer be acknowledged."""
    import json
    import os
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from lu_machinery.fleet_comms import authority
    from lu_machinery.orchestration import thread_handoff
    from lu_machinery.session_streams import hooks

    stream = thread_handoff.cto_rollover_stream()
    lease = SimpleNamespace(stream_id=stream, generation=1, session_id="source",
                            holder=SimpleNamespace(process_id=os.getppid()))
    monkeypatch.setattr(hooks, "lease_from_environment", lambda: lease)
    monkeypatch.setattr(thread_handoff, "require_cto_predecessor", lambda *_: None)
    root = tmp_path / "fleet"
    authority_service = authority.AuthorityService
    with authority.AuthorityService(root=root) as service:
        monkeypatch.setattr(authority, "AuthorityService", lambda: authority_service(store=service.store))
        recipient, worker = f"supervisor:{stream}", "supervisor:source"
        now = datetime.now(UTC).replace(microsecond=0)
        deadline = (now + timedelta(seconds=70 if short_window == "deadline" else 180)).isoformat()
        did, = service.enqueue_supervisory_request(
            sender="cto-keeper", recipient=recipient, correlation_id="held", idempotency_key="held",
            body=json.dumps(dict(schema="supervisory-wake.v1", action="cto-handoff", generation=1,
                                 stream_id=stream, cto_receipt="a" * 64)), deadline_at=deadline,
        ).delivery_ids
        held = service.claim_next_delivery(recipient, worker, lease_seconds=60 if short_window == "claim" else 180,
                                           now=now.isoformat())
        service.record_supervisory_consumption(did, worker_id=worker, fence_token=held.fence_token,
                                               driver_generation="source", now=now.isoformat())
        wake = f"cto-handoff:{did}:{held.fence_token}"
        with patch.object(_inbox_watch, "verify_keeper_acceptance", side_effect=[ValueError("hold"), None]), \
                patch.object(_inbox_watch, "datetime") as clock:
            clock.now.return_value = now
            assert _inbox_watch.launcher_cto_handoff("verify", wake, str(os.getpid())) == 3
            capsys.readouterr()
            clock.now.return_value = now + timedelta(seconds=50)
            assert _inbox_watch.launcher_cto_handoff("verify", wake, str(os.getpid())) == 3
            assert "CTO_ROLLOVER_CLOSE_WINDOW" in capsys.readouterr().err
        assert service.supervisory_delivery_status(did) == "live_driver_consumed"


def test_directed_authority_failure_keeps_original_action_without_rereading_queue(capsys):
    """Lost authority after a directed read must not fall through to stop on watcher failure."""
    from unittest.mock import Mock

    service, supervisor, lease = Mock(), Mock(), Mock()
    request = _inbox_watch.SupervisoryRequest("delivery-a", "epic:1", "cto-handoff", 1, "a" * 64)
    supervisor.build_capsule.side_effect = KeyError("unreadable evidence")
    with (
        patch.object(_inbox_watch, "pending_supervisory_delivery", side_effect=[Mock(), OSError("queue lost")]),
        patch.object(_inbox_watch, "read_supervisory_request", return_value=request),
    ):
        assert _inbox_watch.consume_supervisory_event(service, supervisor, lease) is None
    assert "CTO_ROLLOVER_AUTHORITY_UNVERIFIED" in capsys.readouterr().err
    service.claim_next_delivery.assert_not_called()
