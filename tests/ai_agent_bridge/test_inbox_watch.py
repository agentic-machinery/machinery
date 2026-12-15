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
from tests.orchestration.test_codex_driver_rollover_recovery import ready_packet as ready_packet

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
    service.cto_binding.return_value = None
    monkeypatch.setattr("lu_machinery.fleet_comms.authority.cto_transfer_projection", lambda *_: None)
    monkeypatch.setattr("lu_machinery.orchestration.thread_handoff.cto_protocol_enabled", lambda: False)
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
        elif action == "cto-handoff":
            # A legacy, unbound handoff cannot cause a shutdown after recovery.
            with pytest.raises(StopIteration):
                _inbox_watch.run_live_supervisory_watcher(interval_seconds=30)
            service.act_on_supervisory_delivery.assert_not_called()
        else:
            assert _inbox_watch.run_live_supervisory_watcher(interval_seconds=30) == 75
            service.act_on_supervisory_delivery.assert_not_called()
    assert [call.args[0] for call in sleep.call_args_list] == [30, 60, 120, 240, 300, 300, 30, 30, 60] + (
        [30] if action != "restart" else []
    )
    assert service.claim_next_delivery.call_count == 2
    assert service.record_supervisory_consumption.call_count == 2
    service.refuse_supervisory_delivery.assert_not_called()
    assert supervisor.handoff_driver.call_count == int(action == "restart")
    captured = capsys.readouterr()
    assert captured.out == {"cto-handoff": "", "wake": "", "restart": "event\n"}[action]
    notices = captured.err.splitlines()
    if action == "cto-handoff":
        assert "CTO_ROLLOVER_BINDING_MISMATCH" in notices.pop()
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


@pytest.mark.parametrize("policy", ["missing", "expired", "full", "cleanup", "bad", "duplicate", "link", "naive"])
def test_directed_pause_cannot_be_bypassed_by_cleanup_or_bad_input(policy, tmp_path):
    from types import SimpleNamespace

    from lu_machinery.orchestration.cto_start_probe import require_unpaused

    path = tmp_path / "policy"
    context = SimpleNamespace(cto=SimpleNamespace(lane_pause_file=path))
    future = "2099-01-01T00:00:00+00:00"
    data = {"until": future, "cleanup_until_handoff": policy == "cleanup", "handoff_done": False}
    if policy == "expired":
        data["until"] = "2001-01-01T00:00:00Z"
    if policy == "naive":
        data["until"] = future[:-6]
    if policy == "link":
        path.symlink_to(tmp_path / "absent")
    elif policy != "missing":
        import json

        path.write_text({"duplicate": '{"lanes": {}, "lanes": {}}', "bad": "[]"}.get(
            policy, json.dumps({"lanes": {"cto": data}}),
        ))
    if policy in ("missing", "expired"):
        require_unpaused(context)
    else:
        with pytest.raises(ValueError, match="CTO_ROLLOVER_PAUSE"):
            require_unpaused(context)


@pytest.mark.parametrize("damage", ["claim", "deadline", "signature", "child", "pause", "none"])
def test_held_handoff_cannot_spend_the_close_window(damage, ready_packet, monkeypatch, capsys):
    """Late or changed admission never authorizes TERM. Even successful verification cannot acknowledge."""
    import os
    from dataclasses import replace
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace

    from lu_machinery.fleet_comms import authority
    from lu_machinery.orchestration import cto_start_probe, thread_handoff
    from lu_machinery.session_streams import hooks

    c = ready_packet
    did = c.invoke(*c.ready)["delivery_id"]
    event = c.consume()
    lease = replace(c.source, holder=replace(c.source.holder, process_id=os.getppid()))
    monkeypatch.setattr(hooks, "lease_from_environment", lambda: lease)
    monkeypatch.setattr(thread_handoff, "require_cto_predecessor", lambda *_: None)

    monkeypatch.setenv("LU_DRIVER_SCOPE_UNIT", c.scope)

    def start(*args):
        if damage == "pause":
            raise ValueError("CTO_ROLLOVER_PAUSED")
        return SimpleNamespace(source_scope_unit=c.scope, signature="changed" if damage == "signature" else "original")

    monkeypatch.setattr(cto_start_probe, "directed_start", start)
    original = authority.AuthorityService.get_delivery

    def get_delivery(self, *args, **kwargs):
        delivery = original(self, *args, **kwargs)
        now = datetime.now(UTC)
        expires = (now + timedelta(seconds=10 if damage == "claim" else 60)).isoformat()
        deadline = (now + timedelta(seconds=10)).isoformat() if damage == "deadline" else None
        return replace(delivery, lease_expires_at=expires, deadline_at=deadline)

    monkeypatch.setattr(authority.AuthorityService, "get_delivery", get_delivery)
    wake = f"cto-handoff:{did}:{event.fence_token}:original"
    child = str(os.getppid() if damage == "child" else os.getpid())
    assert _inbox_watch.launcher_cto_handoff("verify", wake, child) == (0 if damage == "none" else 3)
    if damage in ("claim", "deadline"):
        assert "CTO_ROLLOVER_CLOSE_WINDOW" in capsys.readouterr().err
    assert c.service.supervisory_delivery_status(did) == "live_driver_consumed"


def test_cto_watcher_immediate_first_read_bounded_holds_and_no_attempt_during_transport(monkeypatch, ready_packet):
    """A slow refused preflight cannot spend a delivery attempt, spin or generate repeated alerts."""
    from unittest.mock import Mock

    from lu_machinery.orchestration import cto_start_probe
    from lu_machinery.session_streams import hooks

    c = ready_packet
    did = c.invoke(*c.ready)["delivery_id"]
    monkeypatch.setattr(hooks, "lease_from_environment", lambda: c.source)
    monkeypatch.setattr("lu_machinery.session_supervisor.SessionSupervisor",
                        lambda *a, **kw: Mock(remote=c.remote))
    waits = []
    start = Mock(signature="approved")
    monkeypatch.setattr(_inbox_watch, "launcher_cto_handoff", Mock(return_value=0))

    def transport():
        assert c.service.get_delivery(did).state == "queued"
        if len(waits) < 6:
            raise ValueError("CTO_ROLLOVER_PREFLIGHT_REFUSED")

    start.preflight.side_effect = transport
    monkeypatch.setattr(cto_start_probe, "directed_start", lambda *_: start)
    def sleep(delay):
        assert len(waits) < 7, "preflight was never admitted"
        waits.append(delay)

    # Keep subprocess timeouts on the real clock during authority checks.
    clock = Mock(wraps=_inbox_watch.time)
    clock.sleep.side_effect = sleep
    monkeypatch.setattr(_inbox_watch, "time", clock)
    assert _inbox_watch.run_live_supervisory_watcher() == 75
    assert waits == [1, 2, 4, 8, 15, 15]
    assert c.service.store.connection.execute(
        "SELECT count(*) FROM authority_idempotency WHERE namespace=?", (f"cto-hold:{did}",),
    ).fetchone()[0] == 1
    assert c.service.get_delivery(did).fence_token == 1


def test_second_launcher_refusal_keeps_one_alert_and_binding_beyond_three_fences(ready_packet, tmp_path, monkeypatch):
    """Rejected stop proofs must leave the provider alive and the original consumed transfer recoverable."""
    import os
    import subprocess
    import sys
    from datetime import timedelta

    from lu_machinery.common.repo_root import machinery_path
    from lu_machinery.fleet_comms import authority

    c = ready_packet
    clock = authority._utc_now()
    monkeypatch.setattr(authority, "_utc_now", lambda: clock)
    did = c.invoke(*c.ready)["delivery_id"]
    binding = c.service.cto_binding(did)
    journal = tmp_path / "journal"
    logger = tmp_path / "logger"
    logger.write_text('#!/bin/sh\necho "$*" >> "$JOURNAL"\n')
    logger.chmod(0o755)
    # Keep the subprocess on the same isolated plane as the fixture.
    interpreter = tmp_path / "fixture-python"
    interpreter.write_text(r"""#!/usr/bin/env bash
set -eu
[[ $6 == -c ]]
prefix="from pathlib import Path; from lu_machinery import host_context; host_context.DEFAULT_PATH = Path('absent-host.v1.json'); "
exec "$FIXTURE_PYTHON" "${@:1:6}" "$prefix$7" "${@:8}"
""")
    interpreter.chmod(0o755)
    script = r"""
set -eu
source "$1"
LC_MODE=driver LC_PROVIDER=claude LC_DRIVER_CHILD_PID=$$
exec 219>/dev/null
LC_SUPERVISORY_DELIVERY=$2:$$:1000000000000000000
session_supervisor_preflight_successor && exit 91
[[ $? == 3 ]] && kill -0 "$LC_DRIVER_CHILD_PID"
"""
    expected = []
    for fence in range(1, 5):
        event = c.consume()
        assert event.fence_token == fence
        wake = f"cto-handoff:{did}:{fence}:{'a' * 64}"
        result = subprocess.run(
            ["bash", "-c", script, "start-claude-cto.sh", str(machinery_path("lib/session_supervisor.sh")), wake],
            env={**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "JOURNAL": str(journal),
                 "LU_PYTHON": str(interpreter), "FIXTURE_PYTHON": sys.executable},
            cwd=tmp_path, check=False, capture_output=True, timeout=15,
        )
        assert result.returncode == 0 and result.stdout == result.stderr == b"", result
        expected.append(f"-t lu-driver CTO_ROLLOVER_WAKE_EXPIRED delivery_id={did} fence={fence}")
        assert journal.read_text().splitlines() == expected
        snapshot = c.invoke("deliveries", "cto-transfer")["transfer"]
        assert snapshot["holds"] == ["shutdown"] and snapshot["consumed"] and snapshot["delivery_id"] == did
        assert c.service.cto_binding(did) == binding
        clock += timedelta(seconds=61)
        c.service.reclaim_expired_deliveries(recipient=f"supervisor:{c.stream}")
        assert c.service.get_delivery(did).state == "queued"
    assert c.service.store.connection.execute(
        "SELECT count(*) FROM comms_messages WHERE kind='cto-handoff-hold'"
    ).fetchone()[0] == 1
    assert c.consume().delivery_id == did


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


def _unbound_cto(c):
    import json

    return c.service.enqueue_supervisory_request(
        sender="claude-cto-before", recipient=f"supervisor:{c.stream}", correlation_id="legacy",
        idempotency_key=f"cto-handoff:{c.stream}:7:{c.receipt}",
        body=json.dumps(dict(schema="supervisory-wake.v1", action="cto-handoff", generation=7,
                             stream_id=c.stream, cto_receipt=c.receipt)),
    ).delivery_ids[0]


@pytest.mark.parametrize("action", ["cto-handoff", "restart"])
def test_prepared_or_forged_delivery_cannot_authorize_exit(ready_packet, monkeypatch, action):
    """Neither an exact envelope nor preparation substitutes for validated publication and preflight."""
    from lu_machinery.fleet_comms.authority import AuthorityServiceError
    from lu_machinery.orchestration import thread_handoff as th

    c = ready_packet
    assert c.consume() is _inbox_watch.MONITOR_NOT_CONTACTED
    assert c.invoke(*c.detect, rc=2)["error_code"] == "CTO_ROLLOVER_DELIVERY_UNVERIFIED"
    if action == "restart":
        import json
        from datetime import timedelta

        from lu_machinery.fleet_comms import authority

        generic, = c.service.enqueue_supervisory_request(
            sender="fixture", recipient=f"supervisor:{c.stream}", correlation_id="ordinary", idempotency_key="ordinary",
            body=json.dumps(dict(schema="supervisory-wake.v1", action=action, generation=7, stream_id=c.stream)),
        ).delivery_ids
        monkeypatch.setattr(authority, "_utc_now", lambda: th.utc_now() - timedelta(seconds=5))
        did = c.invoke(*c.ready)["delivery_id"]
        assert _inbox_watch.supervisory_launch_plan(c.service, c.remote, generic, c.stream) is None
        assert c.consume(restart_preflight=lambda: False) is None
        assert c.service.get_delivery(generic).state == "failed"
        assert c.service.supervisory_delivery_status(generic) == "refused"
        assert c.consume().delivery_id == did
        return
    for field in ("correlation_id", "idempotency_key"):
        kw = dict(correlation_id="copy", idempotency_key="copy")
        kw[field] = f"cto-ready-v1:{c.stream}:7:{c.receipt}"
        with pytest.raises(AuthorityServiceError, match="RESERVED_KEY"):
            c.service.enqueue_supervisory_request(
                sender="claude-cto-before", recipient=f"supervisor:{c.stream}", body="{}", **kw,
            )
    fake = _unbound_cto(c)
    assert c.consume() is None
    assert c.service.supervisory_delivery_status(fake) == "refused"
    assert _inbox_watch.supervisory_launch_plan(c.service, c.remote, fake, c.stream) is None
    did = c.invoke(*c.ready)["delivery_id"]
    assert c.invoke(*c.detect)["cto_receipt"] == c.receipt
    assert c.invoke(*c.detect, "--cto-receipt", c.receipt, "--current-thread-id", "successor",
                    rc=2)["error_code"] == "CTO_ROLLOVER_DELIVERY_UNVERIFIED"
    assert c.consume(preflight=None) is None
    assert c.consume(preflight=lambda *_: False) is None
    assert c.service.get_delivery(did).attempt_count == 0

    def lose_capability(*_):
        monkeypatch.setattr(th, "cto_protocol_enabled", lambda: False)
        return True

    assert c.consume(preflight=lose_capability) is None
    assert not c.service.cto_consumed(did)


@pytest.mark.parametrize("stranded", [True, False])
def test_old_key_unbound_delivery_cannot_block_ready(ready_packet, monkeypatch, stranded):
    """An old-key collision must advance via fenced refusal, never adoption."""
    from datetime import timedelta

    from lu_machinery.fleet_comms import authority
    from lu_machinery.orchestration import thread_handoff as th

    c = ready_packet
    fake = _unbound_cto(c)
    if stranded:
        held = c.service.claim_next_delivery(f"supervisor:{c.stream}", "supervisor:other")
        assert held.delivery.delivery_id == fake
    monkeypatch.setattr(authority, "_utc_now", lambda: th.utc_now() - timedelta(seconds=5))
    did = c.invoke(*c.ready)["delivery_id"]
    assert did != fake and c.consume() is None
    assert c.service.get_delivery(fake).state == "failed"
    if stranded:
        assert c.service.get_delivery(fake).fence_token > held.fence_token
    assert c.service.get_delivery(did).state == "queued"
    assert c.consume().delivery_id == did


@pytest.mark.parametrize("confirmed", [False, True])
def test_g_plus_one_takes_over_unexpired_delivery(ready_packet, monkeypatch, confirmed):
    """Only the live successor can ack, even after its next note superseded the confirmed one."""
    from lu_machinery.fleet_comms.authority import AuthorityServiceError
    from lu_machinery.orchestration import thread_handoff as th

    c = ready_packet
    did = c.invoke(*c.ready)["delivery_id"]
    event = c.consume()
    assert c.service.get_delivery(did).lease_owner == "supervisor:predecessor"
    args = dict(worker_id="supervisor:predecessor", fence_token=event.fence_token)
    for operation in (c.service.act_on_supervisory_delivery, c.service.refuse_supervisory_delivery):
        with pytest.raises(AuthorityServiceError, match="DIRECTED_REQUIRED"):
            operation(did, **args)
    successor = c.select("codex", "successor", 8, event.successor_session_id)
    if confirmed:
        monkeypatch.setenv(th.CTO_ROLLOVER_RECEIPT_ENV, c.receipt)
        assert c.invoke(*c.advance)["status"] == "resumed"
        assert c.invoke(*c.advance, "--confirm")["status"] == "started"
        request = c.invoke("deliveries", "cto-request", "--generation", "8", "--predecessor", "successor",
                           "--destination", "claude", "--reason", "next")
        c.note.update(id="C-78", statement=f"Request id: {request['request_id']}\nPredecessor thread: successor\n"
                      "Stream generation: 8\nDestination provider: claude\n")
        prepare = ["prepare", "--agent", "codex-epics", "--active-thread-id", "successor",
                   "--cto-target", "claude", "--cto-note", "C-78"]
        assert c.invoke(*prepare, rc=2)["error_code"] == "CTO_ROLLOVER_ALREADY_PENDING"
    assert c.consume(successor) is None
    terminal = c.service.get_delivery(did)
    assert terminal.state == "acknowledged" and terminal.fence_token > event.fence_token
    assert c.consume(successor) is _inbox_watch.MONITOR_NOT_CONTACTED
    assert c.service.cto_consumed(did)
    assert [r[0] for r in c.service.store.connection.execute(
        "SELECT state FROM authority_delivery_attempts WHERE delivery_id=? ORDER BY fence_token", (did,),
    )] == ["reclaimed", "acknowledged"]
    with pytest.raises(AuthorityServiceError):
        c.service.acknowledge_delivery(did, **args)
    if confirmed:
        assert c.invoke(*prepare)["request_id"] == request["request_id"]


@pytest.mark.parametrize("proof", ["confirmed", "pending", "wrong-session", "wrong-thread"])
def test_g_plus_two_reconciles_or_skips_unacked_handoff(ready_packet, monkeypatch, proof):
    """Later generations can reconcile an exact started packet or hold it without wedging subsequent mail."""
    import json

    from lu_machinery.orchestration import thread_handoff as th
    from lu_machinery.session_supervisor.remote import RemoteEpicClient, RemoteUnreachableError

    def offline(*args, **kwargs):
        raise RemoteUnreachableError("connection failure")

    c = ready_packet
    did = c.invoke(*c.ready)["delivery_id"]
    if proof == "confirmed":
        with monkeypatch.context() as patch:
            patch.setattr(RemoteEpicClient, "stream", offline)
            with pytest.raises(RemoteUnreachableError):
                c.consume()
        assert c.invoke("deliveries", "cto-transfer")["transfer"]["holds"] == []
    event = c.consume()
    confirmed = proof == "confirmed"
    if proof != "pending":
        c.select("codex", "successor", 8, event.successor_session_id)
        monkeypatch.setenv(th.CTO_ROLLOVER_RECEIPT_ENV, c.receipt)
        assert c.invoke(*c.advance)["status"] == "resumed"
        assert c.invoke(*c.advance, "--confirm")["status"] == "started"
        if not confirmed:
            packet = th.load_state(c.path)
            key = "session_id" if proof == "wrong-session" else "thread_id"
            packet["replacement"]["cto_destination"][key] = "someone-else"
            th.write_json_atomic(c.path, packet)
    later = c.select("claude", "later", 9, "later-session")
    if confirmed:
        with monkeypatch.context() as patch:
            patch.setattr(RemoteEpicClient, "stream", offline)
            with pytest.raises(RemoteUnreachableError):
                c.consume(later)
        assert _inbox_watch.pending_supervisory_delivery(c.service, c.stream).delivery_id == did
    assert c.consume(later) is None
    view = c.invoke("deliveries", "cto-transfer", "--cto-receipt", c.receipt)["transfer"]
    assert view["delivery_id"] == did
    assert view["excluded"] is not confirmed
    assert view["state"] == ("acknowledged" if confirmed else "running")
    assert view["consumed"]
    c.service.reclaim_expired_deliveries(recipient=f"supervisor:{c.stream}", now=th.utc_now().isoformat())
    assert c.service.claim_next_delivery(f"supervisor:{c.stream}", "other") is None
    wake, = c.service.enqueue_supervisory_request(
        sender="fixture", recipient=f"supervisor:{c.stream}", correlation_id="wake", idempotency_key="wake",
        body=json.dumps(dict(schema="supervisory-wake.v1", action="wake", generation=9, stream_id=c.stream)),
    ).delivery_ids
    assert _inbox_watch.pending_supervisory_delivery(c.service, c.stream).delivery_id == wake
    assert c.consume(later) is None
    assert c.service.get_delivery(wake).state == "acknowledged"


@pytest.mark.parametrize("session", ["surviving", "gone"])
def test_waiter_loss_requires_exact_close_and_collection_before_fresh_terminal(ready_packet, monkeypatch, session):
    """No interactive inspection or retry can spend a second generation after a lost waiter."""
    import subprocess
    from types import SimpleNamespace

    from lu_machinery.orchestration import cto_start_probe as probe

    c = ready_packet
    did = c.invoke(*c.ready)["delivery_id"]
    start = SimpleNamespace(argv=("/starter", "--provider", "codex", "--here"),
                            env={"LU_DIRECTED_SIGNATURE": "sig", "TMUX_PANE": "%19"})
    commands = []
    state = "active"

    def resolve(provider, receipt, *, parent_only):
        assert parent_only and (provider, receipt) == ("codex", c.receipt)
        return start

    def execute(args, **kw):
        if args[0] == "systemctl":
            assert args[:4] == ["systemctl", "--user", "show", c.scope]
            output = f"Id={c.scope}\nLoadState=loaded\nActiveState={state}\n"
            return subprocess.CompletedProcess(args, 0, stdout=output)
        assert args[0] == "tmux" and args[1] in ("has-session", "new-session", "new-window")
        commands.append(args)
        return subprocess.CompletedProcess(args, int(args[1] == "has-session" and session == "gone"))

    monkeypatch.setattr(probe, "directed_start", resolve)
    monkeypatch.setattr(probe, "subprocess", SimpleNamespace(
        run=execute, DEVNULL=subprocess.DEVNULL, SubprocessError=subprocess.SubprocessError,
    ))
    for status in ("active", "expired"):
        c.monitor.update(state=status, session_state="open")
        assert probe.recover_directed_cli(did) == 4
    assert not c.service.cto_consumed(did)
    c.monitor.update(state="released", session_state="closed")
    with pytest.raises(ValueError, match="SCOPE_UNVERIFIED"):
        probe.recover_directed(did)
    assert not commands
    state = "inactive"
    assert probe.recover_directed_cli(did) == 0
    assert len(commands) == 2
    assert commands[1][1] == ("new-window" if session == "surviving" else "new-session")
    assert commands[1][-7:] == ["/usr/bin/env", "-i", "LU_DIRECTED_SIGNATURE=sig",
                                "/starter", "--provider", "codex", "--pane"]
    c.monitor.update(generation=8, state="active", session_state="open")
    with pytest.raises(ValueError):
        probe.recover_directed(did)
    assert len(commands) == 2
