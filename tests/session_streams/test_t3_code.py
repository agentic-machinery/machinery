from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier, Event
from uuid import uuid4

import pytest

from lu_machinery.hooks import t3_seat_gate
from lu_machinery.session_streams import (
    LeaseHolder,
    SessionState,
    SessionStreamDatabase,
    SessionStreamStore,
    t3_code,
)
from lu_machinery.session_streams.model import isoformat_z, parse_timestamp
from lu_machinery.session_streams.store import LeaseConflictError, LifecycleError
from lu_machinery.session_streams.t3_code import Seat, T3Code, T3ReadError, claude_args, environment

STREAM = "epic:491"
PROJECT = str(uuid4())
THREAD = f"mcp:{uuid4()}"
NOW = datetime(2026, 12, 29, tzinfo=UTC)


class Native:
    def __init__(self) -> None:
        self.now = NOW
        self.rows: dict[str, dict] = {}
        self.delay = timedelta()
        self.list_override: dict = {}
        self.alerts: list[str] = []

    def turn(self, thread: str, ordinal: int = 1) -> None:
        run = f"run:thread:{thread.replace(':', '%3A')}:ordinal:{ordinal}"
        self.rows[thread] = {
            "threadId": thread,
            "projectId": PROJECT,
            "providerInstanceId": "claudeAgent",
            "latestRunId": run,
            "activeRunId": run,
            "status": "running",
            "archived": False,
            "settled": False,
            "updatedAt": isoformat_z(self.now),
            "parentThreadId": None,
        }

    def read(self, *args: str) -> object:
        if args[0] == "show":
            row = self.rows[args[1]]
            return {"thread": row, "messages": [], "error": "fixture failure" if row["status"] == "failed" else None}
        self.now += self.delay
        return [{**row, **self.list_override} for row in self.rows.values() if not row.get("archived")]


@pytest.fixture
def seat(tmp_path: Path) -> tuple[Seat, Native]:
    native = Native()
    native.turn(THREAD)
    db = SessionStreamDatabase(tmp_path / "store.db")
    db.connect().close()
    adapter = T3Code(native.read, lambda: native.now)
    return Seat(SessionStreamStore(db), STREAM, adapter, native.alerts.append), native


def tmux(store: SessionStreamStore, now: datetime) -> None:
    store.claim_remote_session(
        stream_id=STREAM,
        holder=LeaseHolder("claude", "tmux", "driver", process_id=os.getpid()),
        lineage_id="driver",
        ttl_seconds=900,
        session_id="tmux",
        lease_id="tmux",
        now=now,
    )


@pytest.mark.parametrize("other", ["t3", "tmux"])
def test_one_writer_for_simultaneous_starts(seat, other):
    """A competing process must lose the store transaction without a lease event."""
    original, native = seat
    second = f"mcp:{uuid4()}"
    native.turn(second)
    with ThreadPoolExecutor(max_workers=2) as pool:
        for index in range(20):
            stream = f"epic:{500 + index}"
            start = Barrier(2)

            def claim(thread, start=start, stream=stream, index=index):
                store = SessionStreamStore(original.store.database)
                start.wait(timeout=5)
                try:
                    if thread == "tmux":
                        store.claim_remote_session(
                            stream_id=stream,
                            holder=LeaseHolder("claude", "tmux", "driver", process_id=os.getpid()),
                            lineage_id="driver",
                            ttl_seconds=900,
                            session_id=f"tmux-{index}",
                            lease_id=f"tmux-{index}",
                            now=native.now,
                        )
                    else:
                        replace(original, store=store, stream=stream).start(thread, str(uuid4()))
                    return True
                except LifecycleError, LeaseConflictError:
                    return False

            first = pool.submit(claim, THREAD)
            rival = pool.submit(claim, second if other == "t3" else "tmux")
            assert sorted([first.result(), rival.result()]) == [False, True]
            assert len(original.store.dump_stream(stream)["lease_events"]) == 1
    assert native.alerts == []


@pytest.mark.parametrize("fault", ["wrong", "missing", "stale", "conflict", "codex", "future"])
def test_bad_native_evidence_cannot_open_or_extend(seat, fault):
    """A bad read cannot write either the initial grant or a heartbeat."""
    gate, native = seat
    lease = gate.start(THREAD, str(uuid4()))
    if fault == "wrong":
        native.rows[THREAD]["threadId"] = f"mcp:{uuid4()}"
    elif fault == "missing":
        native.rows[THREAD].pop("updatedAt")
    elif fault == "stale":
        native.delay = timedelta(seconds=60)
    elif fault == "conflict":
        native.list_override = {"settled": True}
    elif fault == "codex":
        native.rows[THREAD]["providerInstanceId"] = "codex"
    else:
        native.rows[THREAD]["updatedAt"] = isoformat_z(NOW + timedelta(hours=1))
    with pytest.raises(T3ReadError):
        gate.renew(lease)
    with pytest.raises(T3ReadError):
        replace(gate, stream="epic:492").start(THREAD, str(uuid4()))
    assert gate.store.lease_projection(STREAM) == (lease, "active")
    assert gate.store.lease_projection("epic:492") is None


def test_idle_keeper_and_fresh_fences(seat):
    """An idle thread survives multiple TTLs, but its old Claude sessions cannot resume."""
    gate, native = seat
    current = gate.start(THREAD, str(uuid4()))
    native.rows[THREAD].update(status="completed", activeRunId=None)
    gate.drained(current)
    for _ in range(8):
        native.now += timedelta(minutes=5)
        assert gate.renew(current)
        assert parse_timestamp(gate.store.lease_projection(STREAM)[0].expires_at) > native.now
    for ordinal in range(2, 5):
        native.turn(THREAD, ordinal)
        before = current
        current = gate.start(THREAD, str(uuid4()))
        assert current.fencing_token == before.fencing_token + 1
        assert gate.store.session_state(STREAM, before.session_id) is SessionState.CLOSED
        assert not gate.renew(before)
        with pytest.raises(LeaseConflictError):
            gate.start(THREAD, before.holder.instance_id, resume=True)
        assert gate.store.lease_projection(STREAM) == (current, "active")
        gate.drained(current)


def test_external_keeper_follows_fresh_then_stops_on_replacement(seat, monkeypatch):
    """A keeper for one conversation must not renew an unrelated successor."""
    gate, native = seat
    initial = gate.start(THREAD, str(uuid4()))
    gate.drained(initial)
    next_thread = f"mcp:{uuid4()}"
    ticks = []

    def tick(seconds):
        native.now += timedelta(seconds=seconds)
        ticks.append(gate.store.lease_projection(STREAM)[0].generation)
        if len(ticks) == 1:
            native.turn(THREAD, 2)
            gate.drained(gate.start(THREAD, str(uuid4())))
        elif len(ticks) == 2:
            gate.store.force_release_remote_session(
                stream_id=STREAM, actor_agent="operator", actor_host_id="local", reason="test", now=native.now
            )
            native.turn(next_thread)
            gate.start(next_thread, str(uuid4()))
        else:
            pytest.fail("keeper must stop when its conversation loses the seat")

    stop = Event()
    monkeypatch.setattr(stop, "wait", tick)
    t3_code._keep(gate, THREAD, stop)
    assert ticks == [1, 2]
    assert [
        event["generation"]
        for event in gate.store.dump_stream(STREAM)["lease_events"]
        if event["event_type"] == "heartbeat"
    ] == [1, 2]


def test_fresh_handover_during_renewal_keeps_the_keeper_running(seat, monkeypatch):
    """A recovery between readback and heartbeat must not strand the new generation."""
    gate, native = seat
    old = gate.start(THREAD, str(uuid4()))
    gate.drained(old)
    heartbeat = gate.store.heartbeat
    successor = []

    def competing_heartbeat(lease, **kwargs):
        if not successor:
            native.turn(THREAD, 2)
            successor.append(gate.start(THREAD, str(uuid4())))
        return heartbeat(lease, **kwargs)

    stop = Event()
    monkeypatch.setattr(gate.store, "heartbeat", competing_heartbeat)
    monkeypatch.setattr(stop, "wait", lambda seconds: bool(successor))
    t3_code._keep(gate, THREAD, stop)
    assert [
        event["generation"]
        for event in gate.store.dump_stream(STREAM)["lease_events"]
        if event["event_type"] == "heartbeat"
    ] == [2]


def test_subsecond_launch_timestamp_is_not_in_the_future(seat):
    """Rounded UTC seconds can make a just-started T3 turn appear future-dated."""
    _, native = seat
    now = datetime.now(UTC)
    native.rows[THREAD]["updatedAt"] = now.isoformat()
    adapter = T3Code(native.read)
    assert adapter.observe(THREAD).updated == now


def test_stale_running_answer_and_replayed_receipt(seat):
    """An old turn or a replayed proof must not grant fresh authority."""
    gate, native = seat
    lease = gate.start(THREAD, str(uuid4()))
    proof = gate.adapter.observe(THREAD).prove(lease, "renew")
    native.now += timedelta(minutes=2)
    with pytest.raises(LeaseConflictError):
        gate.store.heartbeat(lease, now=native.now, app_proof=proof)
    with pytest.raises(T3ReadError):
        replace(gate, stream="epic:492").start(THREAD, str(uuid4()))
    assert gate.store.lease_projection(STREAM) == (lease, "active")


def test_killed_keeper_expires_without_revival(seat):
    """A late keeper cannot resurrect an expired session or prevent a new holder."""
    gate, native = seat
    lease = gate.start(THREAD, str(uuid4()))
    native.rows[THREAD].update(status="completed", activeRunId=None)
    gate.drained(lease)
    native.now += timedelta(seconds=900)
    assert not gate.renew(lease)
    native.turn(THREAD, 2)
    successor = gate.start(THREAD, str(uuid4()))
    assert successor.generation == lease.generation + 1
    assert not gate.renew(lease)


def test_fresh_must_advance_and_resume_must_match(seat):
    """Two provider starts for the same run cannot recycle the idle holder."""
    gate, native = seat
    first = gate.start(THREAD, str(uuid4()))
    gate.drained(first)
    with pytest.raises(LeaseConflictError):
        gate.start(THREAD, str(uuid4()))
    native.turn(THREAD, 2)
    resumed = gate.start(THREAD, first.holder.instance_id, resume=True)
    assert resumed.lease_id == first.lease_id
    gate.drained(resumed)
    current = gate.start(THREAD, str(uuid4()))
    native.turn(THREAD, 1)
    with pytest.raises(T3ReadError):
        gate.renew(current)
    assert gate.store.lease_projection(STREAM) == (current, "active")


def test_unanswered_question_outlives_lease(seat):
    """An unanswered prompt can leave the activity timestamp older than the lease."""
    gate, native = seat
    lease = gate.start(THREAD, str(uuid4()))
    native.rows[THREAD].update(pendingRequestCount=1, pendingQuestionRequestIds=["question"])
    native.list_override = {"waitingForInput": True}
    for _ in range(6):
        native.now += timedelta(minutes=5)
        assert gate.renew(lease)
    with pytest.raises(LeaseConflictError):
        tmux(gate.store, native.now)
    t3_seat_gate.check(gate.store, STREAM, environment(lease), hook(lease), native.now)


@pytest.mark.parametrize("status", ["completed", "interrupted", "cancelled", "failed"])
def test_settled_stopped_or_failed_conversation_renews_and_wakes(seat, status):
    """A terminal run is not proof that its conversation has ended."""
    gate, native = seat
    lease = gate.start(THREAD, str(uuid4()))
    gate.drained(lease)
    native.rows[THREAD].update(status=status, activeRunId=None, settled=status == "completed")
    native.now += timedelta(minutes=5)
    assert gate.renew(lease)
    with pytest.raises(LeaseConflictError):
        tmux(gate.store, native.now)
    native.turn(THREAD, 2)
    assert gate.start(THREAD, lease.holder.instance_id, resume=True).lease_id == lease.lease_id


def test_archived_conversation_stops_after_drain_even_when_list_hides_it(seat):
    """T3 omits archived threads from the list but still reports their terminal state."""
    gate, native = seat
    lease = gate.start(THREAD, str(uuid4()))
    gate.drained(lease)
    native.rows[THREAD].update(status="completed", activeRunId=None)
    native.rows[THREAD]["archived"] = True
    assert not gate.renew(lease)
    assert gate.store.lease_projection(STREAM)[1] == "released"
    assert gate.store.session_state(STREAM, lease.session_id) == SessionState.CLOSED


def test_force_release_after_drain_and_legacy_ttl(seat):
    """The T3 interlock must clear after drain and leave process TTL recovery intact."""
    gate, native = seat
    lease = gate.start(THREAD, str(uuid4()))
    gate.drained(lease)
    released = gate.store.force_release_remote_session(
        stream_id=STREAM, actor_agent="operator", actor_host_id="local", reason="test", now=native.now
    )
    assert released.lease_id == lease.lease_id
    assert gate.store.lease_projection(STREAM)[1] == "released"
    tmux(gate.store, native.now)
    process = gate.store.lease_projection(STREAM)[0]
    assert gate.store.heartbeat(process, now=native.now + timedelta(seconds=901)).lease_id == process.lease_id


def test_remote_claim_cannot_mint_t3_holder(seat):
    """A legacy remote claim can otherwise bypass native proof."""
    gate, native = seat
    current = gate.start(THREAD, str(uuid4()))
    with pytest.raises(LeaseConflictError):
        gate.store.claim_remote_session(
            stream_id="epic:492",
            holder=current.holder,
            lineage_id="driver",
            ttl_seconds=900,
            session_id="unproven",
            lease_id="unproven",
            now=native.now,
        )
    assert gate.store.lease_projection("epic:492") is None


def test_expiry_during_command_blocks_handover_and_next_step(seat):
    """A command that survives lease expiry prevents a takeover, including a remote claim."""
    gate, native = seat
    lease = gate.start(THREAD, str(uuid4()))
    native.now += timedelta(seconds=900)
    native.turn(THREAD, 2)
    with pytest.raises(LeaseConflictError):
        gate.start(THREAD, str(uuid4()))
    assert native.alerts
    with pytest.raises(LeaseConflictError):
        tmux(gate.store, native.now)
    with pytest.raises(LeaseConflictError):
        gate.store.release_remote_session(lease, now=native.now)
    with pytest.raises(LeaseConflictError):
        gate.store.force_release_remote_session(
            stream_id=STREAM, actor_agent="operator", actor_host_id="local", reason="test", now=native.now
        )
    with pytest.raises(LeaseConflictError):
        t3_seat_gate.check(gate.store, STREAM, environment(lease), hook(lease), native.now)
    gate.drained(lease)
    tmux(gate.store, native.now)
    assert gate.store.lease_projection(STREAM)[0].holder.harness == "tmux"


def hook(lease):
    return {"hook_event_name": "PreToolUse", "session_id": lease.holder.instance_id, "tool_name": "Bash"}


def test_gate_reads_exact_current_authority(seat):
    """A valid thread ID alone cannot authorize a different Claude session or stale fence."""
    gate, native = seat
    lease = gate.start(THREAD, str(uuid4()))
    env = environment(lease)
    for event in ("UserPromptSubmit", "PreToolUse"):
        t3_seat_gate.check(gate.store, STREAM, env, {**hook(lease), "hook_event_name": event}, native.now)
    for field in (
        "T3CODE_THREAD_ID",
        "SESSION_STREAM_LEASE_ID",
        "SESSION_STREAM_FENCING_TOKEN",
        "SESSION_STREAM_GENERATION",
        "SESSION_STREAM_SESSION_ID",
    ):
        with pytest.raises((ValueError, LeaseConflictError)):
            t3_seat_gate.check(gate.store, STREAM, {**env, field: "99"}, hook(lease), native.now)
    with pytest.raises((ValueError, LeaseConflictError)):
        t3_seat_gate.check(gate.store, STREAM, env, {**hook(lease), "session_id": str(uuid4())}, native.now)
    gate.drained(lease)
    with pytest.raises(LeaseConflictError):
        t3_seat_gate.check(gate.store, STREAM, env, hook(lease), native.now)


@pytest.mark.parametrize("prefix", ["", "mcp__t3-code__", "mcp__a__b__"])
def test_gate_denies_delegation_and_archiving_held_conversations(seat, prefix):
    """A server prefix can hide a delegated task or an archive targeting another seat."""
    gate, native = seat
    lease = gate.start(THREAD, str(uuid4()))
    other = f"mcp:{uuid4()}"
    native.turn(other)
    replace(gate, stream="epic:492").start(other, str(uuid4()))

    def check(name, **args):
        payload = {**hook(lease), "tool_name": prefix + name, "tool_input": args}
        t3_seat_gate.check(gate.store, STREAM, environment(lease), payload, native.now)

    with pytest.raises(LeaseConflictError):
        check("delegate_task")
    for thread in (THREAD, other):
        with pytest.raises(LeaseConflictError):
            check("t3_thread_organize", action="archive", threadId=thread)
        check("t3_thread_organize", action="settle", threadId=thread)
    check("t3_thread_organize", action="archive", threadId=f"mcp:{uuid4()}")


def test_disabled_and_ambiguous_claude_settings_refuse(tmp_path):
    """Disabled or repeated settings could silently discard the gate."""
    for args in (["--settings", '{"disableAllHooks":true}'], ["--settings", "{}", "--settings", "{}"]):
        with pytest.raises(T3ReadError):
            claude_args(args, tmp_path / "store", STREAM)


def test_project_settings_cannot_disable_the_gate(tmp_path):
    """The provider must not import project or local settings that can disable all hooks."""
    for flags in ([], ["--setting-sources=user,project,local"], ["--setting-sources", "project,local"]):
        args = claude_args(flags, tmp_path / "store", STREAM)
        assert args.count("--setting-sources") == 1
        assert args[args.index("--setting-sources") + 1] == "user"
        assert not any(arg.startswith("--setting-sources=") for arg in args)


def test_settings_probe_has_a_deadline(seat, monkeypatch, tmp_path):
    """An unresponsive SDK settings probe must not hang the launcher."""
    gate, _ = seat
    monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)

    def probe(*args, **kwargs):
        assert kwargs["timeout"] > 0
        raise subprocess.TimeoutExpired("probe", kwargs["timeout"])

    monkeypatch.setattr(subprocess, "call", probe)
    with pytest.raises(subprocess.TimeoutExpired):
        t3_code._launch(gate, tmp_path / "claude", ["--no-session-persistence", "--strict-mcp-config"])
    assert gate.store.lease_projection(STREAM) is None


def test_hook_contract_and_unreadable_store(seat, monkeypatch, capsys, tmp_path):
    """The actual settings must deny missing, slow and crashed commands, and a bad store must exit 2."""
    gate, _ = seat
    lease = gate.start(THREAD, str(uuid4()))
    path = tmp_path / "invalid.db"
    path.write_bytes(b"not sqlite")
    args = claude_args(["--settings", '{"hooks":{"PreToolUse":[]},"other":true}'], path, STREAM)
    settings = json.loads(args[args.index("--settings") + 1])
    assert settings["other"]
    for event in ("PreToolUse", "UserPromptSubmit"):
        entry = settings["hooks"][event][-1]
        assert "matcher" not in entry
        (command,) = entry["hooks"]
        assert command["onFailure"] == "block" and 0 < command["timeout"] <= 5
        assert "t3_seat_gate" in command["command"]
        assert command["type"] == "command"
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(hook(lease))))
    for field, value in environment(lease).items():
        monkeypatch.setenv(field, value)
    assert t3_seat_gate.main([str(path), STREAM]) == 2
    assert len(capsys.readouterr().err.splitlines()) == 1
    assert path.read_bytes() == b"not sqlite"


def test_reap_detached_command_before_drain(tmp_path):
    """The native process can exit before a detached grandchild finishes."""
    ready, child_ready = os.pipe()
    done, release = os.pipe()
    child = """
import os,sys
if os.fork() == 0:
    os.setsid()
    os.write(int(sys.argv[1]), b'1')
    os.read(int(sys.argv[2]), 1)
    os._exit(0)
os._exit(0)
"""
    script = """
from lu_machinery.session_streams.t3_code import supervise
import os,sys
wait = os.waitpid
def observe(pid, flags):
    if pid == -1:
        os.write(int(sys.argv[2]), b'w')
    return wait(pid, flags)
os.waitpid = observe
supervise([sys.executable, "-c", sys.argv[1], *sys.argv[2:]], os.environ, pass_fds=tuple(map(int, sys.argv[2:])))
os.write(int(sys.argv[2]), b'x')
"""
    with subprocess.Popen(
        [sys.executable, "-c", script, child, str(child_ready), str(done)], pass_fds=(child_ready, done)
    ) as wrapper:
        os.close(child_ready)
        os.close(done)
        try:
            assert {os.read(ready, 1), os.read(ready, 1)} == {b"1", b"w"}
            assert wrapper.poll() is None
        finally:
            os.close(release)
        try:
            assert wrapper.wait(timeout=5) == 0
        finally:
            os.close(ready)
