"""Entry-point tests using real Fleet messages, leases, receipts and restarts."""

from datetime import timedelta
from unittest.mock import Mock

import pytest

from lu_machinery.fleet_comms import authority
from lu_machinery.fleet_comms.external_reviews import Run, Settings, consume

SHA, NEW = "a" * 40, "b" * 40
ASK = f"Independent review requested for ink/book#12@{SHA}"
CONFIG = dict(recipient="worker", coordinator="driver", cto="other", projects={
    "ink": dict(sender="reader", contact="codex", repository="ink/book", binding="book"),
    "dye": dict(sender="editor", contact="agy", repository="dye/paper", binding="paper"),
})


@pytest.fixture
def inbox(tmp_path, monkeypatch, placeholder_seats_registered):
    now = authority._utc_now()
    monkeypatch.setattr(authority, "_utc_now", lambda: now)
    runs = {}
    runner = Mock()
    runner.authenticate.return_value = "reader"
    runner.head.return_value = SHA
    runner.active.return_value = 0
    runner.lookup.side_effect = runs.get
    runner.start.side_effect = lambda task, *_: runs.update({task: Run("running")})

    def tick(body=None, sender="reader", advance=False):
        nonlocal now
        if advance:
            now += timedelta(minutes=2)
        with authority.AuthorityService(root=tmp_path) as fleet:
            if body:
                fleet.publish_message(sender=sender, recipients=["worker"], body=body)
            return consume(fleet, Settings.model_validate(CONFIG), runner)

    def read(contact="codex"):
        with authority.AuthorityService(root=tmp_path) as fleet:
            lease = fleet.claim_next_delivery(contact, contact)
            if not lease:
                return ""
            fleet.acknowledge_delivery(lease.delivery.delivery_id, worker_id=contact, fence_token=lease.fence_token)
            return fleet.read_message_body(lease.delivery.message_id)

    return tick, read, runner, runs


def test_spoof_or_unregistered_sender_never_selects_contact(inbox):
    tick, read, runner, _ = inbox
    tick(ASK, "editor")
    runner.authenticate.return_value = "outsider"
    tick(ASK, "outsider")
    assert runner.refuse.call_count == 2 and not read() and not read("agy")
    runner.head.assert_not_called()
    runner.lookup.assert_not_called()


@pytest.mark.parametrize(("body", "reason"), [(ASK[:-1], "Example"), (ASK + " --model x", "Example"),
                                               (ASK.replace("ink/book", "dye/paper"), "repository")])
def test_bad_request_cannot_reach_forge(inbox, body, reason):
    tick, read, runner, _ = inbox
    tick(body)
    assert reason in read()
    runner.head.assert_not_called()
    runner.start.assert_not_called()


@pytest.mark.parametrize(("head", "reason"), [(NEW, NEW), ("closed", "closed"), (None, "unavailable")])
def test_refuse_unreviewable_heads(inbox, head, reason):
    tick, read, runner, _ = inbox
    runner.head.return_value = head
    tick(ASK)
    assert reason in read()
    runner.start.assert_not_called()


def test_restart_cannot_drop_waiters_exceed_capacity_or_duplicate_or_conflate_projects(inbox):
    tick, read, runner, runs = inbox
    runner.active.return_value = 2
    tick(ASK)
    assert "waiting" in read() and not runs
    runner.active.return_value = 1
    tick(advance=True)
    tick(ASK)
    assert "running" in read() and "running" in read() and runner.start.call_count == 1
    runner.authenticate.return_value = "editor"
    tick(ASK.replace("review", "read-only review").replace("ink/book", "dye/paper"), "editor")
    assert len(runs) == 2
    assert runner.start.call_args.args[1:] == ("dye", Settings.model_validate(CONFIG).projects["dye"], 12, SHA)


def test_lost_launch_response_and_lost_ack_do_not_relaunch(inbox, monkeypatch):
    tick, read, runner, runs = inbox

    def interrupt(task, *_):
        runs[task] = Run("unknown")
        raise TimeoutError

    runner.start.side_effect = interrupt
    with pytest.raises(TimeoutError):
        tick(ASK)
    tick(advance=True)
    assert "unknown" in read()
    runs[next(iter(runs))] = Run("done", SHA, "APPROVE", "result\x00" + "!" * 5000)
    runner.head.return_value = NEW
    with monkeypatch.context() as patch:
        patch.setattr(authority.AuthorityService, "acknowledge_delivery", Mock(side_effect=TimeoutError))
        with pytest.raises(TimeoutError):
            tick(advance=True)
    runs.clear()
    runner.head.return_value = SHA
    tick(advance=True)
    reply = read()
    assert SHA in reply and NEW in reply and "APPROVE" in reply and "\x00" not in reply
    assert len(reply) < 4500 and runner.start.call_count == 1 and not read()


@pytest.mark.parametrize(("run", "head", "starts"), [
    (Run("provider_failed"), SHA, 2), (Run("provider_failed"), NEW, 1),
    (Run("provider_failed", SHA, "BLOCKED"), SHA, 1), (Run("done", NEW, "APPROVE"), SHA, 1),
    (Run("done", SHA, "", "private"), SHA, 1), (Run("failed"), SHA, 1),
])
def test_only_proven_failure_retries_and_alerts_are_compact(inbox, run, head, starts):
    tick, read, runner, runs = inbox
    tick(ASK)
    assert "running" in read()
    runner.head.return_value = head
    runs[next(iter(runs))] = run
    tick(advance=True)
    if starts == 2:
        assert len(runs) == 2
        runs[next(reversed(runs))] = run
        tick(advance=True)
    assert runner.start.call_count == starts
    replies = [read(name) for name in ("codex", "driver", "other")]
    assert all(f"ink#12@{SHA}" in reply and "failed" in reply and "private" not in reply for reply in replies)


def test_ambiguous_routes_cannot_cross_project_boundaries():
    for field in ("sender", "contact"):
        duplicate = CONFIG["projects"]["ink"][field]
        projects = {**CONFIG["projects"], "dye": {**CONFIG["projects"]["dye"], field: duplicate}}
        with pytest.raises(ValueError):
            Settings.model_validate({**CONFIG, "projects": projects})
