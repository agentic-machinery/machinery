"""Crash and race tests at the Fleet / T3 boundary. Only T3 is a stand-in."""

from __future__ import annotations

import fcntl
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from lu_machinery.fleet_comms import t3_waker
from lu_machinery.fleet_comms.authority import AuthorityService
from lu_machinery.orchestration import pr_wait
from tests.fleet_comms.test_seat_wait import FakeClock, _publish, _write_task
from tests.fleet_comms.test_seat_wait import isolated_env as isolated_env

pytestmark = pytest.mark.usefixtures("placeholder_seats_registered")


class Server:
    thread = "scratch"

    def __init__(self) -> None:
        self.question = self.race = self.lose_reply = False
        self.settled = self.archived = False
        self.calls: list[str] = []
        self.items: list[dict[str, Any]] = []
        self.receipts: dict[str, dict[str, Any]] = {}

    def call(self, name: str, **args: Any) -> dict[str, Any]:
        self.calls.append(name)
        runs = list(self.receipts.values())
        if name == "t3_thread_read":
            active = next((r["runId"] for r in runs if r["status"] == "running"), None)
            return {
                "thread": {"threadId": self.thread, "archived": self.archived, "settled": self.settled, "activeRunId": active,
                           "status": "idle", "pendingRequestCount": int(self.question)},
                "items": list(self.items), "recentRuns": runs,
            }
        if name == "t3_queue":
            run = next(r for r in runs if r["runId"] == args["queuedRunId"])
            assert run["status"] == "queued"
            if args["action"] == "read":
                return {"queuedRunId": run["runId"], "text": run["text"], "truncated": False}
            assert args["action"] == "cancel"
            run["status"] = "cancelled"
            raise ConnectionResetError  # accepted, reply lost
        assert name == "t3_thread_send" and args["mode"] == "queue"
        key = args["clientRequestId"]
        if key in self.receipts:
            return self.receipts[key]
        if self.race:
            self.question = True
        receipt = self.receipts[key] = {
            "messageId": f"message:mcp:client:thread-send:{key}", "threadId": self.thread,
            "runId": str(len(runs)), "text": args["message"], "status": "queued" if self.question else "running",
        }
        if not self.question:
            self.items.append({**receipt, "type": "user_message", "visibility": "local",
                               "sourceThreadId": self.thread, "createdBy": "agent", "creationSource": "mcp"})
        if self.lose_reply:
            self.lose_reply = False
            raise ConnectionResetError
        return receipt

    def finish(self, status: str = "completed") -> None:
        next(reversed(self.receipts.values()))["status"] = status


@pytest.fixture
def seat(request: pytest.FixtureRequest) -> tuple[t3_waker.Waker, Server]:
    plane, _, _ = request.getfixturevalue("isolated_env")
    holder = plane / "holder"
    holder.write_text("driver scratch")
    server = Server()
    return t3_waker.Waker(plane, "driver", holder, server), server


def mail(waker: t3_waker.Waker) -> str:
    return str(_publish(waker.root, sender="worker", recipient="driver", body="private payload").delivery_ids[0])


def test_an_hour_asleep_never_calls_t3(seat):
    waker, server = seat
    clock = FakeClock()
    start = clock.monotonic()
    assert waker.tick(timeout=3600, clock=clock.monotonic, sleep_fn=clock.sleep, utc_now=clock.utc_now) == "timeout"
    assert clock.monotonic() - start == 3600
    assert not server.calls


def test_settled_conversation_still_gets_mail(seat):
    waker, server = seat
    server.settled = True
    did = mail(waker)
    waker.tick(timeout=0)
    assert [item["text"] for item in server.items] == [f"You have mail {did}"]


def test_archived_conversation_reports_once_without_taking_mail_or_changing_threads(seat):
    waker, server = seat
    server.archived = True
    did = mail(waker)
    for _ in range(2):
        assert replace(waker).tick(timeout=0) == "fault"
    assert server.calls == ["t3_thread_read", "t3_thread_read"]
    with AuthorityService(root=waker.root) as db:
        assert db.get_delivery(did).state == "queued"
        alerts = db.claim_deliveries("claude-cto", "observer", lease_seconds=300, max_attempts=3)
        assert len(alerts) == 1 and did in db.read_message_body(alerts[0].delivery.message_id)


def test_already_handled_delivery_skips_thread_lookup(seat):
    waker, server = seat
    did = mail(waker)
    with AuthorityService(root=waker.root) as db:
        lease = db.claim_next_delivery("driver", "holder")
        db.acknowledge_delivery(did, worker_id="holder", fence_token=lease.fence_token)
    assert waker.wake(did) == "handled"
    assert not server.calls


def test_ten_deliveries_one_wake_even_after_lost_reply(seat):
    waker, server = seat
    ids = {mail(waker) for _ in range(10)}
    server.lose_reply = True
    with pytest.raises(ConnectionResetError):
        waker.tick(timeout=0)
    replace(waker).tick(timeout=0)
    assert len(server.items) == 1
    assert server.items[0]["text"] in {f"You have mail {did}" for did in ids}
    with AuthorityService(root=waker.root) as db:
        leases = db.claim_deliveries("driver", "holder", lease_seconds=300, max_attempts=3)
        assert {lease.delivery.delivery_id for lease in leases} == ids
        for lease in leases:
            db.acknowledge_delivery(lease.delivery.delivery_id, worker_id="holder", fence_token=lease.fence_token)
    server.finish()
    assert replace(waker).tick(timeout=0) == "timeout"
    assert server.calls.count("t3_thread_send") == 1


def test_question_race_and_paused_queue_recover_only_our_wake(seat):
    waker, server = seat
    did = mail(waker)
    server.question = True
    waker.tick(timeout=0)
    assert server.calls == ["t3_thread_read"]
    server.question = False
    server.race = server.lose_reply = True
    with pytest.raises(ConnectionResetError):
        waker.tick(timeout=0)
    replace(waker).tick(timeout=0)
    assert server.question and not server.items and len(server.receipts) == 1
    server.question = server.race = False  # restart leaves the wake paused
    replace(waker).tick(timeout=0)  # recover the queued receipt by its server key
    with pytest.raises(ConnectionResetError):
        replace(waker).tick(timeout=0)
    replace(waker).tick(timeout=0)
    assert [item["text"] for item in server.items] == [f"You have mail {did}"]


def test_off_and_fresh_handover_leave_mail_for_successor(seat):
    waker, server = seat
    waker.holder.write_text("")
    waker.tick(timeout=0)
    assert not server.calls
    with waker.holder.open("w") as gate:
        fcntl.flock(gate, fcntl.LOCK_EX)
        did = mail(waker)
        gate.write("driver scratch")
        gate.flush()
        waker.tick(timeout=0)
        assert not server.calls
    replace(waker).tick(timeout=0)
    assert [item["text"] for item in server.items] == [f"You have mail {did}"]


def test_empty_turn_retries_once_then_escalates_once_without_ack(seat):
    waker, server = seat
    did = mail(waker)
    waker.tick(timeout=0)
    server.finish()
    replace(waker).tick(timeout=0)
    assert len(server.items) == 2
    server.finish()
    for _ in range(2):
        replace(waker).tick(timeout=0)
    with AuthorityService(root=waker.root) as db:
        assert db.get_delivery(did).state == "queued"
        faults = db.claim_deliveries("claude-cto", "observer", lease_seconds=300, max_attempts=3)
        assert len(faults) == 1 and did in db.read_message_body(faults[0].delivery.message_id)
    assert server.calls.count("t3_thread_send") == 2


def test_crash_after_effect_before_ack_reclaims_without_repeating_effect(seat):
    waker, server = seat
    did = mail(waker)
    waker.tick(timeout=0)
    with AuthorityService(root=waker.root) as db:
        past = (datetime.now(UTC) - timedelta(minutes=1)).isoformat()
        lease = db.claim_next_delivery("driver", "first", lease_seconds=1, now=past)
        assert lease.delivery.delivery_id == did
        first = db.publish_message(sender="driver", recipients=["worker"], body="applied", idempotency_key=did)
        server.finish("interrupted")
        replace(waker).tick(timeout=0)
        assert len(server.items) == 2
        recovered = db.claim_next_delivery("driver", "successor")
        assert recovered.fence_token > lease.fence_token
        second = db.publish_message(sender="driver", recipients=["worker"], body="applied", idempotency_key=did)
        assert second.delivery_ids == first.delivery_ids
        db.acknowledge_delivery(did, worker_id="successor", fence_token=recovered.fence_token)
    server.finish()
    assert replace(waker).tick(timeout=0) == "timeout"


@pytest.mark.parametrize("event", ["worker-ended", "ci_red"])
def test_watcher_crash_after_publication_replays_one_delivery(seat, monkeypatch, event):
    waker, server = seat
    tasks = waker.root.parent / "tasks"
    opts: dict[str, Any] = {"timeout": 0, "tasks_dir": tasks}
    if event == "worker-ended":
        opts["watch_initiator"] = "driver"
        _write_task(tasks, "child", initiator="driver")
        waker.tick(**opts)
        _write_task(tasks, "child", initiator="driver", status="done")
    else:
        def read(repo, **kwargs):
            obs = pr_wait.ObservedPR(repo=repo, number=7, state="OPEN", head_sha="a" * 40, checks_state="red")
            return pr_wait.RepoPRBatch(repo=repo, ok=True, by_number={7: obs})

        opts.update(prs=[("test/project", 7)], repo_pr_reader=read)
    with monkeypatch.context() as patch:
        def crash(self, fact):
            forward(self, fact)
            raise SystemExit

        forward = t3_waker.Waker.forward
        patch.setattr(t3_waker.Waker, "forward", crash)
        with pytest.raises(SystemExit):
            waker.tick(**opts)
    replace(waker).tick(**opts)
    with AuthorityService(root=waker.root) as db:
        lease = db.claim_next_delivery("driver", "holder")
        assert json.loads(db.read_message_body(lease.delivery.message_id))["event"] == event
        db.acknowledge_delivery(lease.delivery.delivery_id, worker_id="holder", fence_token=lease.fence_token)
    server.finish()
    replace(waker).tick(**opts)
    assert replace(waker).tick(**opts) == "timeout"
    assert len(server.items) == 1
