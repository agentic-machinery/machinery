"""Crash and race tests at the Fleet / T3 boundary. Only T3 is a stand-in."""

from __future__ import annotations

import fcntl
import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any

import pytest

from lu_machinery.dispatcher import seat_parent
from lu_machinery.fleet_comms import t3_waker
from lu_machinery.fleet_comms.authority import AuthorityService
from lu_machinery.orchestration import pr_wait
from lu_machinery.session_streams import LeaseHolder, SessionStreamDatabase, SessionStreamStore, t3_handover
from lu_machinery.signals.notify import _clean_email
from tests.fleet_comms.test_seat_wait import FakeClock, _publish, _write_task
from tests.fleet_comms.test_seat_wait import isolated_env as isolated_env

pytestmark = pytest.mark.usefixtures("placeholder_seats_registered")


class Server:
    thread = "scratch"

    def __init__(self) -> None:
        self.question = self.race = self.lose_reply = False
        self.settled = self.archived = False
        self.background = False
        self.calls: list[str] = []
        self.items: list[dict[str, Any]] = []
        self.receipts: dict[str, dict[str, Any]] = {}

    def call(self, name: str, **args: Any) -> dict[str, Any]:
        self.calls.append(name)
        runs = list(self.receipts.values())
        if name == "t3_thread_read":
            end = args.get("beforePosition", len(self.items))
            start = max(0, end - args["limit"])
            active = next((r["runId"] for r in runs if r["status"] in ("running", "waiting")), None)
            # T3 v0.1.18 says "waiting" for a run with a request, and for a turn that left a background command.
            status = "waiting" if self.background or any(r["status"] == "waiting" for r in runs) else "idle"
            return {
                "thread": {"threadId": self.thread, "archived": self.archived, "settled": self.settled, "activeRunId": active,
                           "status": status, "pendingRequestCount": int(self.question)},
                "items": self.items[start:end], "recentRuns": runs[-50:] if args["runLimit"] else [],
                **({"earlierPosition": start} if start else {}),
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
            "runId": f"run:scratch:ordinal:{len(runs)}", "ordinal": len(runs), "text": args["message"], "status": "queued" if self.question else "running",
        }
        if not self.question:
            self.items.append({**receipt, "type": "user_message", "visibility": "local",
                               "sourceThreadId": self.thread, "createdBy": "agent", "creationSource": "mcp"})
        if self.lose_reply:
            self.lose_reply = False
            raise ConnectionResetError
        return receipt

    def turn(self, by: str, status: str = "completed") -> str:
        """A turn that the waker did not ask for."""
        ordinal = len(self.receipts)
        run = f"run:scratch:ordinal:{ordinal}"
        self.receipts[run] = {"runId": run, "ordinal": ordinal, "status": status}
        self.items.append({"type": "user_message", "visibility": "local", "sourceThreadId": self.thread, "text": "hello",
                           "createdBy": by, "creationSource": "web", "messageId": run, "runId": run})
        return run

    def finish(self, status: str = "completed") -> None:
        next(reversed(self.receipts.values()))["status"] = status


@pytest.fixture
def seat(request: pytest.FixtureRequest) -> tuple[t3_waker.Waker, Server]:
    plane, _, _ = request.getfixturevalue("isolated_env")
    # Fleet knows the mailbox of a seat by the folder that its launcher made.
    state = plane.parent / "state"
    (state / "t3-seat-491").mkdir(parents=True)
    request.getfixturevalue("monkeypatch").setattr(seat_parent, "default_database_path", lambda: state / "store.db")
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


def test_a_background_command_after_the_turn_does_not_hold_the_mail(seat):
    """T3 then says "waiting" without an active run. The letter waited as long as the command ran."""
    waker, server = seat
    server.turn("user")
    server.background = True
    did = mail(waker)
    waker.tick(timeout=0)
    assert [item["text"] for item in server.items][1:] == [f"You have mail {did}"]


@pytest.mark.parametrize("request_count", [0, 1])
def test_an_open_question_or_permission_holds_the_mail(seat, request_count):
    """T3 says "waiting" here too, but names the run or counts the request. A wake would disturb the owner's answer."""
    waker, server = seat
    server.turn("user", "completed" if request_count else "waiting")
    server.question, server.background = bool(request_count), True
    mail(waker)
    assert waker.tick(timeout=0) == "busy"
    assert len(server.items) == 1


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
        server.finish("cancelled")  # what T3 v0.1.18 makes of a turn that was running when it crashed
        replace(waker).tick(timeout=0)
        assert len(server.items) == 2
        recovered = db.claim_next_delivery("driver", "successor")
        assert recovered.fence_token > lease.fence_token
        second = db.publish_message(sender="driver", recipients=["worker"], body="applied", idempotency_key=did)
        assert second.delivery_ids == first.delivery_ids
        db.acknowledge_delivery(did, worker_id="successor", fence_token=recovered.fence_token)
    server.finish()
    assert replace(waker).tick(timeout=0) == "timeout"


def alerts(waker: t3_waker.Waker) -> list[str]:
    with AuthorityService(root=waker.root) as db:
        leases = db.claim_deliveries("claude-cto", "observer", lease_seconds=300, max_attempts=3)
        return [db.read_message_body(lease.delivery.message_id) for lease in leases]


@pytest.mark.parametrize("way", ["person", "release"])
def test_owner_stop_keeps_mail_waiting_until_a_person_or_the_cto_lifts_it(seat, way):
    """A wake after Stop would start the very work that the owner has just stopped."""
    waker, server = seat
    server.turn("user")
    stop = server.turn("user", "interrupted")
    did = mail(waker)
    for _ in range(3):
        assert replace(waker).tick(timeout=0) == "stopped"
    server.turn("agent")  # a word from another agent is not a word from the owner
    assert replace(waker).tick(timeout=0) == "stopped"
    assert "t3_thread_send" not in server.calls
    (report,) = alerts(waker)
    assert "driver" in report and stop in report
    if way == "person":
        server.turn("user")
    else:
        replace(waker).release(stop)
    assert replace(waker).tick(timeout=0) == "sent"
    assert [item["text"] for item in server.items][-1] == f"You have mail {did}"
    server.finish()
    server.turn("user", "interrupted")
    assert replace(waker).tick(timeout=0) == "stopped"


class Owner:
    """The owner's e-mail and a clock. Each tick is a new waker process, four seconds after the last."""

    def __init__(self, seat, recipient: str) -> None:
        waker, self.server = seat
        waker.holder.write_text(f"{recipient} scratch")
        self.time, self.answers, self.mails = 1e9, ["sent"], []
        self.waker = replace(waker, recipient=recipient, mail=self.mail, now=lambda: self.time)

    def mail(self, subject: str, body: str, key: str) -> str:
        assert _clean_email(subject, body), "the owner's mail refuses these words, and nobody would hear"
        self.mails.append((self.time, body))
        return self.answers.pop(0)

    def run(self, seconds: int) -> set[str]:
        results = set()
        for _ in range(seconds // 4):
            results.add(replace(self.waker).tick(timeout=0))
            self.time += 4
        return results


def letter(recipient: str, waker: t3_waker.Waker) -> None:
    _publish(waker.root, sender="worker", recipient=recipient, body="private payload")


def test_the_owner_hears_once_that_the_cto_is_stopped_and_has_mail(seat, capsys):
    """The notice went to claude-cto only, and that is the seat that stands still. There it was one more waiting letter."""
    owner = Owner(seat, "claude-cto")
    stop = owner.server.turn("user", "interrupted")
    start = owner.time
    assert owner.run(60) <= {"timeout"} and not owner.mails  # a Stop without mail is no news
    letter("claude-cto", owner.waker)
    assert owner.run(400) == {"stopped"}
    letter("claude-cto", owner.waker)
    assert owner.run(400) == {"stopped"}
    ((at, body),) = owner.mails
    assert 60 <= at - start - 60 < 300
    assert "write in that conversation" in body and "private payload" not in body
    assert set(alerts(owner.waker)) == {"private payload"}
    assert f"--release {stop}" in capsys.readouterr().err  # no letter of this seat names the run


def test_an_owner_who_writes_on_after_the_stop_gets_no_mail(seat):
    owner = Owner(seat, "claude-cto")
    owner.server.turn("user", "interrupted")
    letter("claude-cto", owner.waker)
    assert owner.run(40) == {"stopped"}
    owner.server.turn("user")
    assert "sent" in owner.run(300)
    assert not owner.mails


@pytest.mark.parametrize("deaths", [1, 2])
@pytest.mark.parametrize("accepted", [False, True])
def test_a_waker_that_dies_while_it_sends_tries_once_more(seat, monkeypatch, accepted, deaths):
    """After such an end nobody knows whether the mail went out. Two are better than none, and a third never goes out."""
    owner = Owner(seat, "claude-cto")
    owner.answers = ["sent"] * 3
    owner.server.turn("user", "interrupted")
    letter("claude-cto", owner.waker)
    write, lost, before = t3_waker.atomic_write_json, [], 0

    def dies(*args):
        lost.append(args)
        raise KeyboardInterrupt

    def dies_after(path, record):
        if len(owner.mails) > before:
            raise KeyboardInterrupt
        write(path, record)

    for _ in range(deaths):
        before = len(owner.mails)
        with monkeypatch.context() as patch:
            if accepted:
                patch.setattr(t3_waker, "atomic_write_json", dies_after)
            else:
                patch.setattr(owner, "waker", replace(owner.waker, mail=dies))
            with pytest.raises(KeyboardInterrupt):
                owner.run(100)
    assert owner.run(200) == {"stopped"}
    assert len(owner.mails) + len(lost) == 2


@pytest.mark.parametrize(
    ("answers", "gaps"),
    [(["failed", "failed", "sent"], [60, 60]), (["unconfirmed"], [])],
)
def test_only_a_mail_that_surely_failed_is_sent_again(seat, answers, gaps):
    owner = Owner(seat, "claude-cto")
    owner.server.turn("user", "interrupted")
    letter("claude-cto", owner.waker)
    owner.answers = list(answers)
    owner.run(300)
    times = [at for at, _ in owner.mails]
    assert [later - earlier for earlier, later in pairwise(times)] == gaps


def test_the_owner_hears_at_once_that_the_cto_cannot_be_woken(seat):
    """The waker ends with this fault, so a minute of patience would lose the mail."""
    owner = Owner(seat, "claude-cto")
    owner.server.archived = True
    letter("claude-cto", owner.waker)
    assert owner.run(40) == {"fault"}
    assert len(owner.mails) == 1
    assert set(alerts(owner.waker)) == {"private payload"}


def test_no_other_seat_writes_to_the_owner(seat):
    """Their notices go to claude-cto as before."""
    owner = Owner(seat, "driver")
    owner.server.turn("user", "interrupted")
    letter("driver", owner.waker)
    assert owner.run(400) == {"stopped"}
    owner.server.turn("user")
    owner.server.archived = True
    assert owner.run(8) == {"fault"}
    assert not owner.mails
    assert len(alerts(owner.waker)) == 2


def terminal(owner: Owner, tmp_path, stream: str) -> SessionStreamStore:
    """A coordinator in the terminal claims ``stream`` for a quarter of an hour, in the store that the waker reads."""
    streams = SessionStreamStore(SessionStreamDatabase(tmp_path / "store.db"))
    streams.claim_remote_session(
        stream_id=stream, holder=LeaseHolder("claude", "tmux", "driver", process_id=1), lineage_id="driver",
        ttl_seconds=900, session_id="tmux", lease_id="tmux", now=datetime.fromtimestamp(owner.time, UTC),
    )  # fmt: skip
    handover = t3_handover.Handover(streams.database.path, lambda _: 0, lambda: owner.time)
    owner.waker = replace(owner.waker, handover=handover)
    return streams


@pytest.mark.parametrize(("recipient", "stream"), [("claude-cto", "epic:10453"), ("seat-491", "epic:491")])
def test_nothing_is_written_while_the_terminal_holds_the_seat(seat, tmp_path, recipient, stream):
    """The terminal's coordinator reads the mail itself. A line here starts a turn that the launcher refuses.

    It refuses also when the claim has run out. Then somebody hears once that the seat is blocked.
    """
    owner = Owner(seat, recipient)
    streams = terminal(owner, tmp_path, stream)
    letter(recipient, owner.waker)
    told = (lambda: len(owner.mails)) if recipient == "claude-cto" else (lambda: len(alerts(owner.waker)))
    assert owner.run(880) == {"held"}
    assert told() == 0
    assert owner.run(200) == {"held"}
    assert told() == 1
    assert not owner.server.calls
    streams.force_release_remote_session(
        stream_id=stream, actor_agent="operator", actor_host_id="local", reason="test",
        now=datetime.fromtimestamp(owner.time, UTC),
    )  # fmt: skip
    assert "sent" in owner.run(8)


def test_the_terminal_on_another_stream_of_the_cto_holds_no_mail(seat, tmp_path):
    """Eight streams share the mailbox claude-cto. Only the CTO's own seat stands in this conversation."""
    owner = Owner(seat, "claude-cto")
    terminal(owner, tmp_path, "epic:12239")
    letter("claude-cto", owner.waker)
    assert "sent" in owner.run(8)


def test_a_claim_taken_while_the_waker_reads_the_conversation_is_seen(seat, tmp_path, monkeypatch):
    """The first look finds the seat free. The terminal takes it before the line is written."""
    owner = Owner(seat, "seat-491")
    letter("seat-491", owner.waker)
    call = owner.server.call

    def claimed_meanwhile(name, **args):
        if name == "t3_thread_read":
            terminal(owner, tmp_path, "epic:491")
        return call(name, **args)

    handover = t3_handover.Handover(tmp_path / "store.db", lambda _: 0, lambda: owner.time)
    owner.waker = replace(owner.waker, handover=handover)
    monkeypatch.setattr(owner.server, "call", claimed_meanwhile)
    assert owner.waker.tick(timeout=0) == "held"
    assert owner.server.calls == ["t3_thread_read"]


@pytest.mark.parametrize(("by", "result"), [("user", "sent"), ("agent", "stopped")])
def test_a_stop_far_back_in_a_long_conversation_is_judged_by_who_wrote_since(seat, by, result):
    """The first page shows the last hundred items only, and the answer to the Stop can be older."""
    waker, server = seat
    server.turn("user", "interrupted")
    server.turn(by)
    for _ in range(3):
        run = server.turn("agent")
        server.items += [{"type": "assistant_message", "runId": run, "createdBy": "agent"}] * 90
    mail(waker)
    assert waker.tick(timeout=0) == result
    calls = server.calls.count("t3_thread_read")
    assert calls == 3
    server.finish()
    assert replace(waker).tick(timeout=0) == result
    # What was found is kept, so a waiting mail does not read the conversation back every time.
    assert server.calls.count("t3_thread_read") - calls == (1 if by == "user" else 3)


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
