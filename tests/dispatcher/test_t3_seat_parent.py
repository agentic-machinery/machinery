"""A T3 Code seat as the parent of its workers (#4063). docs/runbooks/t3-code-seats.md has the table of its rights.

The dispatcher runs as real processes on a scratch store with stand-in workers. Only the kernel's answer, in which
service the caller stands, is replaced there. ``test_the_kernel_names_the_seat`` covers how that answer is read.
"""

from __future__ import annotations

import json
import os
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest

from lu_machinery.dispatcher import cli, host_admission, item_owner, queue, seat_parent, store, task_inputs, worker
from lu_machinery.fleet_comms import authority, seat_wait
from lu_machinery.orchestration import dead_worker_state
from lu_machinery.session_streams import LeaseHolder, SessionStreamDatabase, SessionStreamStore, db
from lu_machinery.session_streams.t3_code import Seat, T3Code, environment
from tests.dispatcher.test_queued_start import host as host
from tests.dispatcher.test_task_inputs import _write_task
from tests.helpers.product_tree import configured_roots as configured_roots
from tests.session_streams.test_t3_code import Native
from tests.wait_helpers import wait_until

pytestmark = pytest.mark.usefixtures("configured_roots")
STREAM, OTHER = "epic:491", "epic:492"
CALLER = (
    "LEARN_UKRAINIAN_DISPATCH_TASK_ID",
    "LU_WRITE_BOUNDARY_BROKER",
    "LU_PLACED_LAUNCH",
    "LU_AGY_REVIEW_BROKER",
    "LU_INBOX_WORKER",
    "TRACEPARENT",
    "SESSION_SEAT",
    "SESSION_EPIC",
)


class Streams:
    """The lease store of one scratch host, with seats and turns taking a stream from each other."""

    def __init__(self, database: Path) -> None:
        database.parent.mkdir(parents=True, exist_ok=True)
        self.store = SessionStreamStore(SessionStreamDatabase(database))
        self.store.database.connect().close()
        self.folder, self.native, self.threads = database.parent, Native(), {}

    def seat(self, stream: str = STREAM) -> dict[str, str]:
        """A fresh session of the stream's seat takes or continues its claim. Returns the environment of its Claude."""
        self.native.now = datetime.now(UTC)
        thread = self.threads.setdefault(stream, f"mcp:{uuid4()}")
        ordinal = (
            int(self.native.rows[thread]["latestRunId"].rsplit(":", 1)[1]) + 1 if thread in self.native.rows else 1
        )
        self.native.turn(thread, ordinal)
        seat = self._seat(stream)
        if (held := self.store.lease_projection(stream)) and held[1] == "active":
            seat.drained(held[0])
        (self.folder / f"t3-seat-{stream[5:]}").mkdir(exist_ok=True)
        return {**environment(seat.start(thread, str(uuid4()))), "TEST_SEAT_SERVICE": stream[5:]}

    def _seat(self, stream: str) -> Seat:
        return Seat(self.store, stream, T3Code(self.native.read, lambda: datetime.now(UTC)), lambda *_: None)

    def end(self, stream: str = STREAM) -> None:
        seat = self._seat(stream)
        seat.drained(self.store.lease_projection(stream)[0])
        seat.release()

    def turn(self, task_id: str, nonce: str, stream: str = STREAM) -> dict:
        """A dispatched turn claims the stream. Returns the fields that its record keeps."""
        holder = LeaseHolder("claude", "dispatch-turn", nonce, task_id=task_id, process_id=os.getpid())
        lease, _ = self.store.claim_remote_session(
            stream_id=stream,
            holder=holder,
            lineage_id=task_id,
            ttl_seconds=900,
            session_id=f"session-{task_id}",
            lease_id=f"lease-{task_id}",
        )
        envelope = {
            "stream_id": stream,
            "session_id": lease.session_id,
            "lease_id": lease.lease_id,
            "generation": lease.generation,
            "fencing_token": lease.fencing_token,
            "expires_at": lease.expires_at,
            "ttl_seconds": lease.ttl_seconds,
            "holder": {
                "agent": "claude",
                "harness": "dispatch-turn",
                "instance_id": nonce,
                "task_id": task_id,
                "process_id": os.getpid(),
                "holder_kind": "process",
                "host_id": None,
            },
        }
        return {
            "orchestrator": {"stream": stream},
            "turn_lease": {"monitor": "http://127.0.0.1:8765", "lease": envelope},
        }

    def leave(self, stream: str = STREAM) -> None:
        self.store.force_release_remote_session(
            stream_id=stream, actor_agent="test", actor_host_id="test", reason="ended"
        )


@pytest.fixture
def streams(tmp_path, monkeypatch) -> Streams:
    """The same host seen from inside this process."""
    found = Streams(tmp_path / "state/streams.sqlite3")
    monkeypatch.setenv("LU_TASKS_DIR", str(tmp_path / "tasks"))
    monkeypatch.setenv("FLEET_COMMS_ROOT", str(tmp_path / "comms"))
    (tmp_path / "tasks").mkdir()
    for module in (db, seat_parent):
        monkeypatch.setattr(module, "default_database_path", lambda: found.store.database.path)
    monkeypatch.setattr(seat_parent, "_service", lambda **_: os.environ.get("TEST_SEAT_SERVICE"))
    for name in CALLER:
        monkeypatch.delenv(name, raising=False)
    return found


def become(monkeypatch, env: dict[str, str]) -> None:
    for name in [key for key in os.environ if key.startswith(("SESSION_STREAM_", "TEST_SEAT")) or key in CALLER]:
        monkeypatch.delenv(name)
    for name, value in env.items():
        monkeypatch.setenv(name, value)


def child(tasks: Path, name: str, number: int, *, parent: dict, **fields) -> dict:
    """One run ordered by the seat or turn whose parent fields are given."""
    nonce = f"{number:032x}"
    _write_task(tasks, name, run_nonce=nonce, extra=parent, **fields)
    return store.read(name, nonce)


def ordered_by(env: dict[str, str]) -> dict:
    session, generation = env["SESSION_STREAM_SESSION_ID"], int(env["SESSION_STREAM_GENERATION"])
    return seat_parent.Seat(env["SESSION_STREAM_ID"], "", session, generation).linkage()


def reply(run: dict) -> dict:
    return worker._own_child_reply(run, run["run_nonce"])


@pytest.fixture
def box(host):
    """The dispatcher as processes. The seat's store is the default one of that scratch host."""
    with (host.repo / "lu_machinery/dispatcher/seat_parent.py").open("a") as overlay:
        overlay.write('\n\ndef _service(**_):\n    return os.environ.get("TEST_SEAT_SERVICE")\n')
    # The queue's processes leave the seat's service, so they lose its name here as well.
    waiting = host.repo / "lu_machinery/dispatcher/queue.py"
    text = waiting.read_text()
    assert text.count('"NOTIFY_SOCKET", ') == 1
    waiting.write_text(text.replace('"NOTIFY_SOCKET", ', '"NOTIFY_SOCKET", "TEST_SEAT_SERVICE", '))
    host.tasks.mkdir(exist_ok=True)
    host.streams = Streams(host.repo / db.DEFAULT_RELATIVE_DATABASE)
    host.plain = {key: value for key, value in host.env.items() if key not in CALLER}
    # Earlier tests in this pytest worker can leave unrelated notices in the session mailbox.
    host.plain["FLEET_COMMS_ROOT"] = str(host.repo.parent / "comms")

    def enter(env: dict[str, str]) -> None:
        host.env.clear()
        host.env.update(host.plain, **env)

    def mail(name: str) -> list[str]:
        answer = subprocess.run(
            [
                host.python,
                "-I",
                "-m",
                "lu_machinery.fleet_comms",
                "deliveries",
                "receive-all",
                "--recipient",
                name,
                "--worker-id",
                name,
            ],
            cwd=host.repo,
            env=host.plain,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert answer.returncode == 0, answer.stderr
        return [row["body"] for row in json.loads(answer.stdout)["deliveries"]]

    host.enter, host.mail = enter, mail
    host.limit(4)
    return host


def test_a_seat_orders_reads_hands_on_and_hears_like_a_turn(box):
    """A seat's workers belong to claude-cto or to nobody, their text stays unread, or a stranger gets it."""
    box.enter(box.streams.seat())
    first = box.dispatch("echo", "--initiator", "claude-cto")  # as start-task.py calls it
    record = box.settle(first)
    assert (record["initiator"], record["deputy"], record["parent_stream"]) == ("seat-491", "seat-491", STREAM)
    assert "parent_task_id" not in record
    text = (box.tasks / f"{first[0]}.result").read_text()
    asked = ("wait", first[0], "--run-nonce", first[1], "--reply")
    assert json.loads(box.cli(*asked).stdout)["result"] == text and "literal final response" in text

    second = box.dispatch("blocked", "--mode", "workspace-write")
    wait_until(lambda: json.loads((box.tasks / f"{second[0]}.json").read_text())["status"] == "running")
    staging = ("stage-result", first[0], "--run-nonce", first[1], "--to", second[0])
    assert json.loads(box.cli(*staging).stdout)["status"] == "staged"
    assert (box.tasks / f"{second[0]}.inputs/{first[0]}.{first[1]}.result").read_text() == text

    # A write worker that delivers nothing ends badly, and only its seat hears of it.
    third = box.dispatch("echo", "--mode", "workspace-write")
    assert box.settle(third, expected=1)["owner"] == "seat-491"
    assert [third[0] in body for body in box.mail("seat-491")] == [True]
    assert box.mail("claude-cto") == []

    own = dict(box.env)
    another = box.streams.seat(OTHER)
    for env, why in (
        ({**own, "TEST_SEAT_SERVICE": "492"}, "seat_not_proved"),
        ({key: value for key, value in own.items() if key != "TEST_SEAT_SERVICE"}, "seat_not_proved"),
        ({key: value for key, value in own.items() if not key.startswith("SESSION_STREAM_")}, "seat_not_proved"),
        ({**own, CALLER[0]: second[0]}, "seat_not_proved"),
        (another, "caller_not_parent"),
        ({}, "caller_not_parent"),
    ):
        box.enter(env)
        # A plain caller gets the older answers.
        assert json.loads(box.cli(*asked).stdout)["result_unavailable"] == why
        refused = box.cli(*staging, "--initiator", "seat-491", expected=2).stderr
        assert ("seat_not_proved" if why == "seat_not_proved" else "caller_") in refused
    box.streams.end()
    box.enter(own)
    assert json.loads(box.cli(*asked).stdout)["result_unavailable"] == "seat_not_proved"
    assert (
        "seat_not_proved"
        in box.cli("dispatch", "--agent", "sol", "--model", "echo", "--prompt", "x", expected=2).stderr
    )
    box.enter({})
    box.cli("cancel", second[0], "--run-nonce", second[1])


def test_a_start_that_waited_keeps_its_seat(box):
    """A start that ran again after its seat had ended belongs to nobody, or gets the CTO's name from its command."""
    box.limit(0)
    box.enter(box.streams.seat())
    ordered = box.cli(
        "dispatch",
        "--agent",
        "sol",
        "--model",
        "echo",
        "--mode",
        "workspace-write",
        "--prompt",
        "x",
        "--initiator",
        "claude-cto",
    )
    assert "queued at position 1 (limit hit: write_workers)" in ordered.stderr
    task = ordered.stdout.split()
    box.streams.end()
    waiting = next((box.tasks / "admission-queue").glob("*.json")).name
    box.enter({queue.TICKET_ENV: f"{waiting}:{task[1]}"})
    stolen = ("dispatch", "--agent", "sol", "--model", "echo", "--prompt", "y")
    assert "seat_not_proved" in box.cli(*stolen, expected=2).stderr
    box.enter({})
    box.limit(2)
    record = box.settle(task, expected=1)
    assert (record["initiator"], record["parent_stream"], record["parent_seat"]["generation"]) == (
        "seat-491",
        STREAM,
        1,
    )
    assert record["owner"] == "claude-cto"  # nobody reads the mailbox of the ended seat
    wait_until(lambda: not list((box.tasks / "admission-queue").glob("*.json")))


def test_callers_without_a_seat_stay_as_they_were(box):
    """A plain dispatch gets a field, an initiator or an answer that it did not have before."""
    box.enter({})
    task = box.dispatch("echo", "--initiator", "claude-cto-1")
    record = box.settle(task)
    assert record["initiator"] == "claude-cto-1" and record["deputy"] == "claude-cto"
    assert not {"parent_stream", "parent_seat", "parent_task_id"} & record.keys()
    waited = json.loads(box.cli("wait", task[0], "--run-nonce", task[1], "--reply").stdout)
    assert waited["result_unavailable"] == "caller_not_parent"


def test_the_kernel_names_the_seat(tmp_path):
    """The seat's own service is overlooked, or another service with a similar name counts as one."""
    slice_ = "0::/user.slice/user@1000.service/lu.slice/"
    groups = {
        10: slice_ + "lu-t3-seats.slice/lu-t3-seat-491.service",
        11: slice_ + "lu-dispatch.slice/lu-worker-queue-first.scope",  # what the dispatcher makes for a start
        20: slice_ + "app.slice/x-lu-t3-seat-491.service",
        21: slice_ + "app.slice/lu-t3-seat-keeper@491.service",
        22: slice_ + "app.slice/lu-t3-seat-491.service.d.scope",
    }
    for pid, group in groups.items():
        (tmp_path / str(pid)).mkdir()
        (tmp_path / str(pid) / "cgroup").write_text(group + "\n")
        (tmp_path / str(pid) / "stat").write_text(f"{pid} (a) b) S {10 if pid == 11 else 1} 0 0")
    assert [seat_parent._service(pid, tmp_path) for pid in groups] == ["491", "491", None, None, None]
    assert seat_parent._service(99, tmp_path) is None


def test_only_the_queue_uses_a_waiting_start(streams, monkeypatch):
    """Whoever can read a waiting start gets the rights of the seat that ordered it, or hides its own seat behind it."""
    monkeypatch.setattr(dead_worker_state, "INITIAL_PID_NAMESPACE", dead_worker_state._pid_namespace())
    env = streams.seat()
    tried = {"pid": os.getppid(), "process_start": worker._identity(os.getppid())}
    ordered = {**ordered_by(env), "submitter": "seat-491", "pid": 1, "process_start": None}
    plain = {"submitter": "claude-cto", "pid": 1, "process_start": None}
    outside: dict[str, str] = {}
    assert seat_parent.caller(outside, {**ordered, "trying": tried}).mailbox == "seat-491"
    assert seat_parent.caller(outside, {**plain, "trying": tried}) is None
    assert seat_parent.caller(outside, {**ordered, **tried}).stream == STREAM  # the one waiter of a prepared start
    assert seat_parent.caller(outside, plain) is None
    another = {**tried, "pid": os.getpid()}
    ended = {**tried, "process_start": "gone"}
    damaged = {**ordered, "parent_seat": {"generation": 1}, "trying": tried}
    unread = [{**ordered, "trying": {**tried, "process_start": start}} for start in ("", None)]
    for ticket in (ordered, {**ordered, "trying": another}, {**ordered, "trying": ended}, damaged, *unread):
        with pytest.raises(seat_parent.SeatRefused):
            seat_parent.caller(outside, ticket)
    become(monkeypatch, env)
    for ticket in (ordered, plain, {**ordered, "trying": tried}, {**plain, "trying": tried}):
        with pytest.raises(seat_parent.SeatRefused):
            seat_parent.caller(os.environ, ticket)
    become(monkeypatch, {})
    monkeypatch.setattr(dead_worker_state, "INITIAL_PID_NAMESPACE", "another")  # process numbers mean nothing here
    with pytest.raises(seat_parent.SeatRefused):
        seat_parent.caller(outside, {**ordered, "trying": tried})

    (store.tasks_dir() / "admission-queue").mkdir()
    (store.tasks_dir() / "forged.json").write_text(json.dumps({"run_nonce": "f" * 32}))
    monkeypatch.setenv(queue.TICKET_ENV, f"../forged.json:{'f' * 32}")
    with pytest.raises(ValueError, match="queue_ticket_gone"):
        queue.Submission([])


def test_only_the_seat_of_the_ctos_stream_is_the_cto(streams, monkeypatch, capsys):
    """Another seat gets the owner's priority or starts a turn, by --initiator or by the CTO's variables."""
    from lu_machinery.orchestration.issue_stream_audit import load_registry

    become(monkeypatch, {**streams.seat(), "SESSION_SEAT": "cto", "SESSION_EPIC": "epics"})
    base = ["dispatch", "--agent", "codex", "--model", "gpt-6.2-sol", "--prompt", "x", "--initiator", "claude-cto"]
    assert cli.main([*base, "--mode", "orchestrator", "--stream", OTHER]) == 2
    assert "only the CTO seat" in capsys.readouterr().err
    args = cli.build_parser().parse_args(base)
    cli._seat_caller(args, None)
    assert args.initiator == "seat-491" and not queue.owner_priority_allowed(os.environ, args.initiator)

    become(monkeypatch, streams.seat(f"epic:{load_registry()['epics'][0]}"))
    args = cli.build_parser().parse_args(["dispatch", "--agent", "codex", "--model", "gpt-6.2-sol"])
    cli._seat_caller(args, None)
    assert args.initiator == "claude-cto" and queue.owner_priority_allowed(os.environ, args.initiator)


def test_a_seat_has_the_limits_of_a_turn_for_its_whole_stream(streams, monkeypatch):
    """A fresh session, or a change from a turn to a seat, starts the count of live workers again."""
    monkeypatch.setenv("DISPATCH_MAX_CHILDREN_PER_TURN", "2")
    monkeypatch.setenv("DISPATCH_MAX_REVIEW_CHILDREN_PER_TURN", "1")
    tasks = store.tasks_dir()
    before = {"parent_task_id": "turn-1", "parent_run_nonce": "e" * 32, "parent_stream": STREAM}
    child(tasks, "of-the-turn", 1, parent=before, status="running")
    old = ordered_by(streams.seat())
    host_admission.check_turn_child_cap(old)
    child(tasks, "of-the-old-session", 2, parent=old, status="running")
    child(tasks, "of-another-stream", 3, parent=ordered_by(streams.seat(OTHER)), status="running")
    child(tasks, "ended", 4, parent=old)
    fresh = ordered_by(streams.seat())
    with pytest.raises(host_admission.Refused, match=rf"the seat of {STREAM} has 2/2 live children"):
        host_admission.check_turn_child_cap(fresh)
    host_admission.check_turn_child_cap(fresh, mode="read-only", review=True)
    child(tasks, "a-review", 5, parent={**fresh, "pr": 7, "review_branch": "b"}, status="running")
    with pytest.raises(host_admission.Refused, match="1/1 live review children"):
        host_admission.check_turn_child_cap(fresh, mode="read-only", review=True)


def test_a_seat_takes_over_from_a_turn_that_ended(streams, monkeypatch):
    """The workers of the turn before a seat belong to nobody, or a turn that still runs loses them."""
    tasks, nonce = store.tasks_dir(), "a" * 32
    turn = streams.turn("turn-1", nonce)
    parent = {"parent_task_id": "turn-1", "parent_run_nonce": nonce, "parent_stream": STREAM}
    done = child(tasks, "done", 1, parent=parent)
    live = child(tasks, "live", 2, parent=parent, status="running", mode="workspace-write")
    streams.leave()
    become(monkeypatch, env := streams.seat())
    _write_task(tasks, "turn-1", run_nonce=nonce, status="running", mode="workspace-write", extra=turn)
    assert reply(done) == {"result_unavailable": "caller_not_parent"}
    _write_task(tasks, "turn-1", run_nonce=nonce, status="done", mode="workspace-write", extra=turn)
    assert reply(done) == {"result": "sealed reply\n"}
    assert task_inputs.stage_result("done", done["run_nonce"], "live", env=os.environ)["status"] == "staged"
    assert item_owner.seat_for(live) == "seat-491"
    assert seat_wait._is_initiator_worker(done, "seat-491") and not seat_wait._is_initiator_worker(done, "seat-492")
    assert seat_parent.caller(env).generation == 2


def test_a_turn_takes_over_from_a_seat(streams, monkeypatch):
    """The workers of the seat before a turn belong to nobody, or a turn takes those of another turn without proof."""
    tasks = store.tasks_dir()
    zero = streams.turn("turn-0", "0" * 32)
    _write_task(tasks, "turn-0", run_nonce="0" * 32, status="done", mode="workspace-write", extra=zero)
    streams.leave()
    parent = ordered_by(streams.seat())
    left = [
        child(
            tasks,
            "older",
            1,
            status="running",
            parent={"parent_task_id": "turn-0", "parent_run_nonce": "0" * 32, "parent_stream": STREAM},
        )
    ]
    left.append(child(tasks, "live", 2, parent=parent, status="running", mode="workspace-write"))
    child(tasks, "elsewhere", 3, parent=ordered_by(streams.seat(OTHER)), status="running")
    streams.end()

    first = {"task_id": "turn-1", "run_nonce": "a" * 32, "status": "running", **streams.turn("turn-1", "a" * 32)}
    worker._take_over_from_seat(first)
    assert first["adopted_children"] == [{key: run[key] for key in ("task_id", "run_nonce")} for run in reversed(left)]
    _write_task(
        tasks,
        "turn-1",
        run_nonce="a" * 32,
        status="running",
        mode="workspace-write",
        extra={key: first[key] for key in ("orchestrator", "turn_lease", "adopted_children")},
    )
    become(monkeypatch, {"LEARN_UKRAINIAN_DISPATCH_TASK_ID": "turn-1"})
    assert item_owner.seat_for(left[1]) == "turn-1"
    ended = child(tasks, "live", 2, parent=parent, mode="workspace-write")
    assert reply(ended) == {"result": "sealed reply\n"}
    assert task_inputs.stage_result("live", ended["run_nonce"], "turn-1", env=os.environ)["status"] == "staged"
    not_listed = child(tasks, "not-listed", 4, parent=parent)
    assert reply(not_listed) == {"result_unavailable": "caller_not_parent"}

    child(
        tasks,
        "of-turn-1",
        5,
        status="running",
        parent={"parent_task_id": "turn-1", "parent_run_nonce": "a" * 32, "parent_stream": STREAM},
    )
    ended_turn = {**first, "status": "done"}
    _write_task(tasks, "turn-1", run_nonce="a" * 32, status="done", mode="workspace-write", extra=ended_turn)
    streams.leave()
    second = {"run_nonce": "b" * 32, **streams.turn("turn-2", "b" * 32)}
    worker._take_over_from_seat(second)
    assert "adopted_children" not in second  # another turn was before it, not a seat

    # A turn whose claim ran out keeps what it took over for as long as it runs.
    streams.leave()
    become(monkeypatch, streams.seat())
    for status, answer in (
        ("running", {"result_unavailable": "caller_not_parent"}),
        ("done", {"result": "sealed reply\n"}),
    ):
        extra = {**first, "status": status}
        _write_task(tasks, "turn-1", run_nonce="a" * 32, status=status, mode="workspace-write", extra=extra)
        assert reply(ended) == answer
        streams.end()
        third = {"run_nonce": "c" * 32, **streams.turn(f"turn-3-{status}", "c" * 32)}
        worker._take_over_from_seat(third)
        assert ("older" in [run["task_id"] for run in third.get("adopted_children", [])]) == (status == "done")
        streams.leave()
        become(monkeypatch, streams.seat())


def test_a_mailbox_belongs_to_a_seat_that_was_started_here(streams):
    """Mail to a mistyped seat is accepted and lies unread, or a real seat's mail is refused."""
    streams.seat()
    roster = authority._load_recipient_roster()
    assert authority._recipient_standing("seat-491", roster) == "registered"
    assert authority._recipient_standing("seat-4911", roster) == "not_registered"
    assert authority._recipient_standing("seat-0491", roster) == "not_registered"
    streams.end()
    assert authority._recipient_standing("seat-491", roster) == "registered"  # its mail waits for the next start


def test_a_damaged_store_proves_nothing_and_stops_no_turn(streams, monkeypatch, capsys):
    """An unreadable store makes a caller the parent, or keeps every turn of the dispatched kind from starting."""
    become(monkeypatch, streams.seat())
    streams.store.database.path.write_bytes(b"damaged")
    with pytest.raises(seat_parent.SeatRefused):
        seat_parent.caller(os.environ)
    turn = {"run_nonce": "a" * 32, "orchestrator": {"stream": STREAM}}
    worker._take_over_from_seat(turn)
    assert "adopted_children" not in turn and "DatabaseError" in capsys.readouterr().err
