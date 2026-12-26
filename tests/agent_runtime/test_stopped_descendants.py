import json
import os
import signal
import subprocess
import sys
from functools import partial
from pathlib import Path

import pytest

from lu_machinery.dispatcher import watchdog, worker
from lu_machinery.dispatcher.types import Invocation
from lu_machinery.telemetry import emit

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux job-control state and pidfds")

_PROVIDER = """
import fcntl
import json
import os
import pty
import signal
import subprocess
import sys
import termios

def exit_on_term(_signal, _frame):
    raise SystemExit(1)

signal.signal(signal.SIGTERM, exit_on_term)
master, slave = pty.openpty()
fcntl.ioctl(slave, termios.TIOCSCTTY, 0)
running = subprocess.Popen(
    [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"],
    stdin=subprocess.PIPE, process_group=0,
)
leader = subprocess.Popen(
    [sys.executable, "-c", "import signal; signal.pause()"],
    stdin=slave, process_group=0,
)
intentional = sys.argv[1] == "intentional"
stop = "import os, signal; os.killpg(os.getpgrp(), signal.SIGSTOP)" if intentional else "import os; os.read(0, 1)"
member = subprocess.Popen([sys.executable, "-c", stop], stdin=slave, process_group=leader.pid)
try:
    os.waitid(os.P_PID, leader.pid, os.WSTOPPED | os.WNOWAIT)
    print(json.dumps({"type": "ready", "group": leader.pid}), flush=True)
    if intentional:
        sys.stdin.buffer.read(1)
        statuses = [leader.poll(), member.poll()]
    else:
        statuses = [leader.wait(timeout=8), member.wait(timeout=8)]
    print(json.dumps({"type": "continued", "statuses": statuses, "running": running.poll()}), flush=True)
finally:
    for child in (leader, member, running):
        if child.poll() is None:
            child.kill()
        child.wait(timeout=2)
"""


def _watch_provider(tmp_path, monkeypatch, mode):
    grace = 0.15
    monkeypatch.setattr(watchdog, "_STOPPED_COMMAND_GRACE_S", grace)
    monkeypatch.setattr(watchdog, "_STOPPED_COMMAND_SCAN_S", 0.05)
    events_path = tmp_path / "events.jsonl"
    monkeypatch.setattr(emit, "_event_file", lambda: events_path)
    monkeypatch.setattr(emit, "_emitter_host_id", lambda: "test")
    task_path = tmp_path / "task.json"
    record = {"task_id": "test-provider", "run_nonce": "test-attempt", "status": "running"}
    task_path.write_text(json.dumps(record))
    stdout_path = tmp_path / "stdout"
    argv = [sys.executable, "-c", _PROVIDER, mode]
    ready = False
    first_scan = None
    recover = watchdog._recover_stopped_groups

    def mark_ready(_at):
        nonlocal ready
        ready = True

    with stdout_path.open("wb") as stdout:
        provider = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=stdout, start_new_session=True)
        assert provider.stdin is not None

        def finish_control_after_scan(root, now, stopped_since, on_stopped_command):
            nonlocal first_scan, ready
            recover(root, now, stopped_since, on_stopped_command)
            if not ready:
                return
            if first_scan is None:
                first_scan = now
            elif now - first_scan >= grace:
                provider.stdin.write(b"q")
                provider.stdin.flush()
                ready = False

        if mode == "intentional":
            monkeypatch.setattr(watchdog, "_recover_stopped_groups", finish_control_after_scan)

        try:
            assert watchdog.communicate(
                provider, Invocation(argv, None, {}, None), stdout_path, 5, 3, 0,
                on_first_output=mark_ready,
                on_stopped_command=partial(worker._record_stopped_command, record, task_path),
            ) is None
            assert provider.returncode == 0, stdout_path.read_text()
        finally:
            provider.stdin.close()
            if provider.poll() is None:
                provider.terminate()
                try:
                    provider.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    provider.kill()
                    provider.wait(timeout=2)

    messages = [json.loads(line) for line in stdout_path.read_text().splitlines()]
    events = [json.loads(line) for line in events_path.read_text().splitlines()] if events_path.exists() else []
    return messages, json.loads(task_path.read_text()), events


def test_terminal_stopped_group_is_killed_and_provider_continues(tmp_path, monkeypatch):
    (ready, continued), record, (event,) = _watch_provider(tmp_path, monkeypatch, "terminal")
    assert continued == {"type": "continued", "statuses": [-signal.SIGKILL, -signal.SIGKILL], "running": None}
    note = record["last_stopped_command"]
    assert record["status"] == "running"
    assert note["kind"] == event["event_type"] == "terminal_stopped_command_killed"
    assert note["process_group"] == event["process_group"] == ready["group"]
    assert note["argv_head"] == event["argv_head"] == Path(sys.executable).name
    assert 0.15 <= note["stopped_seconds"] == event["stopped_seconds"] < 3
    assert event["task_id"] == record["task_id"]


def test_running_and_intentionally_stopped_descendants_are_left_alone(tmp_path, monkeypatch):
    (_, continued), record, events = _watch_provider(tmp_path, monkeypatch, "intentional")
    assert continued == {"type": "continued", "statuses": [None, None], "running": None}
    assert record["status"] == "running"
    assert "last_stopped_command" not in record
    assert events == []


def _stat_row(pid, parent, group, start, state="T"):
    # Fields 3 through 52, with a comm that cannot be split on the first closing parenthesis.
    stop = int(signal.SIGTTIN) if state == "T" else 0
    fields = [state, parent, group, 1, 42, 10, *([0] * 13), start, *([0] * 29), stop]
    return f"{pid} (job ) name) {' '.join(map(str, fields))}\n"


@pytest.fixture
def stopped_group(tmp_path, monkeypatch):
    monkeypatch.setattr(watchdog, "_PROC_ROOT", str(tmp_path))
    for pid in (10, 20, 21):
        (tmp_path / str(pid)).mkdir()
    (tmp_path / "10/stat").write_text(_stat_row(10, 1, 10, 100, "S"))
    (tmp_path / "20/stat").write_text(_stat_row(20, 10, 20, 200))
    return tmp_path / "21/stat"


@pytest.mark.parametrize("peer", ["unrelated-member", "missing-field-52"])
def test_unrelated_member_or_incomplete_snapshot_resets_grace(stopped_group, peer):
    history = {}
    # A vanished peer alone does not invalidate the observation.
    watchdog._recover_stopped_groups(10, 0, history, pytest.fail)
    assert history == {frozenset({(20, 200)}): 0}
    if peer == "unrelated-member":
        stopped_group.write_text(_stat_row(21, 1, 20, 210))
    else:
        stopped_group.write_text(_stat_row(21, 1, 21, 210, "S").removesuffix(" 0\n"))
    watchdog._recover_stopped_groups(10, 1, history, pytest.fail)
    assert history == {}


def test_reused_peer_after_pinning_leader_prevents_signal(stopped_group, monkeypatch):
    stopped_group.write_text(_stat_row(21, 20, 20, 210))

    def pin_leader(pid):
        assert pid == 20
        stopped_group.write_text(_stat_row(21, 20, 20, 211))
        return os.open(stopped_group.parent, os.O_RDONLY)

    monkeypatch.setattr(os, "pidfd_open", pin_leader)
    monkeypatch.setattr(signal, "pidfd_send_signal", lambda *_: pytest.fail("signalled a reused peer"))
    key = frozenset({(20, 200), (21, 210)})
    history = {key: 0}
    watchdog._recover_stopped_groups(10, watchdog._STOPPED_COMMAND_GRACE_S, history, pytest.fail)
    assert stopped_group.read_text() == _stat_row(21, 20, 20, 211)
    assert history == {key: 0}
