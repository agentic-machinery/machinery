"""The hand-over of a T3 Code seat to a fresh session. Only T3 Code and Claude are stand-ins."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from lu_machinery.fleet_comms import t3_waker
from lu_machinery.fleet_comms.authority import AuthorityService
from lu_machinery.session_streams import SessionState, SessionStreamDatabase, SessionStreamStore, t3_handover
from lu_machinery.session_streams.t3_code import Seat, T3Code, environment
from tests.fleet_comms.conftest import placeholder_seats_registered as placeholder_seats_registered
from tests.fleet_comms.test_seat_wait import FakeClock, _publish, _write_task
from tests.fleet_comms.test_seat_wait import isolated_env as isolated_env
from tests.fleet_comms.test_t3_waker import Server
from tests.session_streams.test_t3_code import STREAM, THREAD, Native

pytestmark = pytest.mark.usefixtures("placeholder_seats_registered")
HALF_HOUR = 1800
FIXED_NOW = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)


class Killed(BaseException):
    """The program is gone at this point. Nothing in it can catch that."""


class T3(Server):
    thread = THREAD

    def __init__(self, world: World) -> None:
        super().__init__()
        self.world = world

    def call(self, name: str, **args: Any) -> dict[str, Any]:
        if name in ("t3_thread_send", "t3_queue"):
            return self.world.durable(lambda: super(T3, self).call(name, **args))
        return super().call(name, **args)

    @property
    def first_messages(self) -> list[dict[str, Any]]:
        return [run for key, run in self.receipts.items() if key.startswith("handover-")]


class World:
    """One seat with its store, mailbox, conversation and clock. Every tick is a new waker process."""

    def __init__(self, plane: Path, tasks: Path, folder: Path) -> None:
        self.plane, self.tasks, self.note = plane, tasks, folder / "note.md"
        self.database = folder / "store.db"
        SessionStreamDatabase(self.database).connect().close()
        self.native = Native()
        self.native.now = FIXED_NOW
        self.gate = Seat(
            SessionStreamStore(SessionStreamDatabase(self.database)), STREAM,
            T3Code(self.native.read, lambda: self.native.now), lambda *_: None,
        )  # fmt: skip
        self.t3 = T3(self)
        (folder / "holder").write_text(f"driver {THREAD}")
        self.holder = folder / "holder"
        self.counts: dict[str, int | None] = {}
        self.steps, self.kill = 0, (0, "")
        self.t3.turn("user", "running")
        self.native.turn(THREAD)
        self.lease = self.gate.start(THREAD, str(uuid4()))

    @property
    def time(self) -> float:
        return self.native.now.timestamp()

    def durable(self, action: Any) -> Any:
        self.steps += 1
        if self.kill == (self.steps, "before"):
            raise Killed
        result = action()
        if self.kill == (self.steps, "after"):
            raise Killed
        return result

    def later(self, seconds: float) -> None:
        self.native.now += timedelta(seconds=seconds)

    def tick(self, **wait: Any) -> str:
        handover = t3_handover.Handover(self.database, lambda session: self.counts.get(session, 0), lambda: self.time)
        waker = t3_waker.Waker(self.plane, "driver", self.holder, self.t3, handover)
        try:
            return waker.tick(**{"timeout": 0, "tasks_dir": self.tasks, "watch_initiator": "driver", **wait})
        except Killed:
            return "killed"

    def ticks(self, number: int = 4) -> str:
        return [self.tick() for _ in range(number)][-1]

    def full(self, count: int = 4) -> None:
        self.counts[self.lease.holder.instance_id] = count

    def ready(self) -> None:
        self.note.write_text("Open work: count the lamps in room 12.")
        os.utime(self.note, (self.time, self.time))
        t3_handover.ready(STREAM, self.lease.holder.instance_id, self.database, self.note, self.time)

    def end_turn(self) -> None:
        self.t3.finish()
        self.native.rows[THREAD].update(status="completed", activeRunId=None)

    def claude_starts(self) -> None:
        """What the launcher does when T3 Code begins the fresh session."""
        self.gate.drained(self.lease)
        self.native.turn(THREAD, self.lease.generation + 1)
        self.lease = self.gate.start(THREAD, str(uuid4()))

    def mail(self) -> str:
        return str(_publish(self.plane, sender="worker", recipient="driver", body="private payload").delivery_ids[0])

    def take(self, recipient: str) -> list[dict[str, Any] | str]:
        with AuthorityService(root=self.plane) as db:
            leases = db.claim_deliveries(recipient, "reader", lease_seconds=300, max_attempts=3)
            bodies = [db.read_message_body(lease.delivery.message_id) for lease in leases]
            for lease in leases:
                db.acknowledge_delivery(
                    lease.delivery.delivery_id, worker_id="reader", fence_token=lease.fence_token
                )
        return [json.loads(body) if body.startswith("{") else body for body in bodies]

    def wakes(self) -> list[str]:
        return [item["text"] for item in self.t3.items if item["text"].startswith("You have mail")]


@pytest.fixture
def world(isolated_env, tmp_path, monkeypatch) -> World:
    plane, tasks, _ = isolated_env
    made = World(plane, tasks, tmp_path)
    write, publish = t3_handover._write, AuthorityService.publish_message
    monkeypatch.setattr(t3_handover, "_write", lambda *args: made.durable(lambda: write(*args)))

    def counted(self: AuthorityService, **message: Any) -> Any:
        ours = message["sender"] == t3_handover.NOTIFICATION_SENDER
        return made.durable(lambda: publish(self, **message)) if ours else publish(self, **message)

    monkeypatch.setattr(AuthorityService, "publish_message", counted)
    return made


def test_from_the_fourth_compaction_to_the_fresh_session(world):
    """Fails for a wrong limit, a send into a running turn, mail before the first turn and a lost worker report."""
    world.full(3)
    world.ticks()
    assert world.take("driver") == []
    world.full(4)
    world.ticks()
    (request,) = world.take("driver")
    assert (request["action"], request["compaction_count"], request["stream"]) == ("handoff", 4, STREAM)
    assert f"--database {world.database}" in request["instruction"]
    before = world.lease

    world.ready()
    assert world.ticks() == "handover"
    assert world.t3.first_messages == []  # its turn still runs
    world.end_turn()
    world.ticks()
    (first,) = world.t3.first_messages
    assert str(world.note) in first["text"]

    did = world.mail()
    _write_task(world.tasks, "worker-1", initiator="driver", status="done")
    world.ticks()
    world.claude_starts()
    assert world.ticks() == "handover"
    assert world.wakes() == []  # the first turn of the fresh session comes before its mail
    world.end_turn()
    world.tick()
    assert world.wakes() == [f"You have mail {did}"]
    world.take("driver")
    world.end_turn()
    world.ticks()
    assert any(isinstance(body, dict) and "worker-1" in json.dumps(body) for body in world.take("driver"))

    projection = world.gate.store.lease_projection(STREAM)
    assert projection == (world.lease, "active")
    assert (world.lease.stream_id, world.lease.generation) == (before.stream_id, before.generation + 1)
    assert world.gate.store.session_state(STREAM, before.session_id) is SessionState.CLOSED
    assert len(world.t3.first_messages) == 1
    assert world.take("claude-cto") == []


def test_the_first_message_asks_t3_for_a_fresh_context(world, monkeypatch):
    """Without it T3 Code would go on with the full session."""
    seen = []
    call = world.t3.call
    monkeypatch.setattr(world.t3, "call", lambda name, **args: seen.append((name, args)) or call(name, **args))
    world.full()
    world.tick()
    world.ready()
    world.end_turn()
    world.tick()
    (args,) = [args for name, args in seen if name == "t3_thread_send" and "You have mail" not in args["message"]]
    assert args["freshContext"] is True


def whole_handover(world: World) -> None:
    """Every part goes on until its effect is visible, however often the program is killed."""

    def until(done: Any) -> None:
        for _ in range(12):
            if done():
                return
            world.tick()
        pytest.fail("the hand-over did not go on")

    world.full()
    until(lambda: (r := record(world)) and r["told"] == 1)
    while record(world)["note"] == "":
        try:
            world.ready()
        except Killed:
            continue
    world.end_turn()
    world.mail()
    until(lambda: world.t3.first_messages)
    world.claude_starts()
    world.tick()
    world.end_turn()
    until(lambda: record(world)["sent"] == t3_handover.DONE)


def record(world: World) -> dict[str, Any]:
    path = world.database.parent / "t3-seat-491" / "handover.json"
    return json.loads(path.read_text()) if path.exists() else {}


STEPS = 8  # ask, request, asked, ready, sending, send, sent, done


def test_the_steps_of_a_hand_over_are_all_stopped_below(world):
    """If a step is added, the matrix below must grow with it."""
    whole_handover(world)
    assert world.steps - len(world.wakes()) == STEPS


@pytest.mark.parametrize("moment", ["before", "after"])
@pytest.mark.parametrize("step", range(1, STEPS + 1))
def test_a_stop_between_any_two_steps_loses_and_doubles_nothing(world, step, moment):
    world.kill = (step, moment)
    whole_handover(world)
    assert world.steps >= step
    world.ticks()
    assert len(world.t3.first_messages) == 1
    assert len(world.wakes()) == 1
    order = [item["text"][:13] for item in world.t3.items if item["createdBy"] == "agent"]
    assert order == ["You are the c", "You have mail"]
    requests = [body for body in world.take("driver") if isinstance(body, dict)]
    assert len(requests) == 1
    assert world.gate.store.lease_projection(STREAM) == (world.lease, "active")
    assert world.lease.generation == 2
    assert world.take("claude-cto") == []


def test_a_lost_reply_does_not_send_the_first_message_twice(world):
    world.full()
    world.tick()
    world.ready()
    world.end_turn()
    world.t3.lose_reply = True
    with pytest.raises(ConnectionResetError):
        world.tick()
    world.ticks()
    assert len(world.t3.first_messages) == 1


def in_the_seat(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """The variables that the launcher really gives to Claude."""
    for name, value in environment(world.lease).items():
        monkeypatch.setenv(name, value)


def test_ready_from_inside_the_seat_is_accepted(world, monkeypatch, capsys):
    """Fails when the command looks for its seat in variables that the launcher does not set."""
    world.full()
    world.tick()
    world.note.write_text("Open work")
    os.utime(world.note, (world.time, world.time))
    in_the_seat(world, monkeypatch)
    assert t3_handover.main(["ready", "--database", str(world.database), str(world.note)]) == 0
    assert record(world)["note"] == str(world.note)
    assert "End your turn now" in capsys.readouterr().out


@pytest.mark.parametrize("fault", ["missing", "empty", "older", "relative", "unasked", "under way"])
def test_ready_is_refused_with_one_sentence(world, monkeypatch, capsys, fault):
    if fault != "unasked":
        world.full()
        world.tick()
    note = world.note
    if fault != "missing":
        note.write_text(" \n" if fault == "empty" else "Open work")
    if fault == "older":
        os.utime(note, (world.time - 1, world.time - 1))
    elif fault != "missing":
        os.utime(note, (world.time, world.time))
    if fault == "relative":
        monkeypatch.chdir(note.parent)
        note = Path(note.name)
    if fault == "under way":
        world.ready()
        world.end_turn()
        world.tick()
    in_the_seat(world, monkeypatch)
    before = record(world)
    assert t3_handover.main(["ready", "--database", str(world.database), str(note)]) == 2
    said = capsys.readouterr().err.strip()
    reason = {"relative": "absolute", "unasked": "Nobody has asked", "older": "older than the request"}
    assert reason.get(fault, fault) in said and said.count(".") == 1
    assert record(world) == before


def test_a_seat_without_an_answer_is_asked_twice_then_reported_once_and_left_alone(world):
    world.full()
    world.ticks()
    world.later(HALF_HOUR - 1)
    world.ticks()
    assert [body["reminder"] for body in world.take("driver")] == [False]
    world.later(1)
    world.ticks()
    (second,) = world.take("driver")
    assert second["reminder"] and "also if it refused before" in second["instruction"]
    assert world.take("claude-cto") == []
    for _ in range(5):
        world.later(HALF_HOUR)
        world.ticks()
    (report,) = world.take("claude-cto")
    assert "driver" in report
    assert world.take("driver") == [] and world.t3.first_messages == []
    world.end_turn()
    did = world.mail()
    world.tick()
    assert world.wakes() == [f"You have mail {did}"]


def ready_and_idle(world: World) -> None:
    world.full()
    world.tick()
    world.take("driver")
    world.ready()
    world.end_turn()


@pytest.mark.parametrize("ending", ["failed", "cancelled"])
def test_a_first_message_that_starts_nobody_is_reported_and_mail_waits_for_a_fresh_session(world, ending):
    ready_and_idle(world)
    world.tick()
    world.t3.finish(ending)
    world.mail()
    world.ticks()
    world.later(2 * HALF_HOUR)
    world.ticks()
    (report,) = world.take("claude-cto")
    assert ending in report and str(world.note) in report
    assert world.wakes() == [] and len(world.t3.first_messages) == 1
    world.t3.turn("agent", "running")  # somebody sends the note by hand
    world.claude_starts()
    world.end_turn()
    world.ticks(2)
    assert len(world.wakes()) == 1


def test_a_fresh_session_whose_first_turn_failed_is_reported_and_gets_its_mail(world):
    ready_and_idle(world)
    world.tick()
    world.claude_starts()
    world.t3.finish("failed")
    world.mail()
    world.ticks()
    (report,) = world.take("claude-cto")
    assert str(world.note) in report
    assert len(world.wakes()) == 1


def test_a_note_that_vanished_after_ready_stops_the_hand_over_and_is_reported(world):
    ready_and_idle(world)
    world.note.unlink()
    world.ticks()
    assert world.t3.first_messages == [] and world.take("claude-cto") == []
    world.later(HALF_HOUR)
    world.ticks()
    (report,) = world.take("claude-cto")
    assert "is missing" in report
    world.note.write_text("Open work")
    os.utime(world.note, (world.time, world.time))
    world.ticks()
    assert len(world.t3.first_messages) == 1


def test_the_owners_stop_holds_the_first_message_until_it_is_lifted(world):
    world.full()
    world.tick()
    world.ready()
    world.t3.finish("interrupted")
    assert world.ticks() == "stopped"
    assert world.t3.first_messages == []
    world.t3.turn("user")
    world.ticks()
    assert len(world.t3.first_messages) == 1


def test_an_open_question_is_never_answered_by_the_first_message(world):
    ready_and_idle(world)
    world.t3.question = True
    world.ticks()
    assert world.t3.receipts and world.t3.first_messages == []


def test_mail_does_not_wake_the_old_session_when_ready_came_during_the_wait_for_mail(world):
    """The waker looks at the hand-over, then waits seconds for mail. Both can arrive in that time."""
    world.full()
    world.tick()
    world.take("driver")
    clock = FakeClock()

    def sleep(seconds: float) -> None:
        if not record(world)["note"]:
            world.ready()
            world.end_turn()
            world.mail()
        clock.sleep(seconds)

    assert world.tick(timeout=4, clock=clock.monotonic, sleep_fn=sleep, utc_now=clock.utc_now) == "handover"
    assert world.wakes() == [] and len(world.t3.first_messages) == 1


def test_our_own_waiting_wake_gives_way_to_the_first_message(world):
    """Otherwise the old session would take the mail after it has written its note."""
    world.full()
    world.tick()
    world.take("driver")
    did = world.mail()
    world.end_turn()
    world.t3.race = True
    world.tick()
    world.t3.question = world.t3.race = False  # a restart of T3 Code leaves the wake in a paused queue
    assert [run["status"] for run in world.t3.receipts.values()] == ["completed", "queued"]
    world.ready()
    with pytest.raises(ConnectionResetError):
        world.tick()
    world.ticks()
    (first,) = world.t3.first_messages
    assert first["status"] == "running"
    world.claude_starts()
    world.end_turn()
    world.ticks(2)
    assert world.wakes() == [f"You have mail {did}"]


def test_somebody_elses_fresh_session_is_not_replaced(world):
    """The program died before the send, and a person began a fresh session by hand."""
    ready_and_idle(world)
    world.kill = (world.steps + 2, "before")
    assert world.tick() == "killed" and record(world)["sent"] == t3_handover.SENDING
    world.t3.turn("agent", "running")
    world.claude_starts()
    world.ticks()
    assert world.t3.first_messages == []
    (report,) = world.take("claude-cto")
    assert str(world.note) in report


def test_a_report_that_went_out_before_a_stop_is_not_sent_again_in_other_words(world):
    """Fleet refuses other words under a used key. That must not hold up the hand-over for good."""
    ready_and_idle(world)
    world.t3.question = True
    world.later(HALF_HOUR)
    world.kill = (world.steps + 1, "after")
    assert world.tick() == "killed"
    world.t3.question = False
    world.note.unlink()
    assert world.tick() == "handover"
    assert record(world)["reported"] is True
    (report,) = world.take("claude-cto")
    assert "question" in report


@pytest.mark.parametrize("damage", ["{", "[]", '{"session": "x"}', '"told": "1"', '"last": null'])
def test_a_damaged_record_holds_the_mail_and_is_reported_once(world, damage):
    """It may hide a first message that is on its way."""
    ready_and_idle(world)
    if damage.startswith('"'):  # the right fields, one with a wrong kind of value
        damage = json.dumps(record(world) | json.loads("{" + damage + "}"))
    (world.database.parent / "t3-seat-491" / "handover.json").write_text(damage)
    world.mail()
    assert world.ticks() == "handover"
    assert world.wakes() == [] and world.t3.first_messages == []
    (report,) = world.take("claude-cto")
    assert "handover.json" in report


def test_a_seat_that_nobody_can_count_is_reported_once(world):
    """A long session takes a second to read, so one look a minute is enough."""
    looks = []
    handover = t3_handover.Handover(world.database, looks.append, lambda: world.time)
    waker = t3_waker.Waker(world.plane, "driver", world.holder, world.t3, handover)
    for _ in range(16):
        waker.tick(timeout=0)
        world.later(30)
    assert len(looks) == 8
    (report,) = world.take("claude-cto")
    assert "cannot be read" in report


def boundary(session: str, **more: Any) -> str:
    return json.dumps({"type": "system", "subtype": "compact_boundary", "sessionId": session, **more}) + "\n"


def test_the_waker_program_counts_claudes_own_record_and_asks(world, monkeypatch, tmp_path):
    """Fails for a missing record counted as zero, for compactions of others counted, and for a waker that never asks."""
    session = world.lease.holder.instance_id
    monkeypatch.setenv("HOME", str(tmp_path))
    assert t3_handover.compactions(session) is None
    folder = tmp_path / ".claude" / "projects" / "-srv-seat"
    folder.mkdir(parents=True)
    path = folder / f"{session}.jsonl"
    path.write_text(boundary(session) * 3 + boundary(session, isSidechain=True) + boundary(str(uuid4())))
    assert t3_handover.compactions(session) == 3
    path.write_text(boundary(session) * 4)
    token = tmp_path / "token"
    token.write_text("none")
    argv = ["--recipient", "driver", "--thread", THREAD, "--holder", str(world.holder), "--port", "9", "--once"]
    argv += ["--token-file", str(token), "--root", str(world.plane), "--database", str(world.database)]
    t3_waker.main(argv)
    (request,) = world.take("driver")
    assert request["session"] == session
