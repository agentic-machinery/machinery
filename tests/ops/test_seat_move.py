"""Only the CLI, a private lease database and fake local services."""

import hashlib
import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from lu_machinery.ops import seat_move
from lu_machinery.session_streams import LeaseHolder, SessionStreamDatabase, SessionStreamStore

SEAT = "epic:999999"


class Killed(BaseException):
    """Stop after a side effect, before the controller receives its reply."""


class Host:
    def __init__(self, root: Path, kind: str) -> None:
        self.directory = root / SEAT
        self.directory.mkdir(mode=0o700)
        self.note = self.directory / "handover.md"
        self.note.write_text("pending work")
        self.now = self.note.stat().st_mtime
        self.kind = kind
        self.store = SessionStreamStore(SessionStreamDatabase(root / "leases.db"))
        self.claim("old")
        self.calls: list[str] = []
        self.kill = self.fail = self.missing = ""
        self.inspect = dict(mail_idle=True, owner_clear=True, dry_run=True)
        self.word = ""
        self.sealed = self.child = self.stuck = self.old_busy = False
        self.timer_enabled = True
        self.messages: dict[tuple[str, str], str] = {}

    def claim(self, side):
        harness = "lu-cto" if self.kind == "cto" else "dispatch-turn"
        self.store.open_session(
            stream_id=SEAT,
            lineage_id="trial",
            ttl_seconds=3600,
            holder=LeaseHolder("agent", harness if side == "old" else "t3", side, process_id=1),
        )

    def holder(self):
        lease, status = self.store.lease_projection(SEAT)
        return lease.holder.instance_id if status == "active" else None

    def prove(self, side):
        active = None
        for event in self.store.dump_stream(SEAT)["lease_events"]:
            if event["event_type"] == "acquired":
                assert active is None
                active = event["lease_id"]
            else:
                assert event["event_type"] == "released" and active == event["lease_id"]
                active = None
        assert active and self.holder() == side

    @property
    def state(self):
        return json.loads((self.directory / "move.json").read_text())

    def command(self, executable, *args, payload="", timeout=5):
        assert 0 < timeout <= 5
        if executable == "/usr/bin/systemctl":
            operation, unit = args[:2]
            if operation == "stop":
                assert self.sealed and unit == f"lu-t3-seat@{SEAT}.service"
                self.child = self.stuck
            else:
                assert unit == f"lu-seat-move@{SEAT}.timer"
                if operation == "start":
                    operation = "arm"
                    (self.directory / "timer").write_text(unit)
            result = (
                f"UnitFileState=enabled\nActiveState=active\nPersistent=yes\nUnit=lu-seat-move@{SEAT}.service"
                if self.timer_enabled
                else "UnitFileState=enabled-runtime"
            )
        else:
            assert executable == "/usr/libexec/lu-seat-control"
            request = json.loads(payload)
            operation = request["operation"]
            assert request["seat"] == SEAT
            if operation != "inspect":
                assert request["kind"] == self.kind
            result = json.dumps({**request, "ok": True, **self.control(operation, request)})
        self.calls.append(operation)
        if self.kill == operation:
            self.kill = ""
            raise Killed
        if self.fail == operation:
            raise seat_move.Refused("answer lost")
        return result

    def control(self, op, request):
        lease, _ = self.store.lease_projection(SEAT)
        if op == "inspect":
            return dict(self.inspect, kind=self.kind, lease=lease.lease_id)
        if op == "stop-old":
            assert self.calls[-2:] == ["arm", "show"]
            assert self.state["deadline"] == self.now + 600
            assert request["lease"] == lease.lease_id
            self.store.release_remote_session(lease)
        elif op == "old-gone":
            return dict(empty=not self.old_busy, free=self.holder() is None)
        elif op == "start":
            assert self.calls[-1] == "old-gone" and not self.old_busy and not self.sealed
            self.claim("new")
            self.child = True
        elif op == "find":
            return {"thread": "only" if self.child else None}
        elif op == "send":
            assert request["thread"] == "only" and not self.word
            self.word = request["word"]
        elif op == "proof":
            assert self.word and self.word not in json.dumps(request)
            evidence = dict(
                thread="only", read=hashlib.sha256(self.note.read_bytes()).hexdigest(), answer=self.word, mail=True
            )
            evidence[self.missing] = "stale"
            return evidence
        elif op == "holder":
            if "thread" in request:
                assert request["thread"] == "only"
            return {"holder": None if self.missing == "holder" else self.holder()}
        elif op == "seal":
            self.sealed = True
        elif op == "new-gone":
            return dict(sealed=self.sealed, empty=not self.child)
        elif op == "release":
            assert self.sealed and not self.child and self.calls[-1] == "new-gone"
            if self.holder() == "new":
                self.store.release_remote_session(lease)
        elif op == "ensure-old":
            assert not self.child and self.calls[-1] == "release"
            if self.holder() is None:
                self.claim("old")
        elif op in ("notice", "alarm"):
            assert request["recipient"] == "claude-cto"
            self.messages[request["number"], op] = request["message"]
        else:
            pytest.fail(f"unexpected call {op}")
        return {}

    def check(self):
        assert seat_move.main([SEAT, "check"]) == 0
        return self.state["number"]

    def move(self):
        return seat_move.main([SEAT, "move", "go", self.check()])

    def tick(self):
        assert (self.directory / "timer").is_file()
        return seat_move.main([SEAT, "state", "--tick"])


@pytest.fixture(params=["cto", "turn"])
def host(request, tmp_path, monkeypatch):
    machine = Host(tmp_path, request.param)
    monkeypatch.setattr(seat_move, "seat_directory", lambda seat: tmp_path / seat)
    monkeypatch.setattr(seat_move, "time", lambda: machine.now)
    monkeypatch.setattr(seat_move, "command", machine.command)
    return machine


def test_lost_start_answer_finds_one_thread_and_survives_timeout(host):
    host.fail = "start"
    assert host.move() == 0
    host.now += 600
    assert host.tick() == 0
    assert host.calls.count("start") == 1 and host.calls.count("find") == 1
    assert host.state["phase"] == "moved"
    host.prove("new")
    assert seat_move.main([SEAT, "back"]) == 0
    host.prove("old")


@pytest.mark.parametrize("missing", ["answer", "read", "mail", "holder", "thread"])
def test_any_missing_proof_returns_without_guard_or_t3(host, missing):
    host.missing = missing
    assert host.move() == 0
    host.now += 599
    assert host.tick() == 0
    host.prove("new")
    host.missing = ""  # even perfect proof is too late at the deadline
    host.now += 1
    host.calls.clear()
    assert host.tick() == 0
    assert host.calls == ["seal", "stop", "new-gone", "release", "ensure-old", "holder", "notice"]
    host.prove("old")


@pytest.mark.parametrize(
    "point",
    [
        "arm",
        "show",
        "stop-old",
        "old-gone",
        "start",
        "find",
        "send",
        "proof",
        "holder",
        "seal",
        "stop",
        "new-gone",
        "release",
        "ensure-old",
        "notice",
    ],
)
def test_killed_after_effect_recovers_from_disk(host, point):
    def round_trip():
        host.move()
        seat_move.main([SEAT, "back"])

    host.kill = point
    with pytest.raises(Killed):
        round_trip()
    host.now += 600
    assert host.tick() == 0
    host.prove("old")
    assert host.calls.count("start") <= 1
    if "stop-old" in host.calls:
        assert len(host.messages) == 1 and not host.child


def test_unproved_stop_alarms_then_retries(host):
    host.stuck = True
    assert host.move() == 0
    assert seat_move.main([SEAT, "back"]) == 1
    assert host.calls[-1] == "alarm" and "release" not in host.calls and "ensure-old" not in host.calls
    host.prove("new")
    host.stuck = False
    assert host.tick() == 0
    host.prove("old")


def test_guard_races_timer_and_repeats(host):
    host.missing = "answer"
    assert host.move() == 0
    host.now += 600
    barrier = threading.Barrier(2)

    def back(args):
        barrier.wait(timeout=5)
        return seat_move.main([SEAT, *args])

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(back, [["back"], ["state", "--tick"]])) == [0, 0]
    assert seat_move.main([SEAT, "back"]) == 0
    assert host.calls.count("ensure-old") == host.calls.count("notice") == 1
    host.prove("old")


def test_missing_go_and_superseded_check_are_inert(host):
    number = host.check()
    with pytest.raises(SystemExit):
        seat_move.main([SEAT, "move", number])
    host.check()
    assert seat_move.main([SEAT, "move", "go", number]) == 1
    assert "arm" not in host.calls
    host.prove("old")


@pytest.mark.parametrize("point", ["missing", "stale", "mail_idle", "owner_clear", "dry_run"])
def test_failed_check_revokes_approval(host, point, capsys):
    number = host.check()
    capsys.readouterr()
    if point == "missing":
        host.note.unlink()
    elif point == "stale":
        os.utime(host.note, (host.now - 601, host.now - 601))
    else:
        host.inspect[point] = False
    assert seat_move.main([SEAT, "check"]) == 1
    lines = capsys.readouterr().out.splitlines()
    assert len(lines) == 5 and sum(line.endswith(" no") for line in lines) == 1
    assert seat_move.main([SEAT, "move", "go", number]) == 1
    assert "arm" not in host.calls


def test_changed_note_between_check_and_go_blocks_stop(host):
    number = host.check()
    host.note.write_text("different")
    host.now = host.note.stat().st_mtime
    assert seat_move.main([SEAT, "move", "go", number]) == 1
    assert "stop-old" not in host.calls


def test_runtime_only_timer_cannot_stop_old(host):
    host.timer_enabled = False
    assert host.move() == 1
    assert "stop-old" not in host.calls


def test_empty_lease_is_not_process_exit(host):
    host.old_busy = True
    assert host.move() == 1
    assert "start" not in host.calls
    host.prove("old")


def test_guard_can_cancel_and_cannot_replay(host):
    number = host.check()
    assert seat_move.main([SEAT, "back"]) == 0
    assert seat_move.main([SEAT, "move", "go", number]) == 1
    assert "arm" not in host.calls


def test_proof_from_another_check_cannot_complete(host, monkeypatch):
    def stale(*args, **kwargs):
        reply = host.command(*args, **kwargs)
        if host.calls[-1] == "proof":
            return json.dumps({**json.loads(reply), "number": "prior"})
        return reply

    monkeypatch.setattr(seat_move, "command", stale)
    assert host.move() == 0
    assert host.state["phase"] == "trial"
    host.now += 600
    host.tick()
    host.prove("old")


def test_unconfirmed_old_lease_cannot_report_success(host):
    assert host.move() == 0
    host.missing = "holder"
    assert seat_move.main([SEAT, "back"]) == 1
    assert host.calls[-1] == "alarm" and "notice" not in host.calls
    host.missing = ""
    assert host.tick() == 0
    assert host.calls[-1] == "notice"
    host.prove("old")


def test_delayed_find_after_reboot_and_proof_before_timeout(host):
    host.fail = "find"
    assert host.move() == 0
    assert host.state["phase"] == "finding"
    host.fail = ""
    host.now += 599
    assert host.tick() == 0
    assert host.state["phase"] == "moved" and host.calls.count("start") == 1
    host.prove("new")


def test_read_only_state_does_not_consume_deadline(host, capsys):
    host.missing = "answer"
    host.move()
    host.now += 600
    capsys.readouterr()
    assert seat_move.main([SEAT, "state"]) == 0
    assert json.loads(capsys.readouterr().out)["phase"] == "trial"
    host.prove("new")
    assert host.tick() == 0
    host.prove("old")
