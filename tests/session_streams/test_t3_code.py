from __future__ import annotations

import io
import json
import os
import shlex
import signal
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier, Event, Timer
from uuid import UUID, uuid4

import pytest

from lu_machinery.agent_deploy import plan
from lu_machinery.common import repo_root
from lu_machinery.dispatcher.providers import claude
from lu_machinery.dispatcher.types import TaskSpec
from lu_machinery.hooks import t3_seat_gate
from lu_machinery.host_context import hook_environment, load_host_context
from lu_machinery.ops import cto_service, driver_lanes
from lu_machinery.session_streams import (
    LeaseHolder,
    SessionState,
    SessionStreamDatabase,
    SessionStreamStore,
    t3_code,
    t3_end,
    t3_hooks,
    t3_start,
    t3_unit,
)
from lu_machinery.session_streams.model import isoformat_z, parse_timestamp
from lu_machinery.session_streams.store import LeaseConflictError, LifecycleError
from lu_machinery.session_streams.t3_code import Seat, T3Code, T3ReadError, claude_args, environment
from lu_machinery.session_streams.t3_unit import SeatUnit, UnitError
from lu_machinery.session_supervisor import cto_start_policy
from tests.epics_monitor_stub import isolated_monitor_state  # noqa: F401 - fixture
from tests.helpers.product_tree import configured_roots  # noqa: F401 - fixture
from tests.lib.test_start_cto_wrappers import (  # noqa: F401 - fixture
    _installed_cto_launch,
    _render_workspace_template,
    cto_monitor,
)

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
        self.alerts: list[tuple[str, str]] = []
        self.error: object = "fixture failure"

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
            return {"thread": row, "messages": [], "error": self.error if row["status"] == "failed" else None}
        self.now += self.delay
        return [{**row, **self.list_override} for row in self.rows.values() if not row.get("archived")]


@pytest.fixture(autouse=True)
def signal_mask():
    """The launcher blocks the stop signals for good. Children of later tests in this process would inherit that."""
    before = signal.pthread_sigmask(signal.SIG_BLOCK, [])
    yield
    signal.pthread_sigmask(signal.SIG_SETMASK, before)


@pytest.fixture
def seat(tmp_path: Path) -> tuple[Seat, Native]:
    native = Native()
    native.turn(THREAD)
    db = SessionStreamDatabase(tmp_path / "store.db")
    db.connect().close()
    adapter = T3Code(native.read, lambda: native.now)
    return Seat(SessionStreamStore(db), STREAM, adapter, lambda *alert: native.alerts.append(alert)), native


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


def test_a_message_behind_the_running_turn_does_not_cost_the_seat(seat):
    """T3 v0.1.18 names a waiting message as the latest run at once, while an earlier run is active."""
    gate, native = seat
    lease = gate.start(THREAD, str(uuid4()))
    first = native.rows[THREAD]["activeRunId"]
    native.rows[THREAD]["latestRunId"] = first[:-1] + "3"
    native.now += timedelta(seconds=800)
    assert gate.renew(lease)
    assert gate.adapter.observe(THREAD).ordinal == 1
    native.rows[THREAD]["activeRunId"] = first[:-1] + "4"
    with pytest.raises(T3ReadError):
        gate.renew(lease)


def test_a_turn_that_moves_on_between_two_reads_is_read_again(seat):
    _, native = seat
    native.list_override = {"updatedAt": isoformat_z(NOW - timedelta(seconds=1))}
    reads = []

    def read(*args):
        reads.append(args[0])
        if len(reads) == 3:
            native.list_override = {}
        return native.read(*args)

    assert T3Code(read, lambda: native.now).observe(THREAD).running
    assert reads == ["show", "list"] * 2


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


def test_external_keeper_follows_fresh_then_stops_on_replacement(seat, manager, monkeypatch):
    """A keeper for one conversation must not renew an unrelated successor."""
    gate, native = seat
    unit, _ = manager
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
    t3_code._keep(gate, unit, THREAD, stop)
    assert ticks == [1, 2]
    assert [
        event["generation"]
        for event in gate.store.dump_stream(STREAM)["lease_events"]
        if event["event_type"] == "heartbeat"
    ] == [1, 2]


def test_fresh_handover_during_renewal_keeps_the_keeper_running(seat, manager, monkeypatch):
    """A recovery between readback and heartbeat must not strand the new generation."""
    gate, native = seat
    unit, _ = manager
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
    t3_code._keep(gate, unit, THREAD, stop)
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


def test_second_start_in_one_turn_needs_a_drained_predecessor(seat):
    """T3 starts Claude again within a turn when a tool server hangs. A living predecessor must still win."""
    gate, native = seat
    first = gate.start(THREAD, str(uuid4()))
    with pytest.raises(LeaseConflictError):
        gate.start(THREAD, str(uuid4()))
    gate.drained(first)
    native.now += timedelta(seconds=60)
    current = gate.start(THREAD, str(uuid4()))
    assert current.generation == first.generation + 1
    gate.drained(current)
    assert gate.start(THREAD, current.holder.instance_id, resume=True).lease_id == current.lease_id
    gate.drained(current)
    native.turn(THREAD, 2)
    second = gate.start(THREAD, str(uuid4()))
    gate.drained(second)
    native.turn(THREAD, 1)
    for native_id, resume in ((str(uuid4()), False), (second.holder.instance_id, True)):
        with pytest.raises(LeaseConflictError):
            gate.start(THREAD, native_id, resume=resume)
    with pytest.raises(T3ReadError):
        gate.renew(second)
    assert gate.store.lease_projection(STREAM)[0].lease_id == second.lease_id


def test_time_spent_on_a_leftover_does_not_age_the_request(seat):
    """Stopping an orphan can take longer than the proof window of the turn that asked for the start."""
    gate, native = seat
    asked = native.now
    native.now += timedelta(seconds=95)
    with pytest.raises(T3ReadError):
        gate.start(THREAD, str(uuid4()))
    assert gate.start(THREAD, str(uuid4()), asked=asked).generation == 1


def test_resume_after_an_absent_keeper_takes_a_new_claim(seat):
    """An expired lease must neither strand its own conversation nor revive the old fence."""
    gate, native = seat
    old = gate.start(THREAD, str(uuid4()))
    native.now += timedelta(seconds=900)
    native.turn(THREAD, 2)
    with pytest.raises(LeaseConflictError):
        gate.start(THREAD, old.holder.instance_id, resume=True)
    gate.drained(old)
    current = gate.start(THREAD, old.holder.instance_id, resume=True)
    assert (current.holder, current.generation) == (old.holder, old.generation + 1)
    t3_seat_gate.check(gate.store, STREAM, environment(current), hook(current), native.now)
    with pytest.raises(LeaseConflictError):
        t3_seat_gate.check(gate.store, STREAM, environment(old), hook(old), native.now)


def test_a_long_silent_turn_is_reported_once_and_not_stopped(seat):
    """A hung turn renews for ever. A question to the owner may take days and is no fault."""
    gate, native = seat
    lease = gate.start(THREAD, str(uuid4()))
    seen = []
    for questions in (0, 0, 1, None, 0, 0):
        native.rows[THREAD]["pendingRequestCount"] = questions
        native.now += timedelta(minutes=14)
        assert gate.renew(lease)
        seen.append(len(native.alerts))
    # 14 and 28 minutes are not long. Then a question, an answer that says nothing, and the report.
    assert seen == [0, 0, 0, 0, 1, 2]
    assert len({key for key, _ in native.alerts}) == 1
    native.rows[THREAD]["updatedAt"] = isoformat_z(native.now)
    assert gate.renew(lease)
    assert len(native.alerts) == 2


@pytest.mark.parametrize(
    ("errors", "report"),
    [
        (["You’ve hit your limit. Your usage limit resets later."] * 2, "a usage limit is reached (resets later)"),
        (["You've hit your weekly limit · resets Jan 3, 9am (Europe/Kyiv)"] * 2, "(resets Jan 3, 9am (Europe/Kyiv))"),
        # The time that is left changes with each message. It is the same limit.
        (["Usage limit reached. Resets in 2h 45m", "Usage limit reached. Resets in 2h 15m"], "(Resets in 2h 15m)"),
        (["Usage limit reached. To reset /home/private/key ask private"] * 2, "a usage limit is reached. The"),
        (["Failed to authenticate: OAuth session expired"] * 2, "sign-in was refused. The"),
        (["cannot open /home/private/logging, assigning a limit"] * 2, "see its conversation"),
        ([{"message": "new shape"}] * 2, "see its conversation"),
        ([""] * 2, "see its conversation"),
    ],
)
def test_a_failed_turn_is_reported_once_and_keeps_the_seat(seat, errors, report):
    """A coordinator at its usage limit stood still and nobody heard of it."""
    gate, native = seat
    lease = gate.start(THREAD, str(uuid4()))
    keys = set()
    for ordinal, native.error in enumerate(errors, 1):
        native.turn(THREAD, ordinal)
        native.rows[THREAD].update(status="failed", activeRunId=None)
        native.alerts.clear()
        seen = []
        for _ in range(4):
            native.now += timedelta(minutes=2)
            assert gate.renew(lease)
            seen.append(len(native.alerts))
        # T3 can still repair a short failure by itself. Fleet keeps one message for each key.
        assert seen == [0, 0, 1, 2]
        ((key, text),) = set(native.alerts)
        assert "private" not in text
        keys.add(key)
    # The next message at the same limit is no new event. An unknown failure may be another one.
    assert report in text
    assert len(keys) == (2 if "conversation" in report else 1)
    native.turn(THREAD, 3)
    native.now += timedelta(minutes=10)
    native.alerts.clear()
    assert gate.renew(lease) and native.alerts == []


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


def test_a_background_command_after_the_turn_keeps_the_claim_and_a_new_turn_starts(seat):
    """T3 says "waiting" while only a background command still works. The keeper refused it and the claim ran out."""
    gate, native = seat
    lease = gate.start(THREAD, str(uuid4()))
    native.rows[THREAD].update(status="waiting", activeRunId=None, pendingRequestCount=0)
    for _ in range(8):
        native.now += timedelta(minutes=5)
        assert gate.renew(lease)
        assert parse_timestamp(gate.store.lease_projection(STREAM)[0].expires_at) > native.now
    assert not gate.adapter.observe(THREAD).running  # a long idle time is no quiet turn
    assert not native.alerts
    gate.drained(lease)
    with pytest.raises(T3ReadError):
        gate.start(THREAD, str(uuid4()))  # no turn asks for a Claude
    native.turn(THREAD, 2)
    assert gate.start(THREAD, lease.holder.instance_id, resume=True).lease_id == lease.lease_id


def test_an_open_question_is_a_running_turn_that_keeps_the_claim(seat):
    """T3 says "waiting" here too, but names the run. Taken for an ended turn it would invite a second Claude."""
    gate, native = seat
    lease = gate.start(THREAD, str(uuid4()))
    native.rows[THREAD].update(status="waiting", pendingRequestCount=1)
    native.now += timedelta(minutes=5)
    assert gate.renew(lease)
    snapshot = gate.adapter.observe(THREAD)
    assert snapshot.running and snapshot.questions == 1
    native.rows[THREAD].update(settled=True)
    with pytest.raises(T3ReadError, match="contradictory"):
        gate.adapter.observe(THREAD)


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
    return {
        "hook_event_name": "PreToolUse",
        "session_id": lease.holder.instance_id,
        "tool_name": "Bash",
        "permission_mode": "dontAsk",
    }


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


def checks(folder: Path, **settings) -> t3_code.Checks:
    folder.mkdir(exist_ok=True)
    return t3_code.Checks({"hooks": {}, **settings}, folder, t3_hooks.digest(folder))


def test_disabled_and_ambiguous_claude_settings_refuse(tmp_path):
    """Disabled or repeated settings could silently discard the gate."""
    for args in (
        ["--settings", '{"disableAllHooks":true}'],
        ["--settings", "{}", "--settings", "{}"],
        ["--settings", '{"permissions":{"allow":["Bash"]}}'],
    ):
        with pytest.raises(T3ReadError):
            claude_args(args, tmp_path / "store", STREAM, checks(tmp_path / "hooks"), [])


def test_project_settings_cannot_disable_the_gate(tmp_path):
    """The provider must not import project or local settings that can disable all hooks."""
    rights = ["--setting-sources=user"]
    for flags in ([], ["--setting-sources=user,project,local"], ["--setting-sources", "project,local"]):
        args = claude_args(flags, tmp_path / "store", STREAM, checks(tmp_path / "hooks"), rights)
        assert [arg for arg in args if arg.startswith("--setting-sources")] == rights
        assert "project,local" not in args
        # A second Claude that prepares the next summary would run beside the holder.
        assert json.loads(args[args.index("--settings") + 1])["precomputeCompactionEnabled"] is False


@pytest.fixture
def product(configured_roots, monkeypatch):  # noqa: F811 - fixture
    # The launcher sets this variable for its own process. The test process gets its old value back.
    monkeypatch.setenv("LU_PRODUCT_ROOT", "")
    return str(configured_roots.product)


@pytest.mark.parametrize("sign_in", ["a", "b"])
@pytest.mark.parametrize(
    "choice",
    [
        ["--permission-mode=bypassPermissions", "--allow-dangerously-skip-permissions", "--tools=default"],
        [
            "--permission-mode",
            "auto",
            "--allowedTools",
            "mcp__t3-code__*",
            "NotebookEdit",
            "--disallowed-tools",
            "Bash",
        ],
        ["--permission-mode=plan", "--dangerously-skip-permissions", "--tools", "Read", "--allowed-tools=Read"],
    ],
)
def test_a_seat_has_the_rights_of_a_dispatched_coordinator(product, tmp_path, sign_in, choice):
    """T3's page chose the rights, so one click could make them wider or narrower than the dispatcher's."""
    own = ["--model=m", "--mcp-config={}", "--add-dir=/project"]
    args = claude_args(
        [*own, "--permission-prompt-tool=stdio", *choice, "--verbose"],
        tmp_path / "store",
        STREAM,
        checks(tmp_path / "hooks"),
        t3_code.coordinator_rights(sign_in, product),
    )
    prompt = tmp_path / "prompt"
    prompt.write_text("go")
    turn = TaskSpec("turn", "claude", "claude-opus-5-6", "high", "workspace-write", tmp_path, prompt, tmp_path / "out")
    turn = replace(turn, claude_account=sign_in, options={"orchestrator_stream": STREAM, "dry_run": "True"})
    argv = claude.build(turn, {}).argv
    dispatched = [
        f"{flag}={argv[argv.index(flag) + 1]}"
        for flag in ("--permission-mode", "--allowedTools", "--disallowedTools", "--mcp-config")
    ]
    index = args.index("--settings")
    # Personal settings of the sign-in count exactly where the dispatcher lets them count.
    sources = "--setting-sources=" + ("user" if "--setting-sources" not in argv else "")
    assert [*args[:index], *args[index + 2 :]] == [*own, "--verbose", *dispatched, "--strict-mcp-config", sources]


def test_no_tool_runs_after_a_change_of_the_mode(seat):
    """T3 can change the mode of a living Claude. A wider one must not work unnoticed."""
    gate, native = seat
    lease = gate.start(THREAD, str(uuid4()))
    for mode in ("default", "acceptEdits", "auto", "plan", "bypassPermissions"):
        with pytest.raises(t3_seat_gate.ToolDenied, match="rights"):
            t3_seat_gate.check(
                gate.store, STREAM, environment(lease), {**hook(lease), "permission_mode": mode}, native.now
            )


def test_settings_probe_has_a_deadline(seat, monkeypatch, tmp_path):
    """An unresponsive SDK settings probe must not hang the launcher."""
    gate, _ = seat
    monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)

    def probe(*args, **kwargs):
        assert kwargs["timeout"] > 0
        raise subprocess.TimeoutExpired("probe", kwargs["timeout"])

    monkeypatch.setattr(subprocess, "call", probe)
    unit = SeatUnit.of(STREAM, tmp_path / "store.db", 5, 5)
    with pytest.raises(subprocess.TimeoutExpired):
        t3_code._launch(
            gate, unit, tmp_path / "claude", tmp_path, "a", {}, ["--no-session-persistence", "--strict-mcp-config"]
        )
    assert gate.store.lease_projection(STREAM) is None


def test_the_account_probe_runs_in_the_folder_of_t3_and_a_seat_does_not(tmp_path, monkeypatch, capsys):
    """The page showed a fault for good, because T3 asks for the account outside the project folder."""
    project, other = tmp_path / "project", tmp_path / "t3"
    project.mkdir()
    other.mkdir()
    monkeypatch.chdir(other)
    monkeypatch.delenv("T3CODE_THREAD_ID", raising=False)
    calls = []
    monkeypatch.setattr(subprocess, "call", lambda argv, **_: calls.append(argv) or 0)
    seat_words = ["--stream", STREAM, "--sign-in", "a", "--claude", "/claude", "--t3", "/t3", "--project", str(project)]
    seat_words += ["--database", str(tmp_path / "store.db"), "--"]
    probe = ["--no-session-persistence", "--strict-mcp-config", "--settings", '{"disableAllHooks":true}']
    monkeypatch.setattr(sys, "argv", ["t3_code", *seat_words, *probe])
    assert t3_code.main() == 0
    assert calls == [["claude", *probe]]
    for words in (["--session-id", str(uuid4())], [*probe, "--model=m"], [*probe, f"--resume={uuid4()}"]):
        monkeypatch.setattr(sys, "argv", ["t3_code", *seat_words, *words])
        assert t3_code.main() == 2
        assert "works in its project folder" in capsys.readouterr().err
    assert len(calls) == 1


def test_hook_contract_and_unreadable_store(seat, monkeypatch, capsys, tmp_path):
    """The actual settings must deny missing, slow and crashed commands, and a bad store must exit 2."""
    gate, _ = seat
    lease = gate.start(THREAD, str(uuid4()))
    path = tmp_path / "invalid.db"
    path.write_bytes(b"not sqlite")
    required = checks(tmp_path / "hooks", hooks={"PreToolUse": [{"hooks": [{"type": "command", "command": "repo"}]}]})
    args = claude_args(["--settings", '{"hooks":{"PreToolUse":[]},"other":true}'], path, STREAM, required, [])
    settings = json.loads(args[args.index("--settings") + 1])
    assert settings["other"]
    assert settings["precomputeCompactionEnabled"] is False
    assert settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"] == "repo"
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
    assert t3_seat_gate.main([str(path), STREAM, str(required.folder), required.digest, t3_code.MODE]) == 2
    assert len(capsys.readouterr().err.splitlines()) == 1
    assert path.read_bytes() == b"not sqlite"


@pytest.mark.parametrize("change", ["edit", "remove", "mode", "add", "link"])
def test_gate_denies_after_a_change_of_the_repository_checks(seat, monkeypatch, tmp_path, change):
    """Claude ignores a hook whose script is gone, so the gate must notice for it."""
    gate, _ = seat
    lease = gate.start(THREAD, str(uuid4()))
    script = tmp_path / "hooks" / "guard.sh"
    script.parent.mkdir()
    script.write_text("exit 2")
    required = checks(script.parent)

    def ask() -> int:
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(hook(lease))))
        return t3_seat_gate.main(
            [str(gate.store.database.path), STREAM, str(required.folder), required.digest, t3_code.MODE]
        )

    for field, value in environment(lease).items():
        monkeypatch.setenv(field, value)
    monkeypatch.setattr(t3_seat_gate, "utc_now", lambda: NOW)
    assert ask() == 0
    if change == "edit":
        script.write_text("exit 0")
    elif change == "remove":
        script.unlink()
    elif change == "mode":
        script.chmod(0o700)
    elif change == "add":
        (script.parent / "more.sh").write_text("")
    else:
        script.unlink()
        script.symlink_to("/dev/null")
    assert ask() == 2


PLAN = {
    "agents_extensions/deployment.v1.json": json.dumps(
        {
            "providers": ["claude"],
            "sources": {"claude": {"path": "agents_extensions/claude", "required": True}},
            "preserve": [],
        }
    ),
}


@pytest.fixture
def project(tmp_path, monkeypatch):
    """A repository whose origin/main demands one check, and a planner that adds nothing of this release."""
    root = tmp_path / "project"
    root.mkdir()
    monkeypatch.setattr(plan, "release_inputs", lambda: (RELEASE, NO_RULES, "test"))

    def git(*args: str) -> str:
        identity = ("-c", "user.name=t", "-c", "user.email=t@localhost")
        return subprocess.run(
            ["git", "-C", str(root), *identity, *args], check=True, capture_output=True, text=True
        ).stdout

    def publish(command: str) -> None:
        hooks = {"PreToolUse": [{"hooks": [{"type": "command", "command": command}]}]}
        for name, text in {
            **PLAN,
            "agents_extensions/claude/settings.json": json.dumps({"hooks": hooks, "model": "other"}),
            "agents_extensions/claude/hooks/guard.sh": "#!/bin/sh\nexit 2\n",
        }.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        (root / "agents_extensions/claude/hooks/guard.sh").chmod(0o755)
        git("add", "-A")
        git("commit", "-qm", "checks")
        git("update-ref", "refs/remotes/origin/main", "HEAD")

    git("init", "-q")
    return root, publish


RELEASE = {"rules/core.md": plan.Output(b"core", 0o644, "fleet", "release:rules/core.md")}
NO_RULES = {
    "files": {"rules/core.md": {"targets": {}}},
    "provider_replacements": {},
    "claude_autoload_excludes": [],
    "required_hooks": {},
}
GUARD = '"$CLAUDE_PROJECT_DIR"/.claude/hooks/guard.sh'


def test_checks_come_from_origin_main_and_not_from_the_working_folder(project, tmp_path):
    """A seat can rewrite every file of its working folder, its local settings and its own branch."""
    root, publish = project
    publish(GUARD)
    (root / "agents_extensions/claude/hooks/guard.sh").write_text("#!/bin/sh\nexit 0\n")
    identity = ["-c", "user.name=t", "-c", "user.email=t@localhost"]
    subprocess.run(
        ["git", "-C", str(root), *identity, "commit", "-qam", "weaker, on the seat's own branch"], check=True
    )
    (root / "agents_extensions/claude/settings.json").write_text("{}")
    (root / ".claude").mkdir()
    (root / ".claude/settings.local.json").write_text('{"disableAllHooks": true}')
    settings, folder, digest = t3_hooks.read(root, tmp_path / "seat")
    (group,) = settings["hooks"]["PreToolUse"]
    command = group["hooks"][0]["command"]
    assert subprocess.run(["/bin/sh", "-c", command], check=False).returncode == 2
    assert command.startswith(str(folder)) and digest == t3_hooks.digest(folder)
    assert "model" not in settings


def test_a_new_set_replaces_the_old_one_and_a_damaged_one_is_repaired(project, tmp_path):
    """A damaged copy from an earlier start must not pass for the set that origin/main demands."""
    root, publish = project
    publish(GUARD)
    _, first, digest = t3_hooks.read(root, tmp_path / "seat")
    script = first / ".claude/hooks/guard.sh"
    script.chmod(0o755)
    script.write_text("exit 0")
    assert t3_hooks.read(root, tmp_path / "seat")[1:] == (first, digest)
    assert t3_hooks.digest(first) == digest
    publish(GUARD + " --strict; true " + GUARD)
    second = t3_hooks.read(root, tmp_path / "seat")[1]
    assert [item for item in (tmp_path / "seat").iterdir()] == [second] != [first]


@pytest.mark.parametrize("name", ["$CLAUDE_PROJECT_DIR", "${CLAUDE_PROJECT_DIR}"])
@pytest.mark.parametrize(
    "form", ["{}/.claude/hooks/guard.sh", '"{}"/.claude/hooks/guard.sh', '"{}/.claude/hooks/guard.sh"']
)
def test_every_way_of_quoting_a_check_runs_the_copy(project, tmp_path, name, form):
    """A quote lost in the move makes a command that the shell cannot run, and such a check blocks nothing."""
    root, publish = project
    publish(form.format(name))
    settings, folder, _ = t3_hooks.read(root, tmp_path / "a seat")
    command = settings["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    assert subprocess.run(["/bin/sh", "-c", command], check=False).returncode == 2
    assert shlex.split(command) == [str(folder / ".claude/hooks/guard.sh")]


@pytest.mark.parametrize("fault", ["unpublished", "elsewhere", "relative", "no-ref", "no-settings"])
def test_an_unreadable_hook_set_stops_the_start(project, tmp_path, fault):
    """A check that is not in Git, or no protected state at all, must be named and not skipped."""
    root, publish = project
    if fault != "no-ref":
        commands = {
            "unpublished": GUARD + "x",
            "elsewhere": '"$CLAUDE_PROJECT_DIR"/tools/guard.sh',
            "relative": ".claude/hooks/guard.sh",
        }
        publish(commands.get(fault, GUARD))
    if fault == "no-settings":
        for args in (["rm", "-qf", "agents_extensions/claude/settings.json"], ["commit", "-qm", "gone"]):
            subprocess.run(
                ["git", "-C", str(root), "-c", "user.name=t", "-c", "user.email=t@localhost", *args], check=True
            )
        subprocess.run(["git", "-C", str(root), "update-ref", "refs/remotes/origin/main", "HEAD"], check=True)
    with pytest.raises((t3_hooks.HookSetError, subprocess.CalledProcessError)) as refused:
        t3_hooks.read(root, tmp_path / "seat")
    if fault in ("unpublished", "elsewhere", "relative"):
        assert "guard.sh" in str(refused.value)


class Manager:
    """The two answers a proof needs: what systemd says and what the kernel says."""

    def __init__(self, unit: SeatUnit) -> None:
        self.unit, self.calls = unit, []
        self.facts = {
            "ActiveState": "inactive",
            "Job": "",
            "Result": "success",
            "MemoryMax": "1000",
            "InvocationID": "one",
        }
        self.on_stop = lambda: self.facts.update(ActiveState="inactive")

    def __call__(self, timeout: float, verb: str, *args: str) -> str:
        self.calls.append(verb)
        if verb == "show":
            names = args[-1].partition("=")[2].split(",")
            return "".join(f"{name}={self.facts[name]}\n" for name in names if name in self.facts)
        if verb == "stop":
            self.on_stop()
        elif verb == "reset-failed":
            self.facts.update(ActiveState="inactive", Result="success")
        return ""


@pytest.fixture
def manager(tmp_path, monkeypatch):
    unit = SeatUnit.of(STREAM, tmp_path / "store.db", 0.2, 0)
    fake = Manager(unit)
    monkeypatch.setattr(t3_unit, "systemctl", fake)
    return unit, fake


def test_a_late_start_finds_the_door_closed(manager, monkeypatch):
    """A request to systemd can outlive its launcher and arrive after the seat was judged empty."""
    unit, _ = manager
    line = f"0::/user.slice/{unit.name}\n"
    read = Path.read_text
    monkeypatch.setattr(
        Path, "read_text", lambda path, *a, **k: line if str(path) == "/proc/self/cgroup" else read(path, *a, **k)
    )
    monkeypatch.setenv("INVOCATION_ID", "one")
    late = unit._reserve()
    with pytest.raises(UnitError):
        unit._reserve()
    unit.end()
    with pytest.raises(UnitError):
        unit.enter(late)
    current = unit._reserve()
    with pytest.raises(UnitError):
        unit.enter(late)
    unit.enter(current)
    with pytest.raises(UnitError):
        unit.enter(current)
    unit.end()
    monkeypatch.setenv("INVOCATION_ID", "the launcher's own")
    with pytest.raises(UnitError, match="another start"):
        unit.enter(unit._reserve())
    monkeypatch.setenv("INVOCATION_ID", "one")
    line = "0::/user.slice/other.service\n"
    unit.end()
    with pytest.raises(UnitError):
        unit.enter(unit._reserve())


@pytest.mark.parametrize(
    "facts",
    [
        {"ActiveState": "active"},
        {"ActiveState": "activating"},
        {"ActiveState": "deactivating"},
        {"ActiveState": "inactive", "Job": "77"},
        {"ActiveState": ""},
        {"ActiveState": None},
        {"Job": None},
    ],
)
def test_any_other_answer_of_systemd_is_not_an_end(manager, facts):
    """A pending start, an unknown state or half an answer must never free the seat."""
    unit, fake = manager
    fake.on_stop = lambda: None
    for name, value in facts.items():
        if value is None:
            del fake.facts[name]
        else:
            fake.facts[name] = value
    with pytest.raises(UnitError):
        unit.end()


def test_the_kernel_must_agree_with_systemd(manager, tmp_path):
    """A manager that lost its table calls a running service inactive."""
    unit, fake = manager
    own = Path("/proc/self/cgroup").read_text().partition("0::")[2].splitlines()[0]
    boot = t3_unit._boot()
    unit._write(t3_unit.Start(4, "started", "one", boot, own))
    with pytest.raises(UnitError):
        unit.end()
    assert "stop" in fake.calls
    unit._write(t3_unit.Start(4, "started", "one", "an earlier boot", own))
    assert unit.end() == "success"
    unit._write(t3_unit.Start(4, "started", "one", boot, own + "/gone.service"))
    assert unit.end() == "success"


def test_a_failed_service_is_read_and_cleared(manager):
    """A failed service keeps its name, so the next start would be refused for ever."""
    unit, fake = manager
    fake.facts.update(ActiveState="failed", Result="oom-kill")
    assert unit.end() == "oom-kill"
    assert fake.facts["ActiveState"] == "inactive"


@pytest.mark.parametrize("record", ["", "[]", '{"number": 1}', '{"number": "1"}', '{"number": 1, "state": "free"}'])
def test_a_damaged_start_record_never_frees_the_seat(manager, record):
    unit, _ = manager
    (unit.folder / "start.json").write_text(record)
    with pytest.raises(UnitError):
        unit.end()
    with pytest.raises(UnitError):
        unit._reserve()


@pytest.mark.parametrize(("entered", "starts"), [(False, 2), (True, 1)])
def test_only_a_start_that_never_entered_is_repeated(manager, monkeypatch, entered, starts):
    """A late starter of a dead launcher holds the name for a moment. A Claude that ran must not run twice."""
    unit, fake = manager
    numbers = []

    class Refused:
        def __init__(self, argv, **_):
            numbers.append(int(argv[argv.index(str(unit.folder)) + 1]))
            if entered:
                unit._write(t3_unit.Start(numbers[-1], "started"))
            fake.facts["ActiveState"] = "failed"

        def poll(self):
            return 255

    monkeypatch.setattr(subprocess, "Popen", Refused)
    assert unit.run(["claude"], {}, sign_in="a", memory=1) == 255
    assert numbers == [1, 2][:starts]
    assert fake.calls.count("reset-failed") == starts - 1


@pytest.fixture
def launcher(manager, monkeypatch, product, project, tmp_path):
    """The command as the operator's wrapper runs it. Only the start of the service is caught, with its memory limit."""
    root, publish = project
    publish(GUARD)
    native = Native()
    native.now = datetime.now(UTC)
    native.turn(THREAD)
    SessionStreamDatabase(tmp_path / "store.db").connect().close()
    monkeypatch.setattr(t3_code, "_read_cli", lambda t3, project, *args: native.read(*args))
    monkeypatch.setenv("T3CODE_THREAD_ID", THREAD)
    started = []
    monkeypatch.setattr(SeatUnit, "run", lambda *_, memory, **__: started.append(memory) or 0)

    def run(folder: Path, *flag: str) -> int:
        argv = ["t3_code", "--stream", STREAM, "--database", str(tmp_path / "store.db"), "--t3", "/t3"]
        argv += ["--project", str(root), "--sign-in", "a", "--env", f"LU_PRODUCT_ROOT={product}", *flag]
        monkeypatch.setattr(sys, "argv", [*argv, "--claude", "/claude", "--", f"--session-id={uuid4()}"])
        monkeypatch.chdir(folder)
        return t3_code.main()

    return run, root, started


@pytest.mark.parametrize(("flag", "limit"), [([], 6144), (["--memory-mb", "2048"], 2048)])
def test_the_wrapper_can_lower_the_memory_of_one_seat(launcher, flag, limit):
    """A flag that is lost on the way would leave a small host with the packaged limit."""
    run, root, started = launcher
    assert run(root, *flag) == 0
    assert started == [limit]


def test_a_coordinator_starts_only_in_the_folder_that_its_checks_protect(launcher, tmp_path, capsys):
    """T3 can open a worktree for each conversation. From there Claude could write into the project unchecked."""
    run, root, started = launcher
    worktree = tmp_path / "worktree"
    subprocess.run(["git", "-C", str(root), "worktree", "add", "-q", "--detach", str(worktree), "HEAD"], check=True)
    for folder in (worktree, root / "agents_extensions"):
        assert run(folder) == 2
        assert "current checkout" in capsys.readouterr().err
    assert started == []
    (tmp_path / "link").symlink_to(root)
    assert run(root, "--project", str(tmp_path / "link")) == 0


@pytest.mark.parametrize("value", ["", "/nowhere"])
def test_a_seat_whose_rights_cannot_be_read_does_not_start(launcher, capsys, value):
    """Without the product the Sources tools were missing, and nobody was told."""
    run, root, started = launcher
    assert run(root, "--env", f"LU_PRODUCT_ROOT={value}") == 2
    assert "LU_PRODUCT_ROOT" in capsys.readouterr().err
    assert started == []


def test_seats_without_a_common_limit_do_not_start(manager, monkeypatch):
    """An uninstalled slice has no limit, and all seats together could take the server."""
    unit, fake = manager
    fake.facts["MemoryMax"] = "infinity"
    monkeypatch.setattr(subprocess, "Popen", lambda *a, **k: pytest.fail("started without a limit"))
    with pytest.raises(UnitError):
        unit.run(["claude"], {}, sign_in="a", memory=1)


def test_keeper_ends_an_orphan_and_leaves_a_living_launcher_alone(seat, manager, monkeypatch):
    """After a crash of the launcher nobody else notices a Claude that runs on without T3."""
    gate, _ = seat
    unit, fake = manager
    lease = gate.start(THREAD, str(uuid4()))
    fake.facts["ActiveState"] = "active"
    stop = Event()
    monkeypatch.setattr(stop, "wait", lambda _: True)
    with unit.admission(0):
        t3_code._keep(gate, unit, THREAD, stop)
    assert fake.facts["ActiveState"] == "active"
    assert gate.store.session_state(STREAM, lease.session_id) is SessionState.OPEN
    t3_code._keep(gate, unit, THREAD, stop)
    assert fake.facts["ActiveState"] == "inactive"
    assert gate.store.session_state(STREAM, lease.session_id) is SessionState.ROLLING


def test_a_coordinator_in_tmux_is_named_as_the_holder(seat):
    """Its instance name is no conversation ID. Reading it as one gave the reason "badly formed"."""
    gate, native = seat
    tmux(gate.store, native.now)
    with pytest.raises(LeaseConflictError, match="another conversation"):
        gate.admits(THREAD)


def test_another_conversation_is_refused_without_waiting_for_the_living_one(seat, manager, monkeypatch, tmp_path):
    """The living launcher holds admission for hours. A wait would hang T3 and then settle a seat of others."""
    gate, native = seat
    unit, fake = manager
    fake.facts["ActiveState"] = "active"
    other = f"mcp:{uuid4()}"
    native.turn(other)
    monkeypatch.setenv("T3CODE_THREAD_ID", other)
    leases = []

    def wait(_):
        # Both asked before either had the claim. The other one wins it during our first wait.
        assert not leases, "waited on after the seat was lost"
        leases.append(gate.start(THREAD, str(uuid4())))

    monkeypatch.setattr(t3_unit.time, "sleep", wait)
    with unit.admission(0), pytest.raises(LeaseConflictError, match="another conversation"):
        t3_code._launch(gate, unit, tmp_path, tmp_path, "a", {}, [f"--session-id={uuid4()}"])
    assert fake.facts["ActiveState"] == "active"
    assert gate.store.session_state(STREAM, leases[0].session_id) is SessionState.OPEN


def test_an_unproved_end_keeps_the_seat_and_tells_the_cto(seat, manager):
    gate, native = seat
    unit, fake = manager
    lease = gate.start(THREAD, str(uuid4()))
    fake.facts["ActiveState"] = "active"
    fake.on_stop = lambda: None
    with pytest.raises(UnitError):
        t3_code.settle(gate, unit)
    assert gate.store.session_state(STREAM, lease.session_id) is SessionState.OPEN
    assert [key for key, _ in native.alerts] == [lease.lease_id]


def test_a_seat_commits_under_the_name_of_every_other_claude(monkeypatch):
    """Git refused a coordinator's commit with "Author identity unknown"."""
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Chosen by T3")
    given = t3_code.seat_environment({"GIT_COMMITTER_NAME": "Chosen by the wrapper"})
    assert given["GIT_AUTHOR_NAME"] == "Claude" and given["GIT_AUTHOR_EMAIL"] == "claude@local.invalid"
    assert given["GIT_COMMITTER_NAME"] == "Chosen by the wrapper"


def test_the_seat_gets_the_host_values_of_a_coordinator_not_those_of_t3(manager, monkeypatch):
    """T3's service points at host files and a PATH of its own. With them a seat would work on trial copies."""
    unit, _ = manager
    monkeypatch.setenv("LU_PRODUCT_ROOT", "/t3/copies")
    monkeypatch.setenv("PATH", "/t3/bin:/usr/bin:/bin")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "/chosen/by/t3")
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/another/manager")
    own = dict([t3_code._pair("SESSION_EPIC=kubedojo"), t3_code._pair("FLEET_COMMS_ROOT=/mail=box")])
    calls = []

    class Done:
        def __init__(self, argv, env):
            calls.append((argv, env))
            unit._write(t3_unit.Start(1, "started"))

        def poll(self):
            return 0

    monkeypatch.setattr(subprocess, "Popen", Done)
    monkeypatch.setattr(subprocess, "run", lambda argv, env, **_: calls.append((argv, env)))
    unit.run(["claude"], t3_code.seat_environment(own), sign_in="a", memory=1)
    t3_code._alert(STREAM, own, "key", "text")
    for argv, env in calls:
        given = {item.partition("=")[2] for item in argv if item.startswith("--setenv=")}
        assert given >= own.keys() and given.isdisjoint({"LU_PRODUCT_ROOT", "PATH"})
        assert {name: env[name] for name in own} == own
    assert calls[0][1]["CLAUDE_CONFIG_DIR"] == "/chosen/by/t3"
    assert "DBUS_SESSION_BUS_ADDRESS" not in calls[0][1]
    assert "--setenv=CLAUDE_CONFIG_DIR" in calls[0][0]


@pytest.fixture
def end(seat, manager, monkeypatch, tmp_path):
    """The command as an operator calls it, with short waits and its mail caught."""
    mails = []
    policy = {**t3_code.timing(), "command_seconds": 0.2, "stop_seconds": 0, "end_seconds": 0}
    monkeypatch.setattr(t3_end, "timing", lambda: policy)
    monkeypatch.setattr(t3_end, "_alert", lambda stream, own, key, text, beside: mails.append((key, own, beside)))
    monkeypatch.setattr(t3_end, "systemctl", manager[1])
    monkeypatch.setattr(t3_end, "product_root", lambda: tmp_path)
    monkeypatch.setenv(driver_lanes.LOCAL_ENV, str(tmp_path / "no-local-lanes.json"))

    def run(*args: str) -> int:
        monkeypatch.setattr(sys, "argv", ["t3_end", STREAM, "--database", str(tmp_path / "store.db"), *args])
        return t3_end.main()

    return run, mails


def test_an_ended_seat_is_free_for_tmux_and_closed_for_t3(end, seat, manager, monkeypatch, capsys, tmp_path):
    """T3 Code would otherwise start the turn again and win the claim before the old launcher."""
    run, mails = end
    gate, native = seat
    unit, fake = manager
    gate.start(THREAD, str(uuid4()))
    native.rows.clear()  # T3 Code is dead: any question to it fails
    fake.facts["ActiveState"] = "active"
    for _ in range(2):
        assert run("--lane", "kube-dojo") == 0
    assert fake.facts["ActiveState"] == "inactive"
    said = capsys.readouterr().out
    assert "tmux new-session -d -s kube-dojo" in said and "NEWEST HANDOFF" in said
    assert mails == []
    monkeypatch.setenv("T3CODE_THREAD_ID", THREAD)
    with pytest.raises(UnitError, match="ended by hand"):
        t3_code._launch(gate, unit, tmp_path, tmp_path, "a", {}, [f"--session-id={uuid4()}"])
    tmux(gate.store, native.now)
    # An unlucky second call must not take the claim of the coordinator that runs in tmux by now.
    assert run("--lane", "kube-dojo") == 0
    assert gate.store.lease_projection(STREAM)[1] == "active"
    assert run("--open") == 0
    unit.refuse_barred()


def test_ending_waits_for_a_living_launcher(end, seat, manager, monkeypatch):
    """Only the stop of its service makes a launcher let go, so the stop cannot wait for the launcher."""
    run, _ = end
    gate, _ = seat
    unit, fake = manager
    gate.start(THREAD, str(uuid4()))
    launcher = unit.admission(0)
    launcher.__enter__()
    fake.facts["ActiveState"] = "active"

    def stop():
        fake.facts["ActiveState"] = "inactive"
        launcher.__exit__(None, None, None)

    fake.on_stop = stop
    assert run("--lane", "kube-dojo") == 0
    assert gate.store.lease_projection(STREAM)[1] == "released"


@pytest.mark.parametrize("between", [False, True])
def test_a_seat_that_cannot_be_proved_ended_keeps_its_claim_and_is_reported(end, seat, manager, capsys, between):
    """Between two turns the store alone would release the claim, whatever still runs."""
    run, mails = end
    gate, _ = seat
    unit, fake = manager
    lease = gate.start(THREAD, str(uuid4()))
    if between:
        gate.drained(lease)
        lease = gate.store.lease_projection(STREAM)[0]
    fake.facts["ActiveState"] = "active"
    fake.on_stop = lambda: None
    assert run("--lane", "kube-dojo", "--env", "A=b") == 3
    assert gate.store.lease_projection(STREAM) == (lease, "active")
    assert mails == [(f"end-{lease.lease_id}", {"A": "b"}, False)]
    assert "tmux" not in capsys.readouterr().out
    with pytest.raises(UnitError, match="ended by hand"):
        unit.refuse_barred()


def test_a_hanging_user_manager_is_reported_within_the_limit(end, seat, monkeypatch):
    """A try that begins just before the limit takes minutes, and nobody would hear of it in time."""
    run, mails = end
    seat[0].start(THREAD, str(uuid4()))
    policy = t3_code.timing()
    monkeypatch.setattr(t3_end, "timing", lambda: policy)
    clock = [0.0]

    def hang(timeout: float, *_: str) -> str:
        clock[0] += timeout
        raise UnitError("no answer from the user manager")

    def pause() -> None:
        clock[0] += 0.05

    for module in (t3_end, t3_unit):
        monkeypatch.setattr(module, "systemctl", hang)
        monkeypatch.setattr(module, "_pause", pause)
    monkeypatch.setattr(t3_unit.time, "monotonic", lambda: clock[0])
    assert run("--lane", "kube-dojo") == 3
    assert len(mails) == 1
    assert policy["end_seconds"] / 2 < clock[0] <= policy["end_seconds"] - policy["command_seconds"]


def test_a_store_without_this_seat_is_not_an_ended_seat(end, seat, manager, tmp_path):
    """A mistyped store has no claim to release. Success there would leave the real seat open and claimed."""
    run, mails = end
    unit, fake = manager
    fake.facts["ActiveState"] = "active"
    for name in ("store.db", "nowhere.db"):
        with pytest.raises(SystemExit) as refused:
            run("--lane", "kube-dojo", "--database", str(tmp_path / name))
        assert refused.value.code == 2
    assert fake.facts["ActiveState"] == "active" and mails == []
    unit.refuse_barred()


def test_a_damaged_store_stops_the_seat_but_proves_nothing(end, seat, manager, tmp_path):
    """The report must not need the store that has just failed."""
    run, mails = end
    _, fake = manager
    fake.facts["ActiveState"] = "active"
    damaged = tmp_path / "damaged.db"
    damaged.write_bytes(b"no database" * 1000)
    assert run("--lane", "kube-dojo", "--database", str(damaged)) == 3
    assert fake.facts["ActiveState"] == "inactive"
    assert len(mails) == 1


def test_a_wrong_lane_ends_nothing(end, seat, manager):
    """The seat would be gone and nobody would know how to start the coordinator again."""
    run, mails = end
    unit, fake = manager
    lease = seat[0].start(THREAD, str(uuid4()))
    fake.facts["ActiveState"] = "active"
    with pytest.raises(SystemExit) as refused:
        run("--lane", "nobody")
    assert refused.value.code == 2
    assert fake.facts["ActiveState"] == "active" and mails == []
    assert seat[0].store.lease_projection(STREAM) == (lease, "active")
    unit.refuse_barred()


def test_a_coordinator_without_a_lane_gets_its_own_way_back(end, seat, manager, monkeypatch, capsys):
    """Coordinators that the dispatcher starts have no lane. A refusal would leave them without a way out of T3 Code."""
    run, _ = end
    _, fake = manager
    seat[0].start(THREAD, str(uuid4()))
    fake.facts["ActiveState"] = "active"
    monkeypatch.setattr(t3_end, "old_start", lambda _: pytest.fail("the lane register was asked"))
    text = "dispatch --stream epic:491 --note '$HOME/{note}'\n  second line"
    assert run("--way-back", text) == 0
    assert fake.facts["ActiveState"] == "inactive"
    assert seat[0].store.lease_projection(STREAM)[1] == "released"
    assert capsys.readouterr().out.endswith(f":\n{text}\n")


@pytest.mark.parametrize(
    "args",
    [
        (),
        ("--way-back", ""),
        ("--way-back", " \n"),
        ("--way-back", "x", "--lane", "kube-dojo"),
        ("--way-back", "x", "--open"),
    ],
)
def test_an_unclear_order_ends_nothing(end, seat, manager, args):
    """The seat would be gone and nobody would know how to start the coordinator again."""
    run, mails = end
    unit, fake = manager
    lease = seat[0].start(THREAD, str(uuid4()))
    fake.facts["ActiveState"] = "active"
    with pytest.raises(SystemExit) as refused:
        run(*args)
    assert refused.value.code == 2
    assert fake.facts["ActiveState"] == "active" and mails == []
    assert seat[0].store.lease_projection(STREAM) == (lease, "active")
    unit.refuse_barred()


def test_a_malformed_seat_name_is_a_wrong_argument(end, monkeypatch, tmp_path):
    SessionStreamDatabase(tmp_path / "store.db").connect().close()
    monkeypatch.setattr(sys, "argv", ["t3_end", "491", "--database", str(tmp_path / "store.db"), "--way-back", "x"])
    with pytest.raises(SystemExit) as refused:
        t3_end.main()
    assert refused.value.code == 2


def test_unreadable_lane_data_does_not_stop_the_way_back(end, seat, monkeypatch, capsys, tmp_path):
    run, _ = end
    seat[0].start(THREAD, str(uuid4()))
    (tmp_path / "lanes.json").write_text("{")
    monkeypatch.setenv(driver_lanes.LOCAL_ENV, str(tmp_path / "lanes.json"))
    assert run("--lane", "kube-dojo") == 0
    assert seat[0].store.lease_projection(STREAM)[1] == "released"
    assert "lane data cannot be read" in capsys.readouterr().out


ACCOUNT_A, ACCOUNT_B = str(UUID(int=1)), str(UUID(int=2))


@pytest.mark.parametrize(
    ("label", "folder", "account", "allowed"),
    [
        ("a", None, ACCOUNT_A, True),
        ("a", None, ACCOUNT_B, False),
        ("a", "second", ACCOUNT_B, False),
        ("b", "second", ACCOUNT_B, True),
        ("b", "second", ACCOUNT_A, False),
        ("b", None, ACCOUNT_B, False),
        ("b", "third", ACCOUNT_B, False),
        ("c", None, ACCOUNT_A, False),
    ],
)
def test_only_the_named_sign_in_starts(tmp_path, monkeypatch, label, folder, account, allowed):
    """Both the folder and the account in it must be the named one. A person can sign in anew in a right folder."""
    monkeypatch.setenv("HOME", str(tmp_path))
    accounts = tmp_path / "accounts.json"
    second = {"config_dir": str(tmp_path / "second"), "account_uuid": ACCOUNT_B}
    accounts.write_text(json.dumps({"schema_version": 1, "accounts": {"b": second}}))
    accounts.chmod(0o600)
    env = {"LU_CLAUDE_ACCOUNTS_FILE": str(accounts)}
    monkeypatch.setenv("LU_CLAUDE_ACCOUNTS_FILE", str(accounts))
    for name in (".claude", "second", "third"):
        (tmp_path / name).mkdir()
        (tmp_path / name / ".credentials.json").write_text("{}")
    if folder:
        env["CLAUDE_CONFIG_DIR"] = str(tmp_path / folder)
    config = (tmp_path / folder if folder else tmp_path) / ".claude.json"
    config.write_text(json.dumps({"oauthAccount": {"accountUuid": account}}))
    config.chmod(0o600)
    if allowed:
        t3_start.check(label, env)
        with pytest.raises(t3_start.WrongSignIn):
            t3_start.check(label, {**env, "ANTHROPIC_API_KEY": "x"})
    else:
        with pytest.raises(t3_start.WrongSignIn):
            t3_start.check(label, env)


CTO_STREAM = "epic:10453"
BYPASS = "--dangerously-skip-permissions"


@pytest.fixture
def cto_folder(tmp_path, cto_monitor, configured_roots, monkeypatch):  # noqa: F811 - fixtures
    """An invented host that starts its CTO as ours do, in a deployed folder outside Git."""
    launch, deploy, workspace, account = _installed_cto_launch(tmp_path, cto_monitor)
    # The helper keeps its launcher, environment and host to itself.
    kept = {
        name: cell.cell_contents
        for call in (launch, deploy)
        for name, cell in zip(call.__code__.co_freevars, call.__closure__, strict=True)
    }
    env, layout, launcher = kept["env"], kept["layout"], kept["wrapper"]
    trusted = {"hasCompletedOnboarding": True, "projects": {str(workspace): {"hasTrustDialogAccepted": True}}}
    (account / ".claude.json").write_text(json.dumps(trusted))
    (account / ".credentials.json").write_text("{}")
    agent = workspace / "agents_extensions/claude/agents/cto.md"
    agent.parent.mkdir()
    agent.write_text("---\nname: cto\ndescription: Leads.\n---\nLead the fleet.\n")
    deploy()
    config = tmp_path / "cto-config"
    config.mkdir()
    (config / "CTO-ROLE-PROMPT.txt").write_text("The role of this host.\n")
    profile = tmp_path / "profile"
    profile.write_text(f"export LU_FLEET_REPO_SELECTOR_FILE={layout.data['selector_file']}\n")
    _render_workspace_template(
        tmp_path / "starter",
        **{name: str(workspace if name == "REPO" else account) for name in ("REPO", "ACCOUNT_A", "ACCOUNT_B")},
        **{"CFG": str(config), "LAUNCHER": str(launcher), "SELECTOR_PROFILE": str(profile)},
        **{"MODEL": "unused", "EFFORT": "max", "KICK": "Begin with the inbox."},
    )
    layout.data["cto"] |= {
        "workspace": str(workspace),
        "starter": str(tmp_path / "starter"),
        "config_dir": str(config),
    }
    layout.write()
    # Our user manager has no value of the host. The start itself must bring them.
    missing = ("LC_WORKSPACE_ROOT", "CLAUDE_CONFIG_DIR", "LU_CTO_INVOCATION", "LU_PYTHON", "LU_STATE_ROOT")
    missing += ("LU_PRIMARY_REPO_ROOT", "LU_PRODUCT_ROOT", "FAKE_CTO_PANE")
    manager = {key: value for key, value in env.items() if key not in missing}

    def beside(command, project, own):
        return subprocess.run(
            command, cwd=project, env={**manager, **own}, capture_output=True, timeout=60, check=False
        )

    monkeypatch.setattr(t3_code, "_beside", beside)
    monkeypatch.setattr(repo_root, "machinery_path", lambda name: launcher.parent / name)
    return workspace, manager, launcher


def old_start(tmp_path: Path, manager: dict[str, str], launcher: Path) -> tuple[dict[str, str], list[str]]:
    """The environment and the words that the CTO service gives to Claude, taken from a stand-in for Claude."""
    dump = tmp_path / "dump"
    (tmp_path / "scope-bin/claude").write_text(
        """#!/bin/sh\nif [ "$1" = auth ]; then echo '{"loggedIn": true}'; exit; fi\n"""
        f"{{ /usr/bin/env -0; printf '@@\\0'; printf '%s\\0' \"$@\"; }} > {dump}\n"
    )
    (tmp_path / "scope-bin/logger").write_text("#!/bin/sh\n")
    (tmp_path / "scope-bin/logger").chmod(0o755)
    policy = cto_start_policy(tmp_path / "starter")
    env = {**manager, **{key: value for key, value in policy.items() if not key.startswith("ACCOUNT_")}}
    env |= hook_environment(load_host_context(env=env))
    env |= {"CLAUDE_CONFIG_DIR": policy["ACCOUNT_A"], "TERM": "tmux-256color", "COLORTERM": "truecolor"}
    env["LU_CTO_INVOCATION"] = "1234567890abcdef" * 2  # what the stand-in for systemd answers
    # The launcher asks for the terminal's process as its parent. This shell becomes it.
    pane = ["bash", "-c", 'export FAKE_CTO_PANE=$$; exec bash --noprofile --norc -c "$@"', "pane"]
    ran = subprocess.run(
        [*pane, cto_service._PANE, "cto", str(launcher.parent), "claude", "a"],
        cwd=policy["REPO"], env=env, capture_output=True, text=True, timeout=60, check=False,
    )  # fmt: skip
    assert ran.returncode == 0, ran.stdout + ran.stderr
    pairs, words = dump.read_text().split("@@\0")
    found = dict(pair.split("=", 1) for pair in pairs.split("\0")[:-1])
    del found["FAKE_CTO_PANE"]  # belongs to the stand-in for tmux
    return found, words.split("\0")[:-1]


class Service:
    """Takes what the launcher would give to systemd."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self.given: tuple = ()
        folder.mkdir()

    def admission(self, *_):
        return nullcontext()

    def refuse_barred(self) -> None:
        pass

    def end(self) -> str:
        return "success"

    def run(self, command, env, **_) -> int:
        self.given = command, env
        return 0


CLAIM = "each start has a claim of its own"
TMUX_CLAIM = "a value of the tmux launcher's claim. The seat's gate reads the store at each tool"
SCOPE = "belongs to the scope of the tmux start. The seat has its own service"
TERMINAL = "belongs to the tmux terminal and its service"
SHELL = "set by each shell or service for itself"
# Everything in which the seat differs from the old start, and why. A new difference fails the test.
SEAT_DIFFERS = {
    **dict.fromkeys(("SESSION_STREAM_SESSION_ID", "SESSION_STREAM_LEASE_ID", "SESSION_STREAM_INSTANCE_ID"), CLAIM),
    **dict.fromkeys(("SESSION_STREAM_HARNESS", "SESSION_STREAM_TASK_ID", "SESSION_STREAM_HOLDER_KIND"), CLAIM),
    **dict.fromkeys(("SESSION_STREAM_VERSION", "SESSION_STREAM_PROCESS_ID", "SESSION_STREAM_TTL_SECONDS"), TMUX_CLAIM),
    **dict.fromkeys(("SESSION_STREAM_EXPIRES_AT", "SESSION_STREAM_HEARTBEAT_AT"), TMUX_CLAIM),
    **dict.fromkeys(("SESSION_SUPERVISOR_CAPSULE_PATH", "LU_MONITOR_HOST_ID"), TMUX_CLAIM),
    **dict.fromkeys(("LU_DRIVER_SCOPE_PID", "LU_DRIVER_SCOPE_UNIT", "PYTEST_XDIST_AUTO_NUM_WORKERS"), SCOPE),
    **dict.fromkeys(("LU_CTO_INVOCATION", "TERM", "COLORTERM"), TERMINAL),
    **dict.fromkeys(("XDG_RUNTIME_DIR", "PWD", "OLDPWD", "SHLVL", "_"), SHELL),
    "PATH": "the folder of our commands stands in it once instead of twice",
    "T3CODE_THREAD_ID": "names the conversation for T3 Code's own commands",
    "FROM_T3": "stands for what else T3 Code sets",
}


def test_the_cto_seat_starts_as_the_old_launcher_starts_it(cto_folder, seat, tmp_path, monkeypatch):
    """Whatever the old start gives to Claude and the seat silently leaves out changes how the CTO works."""
    workspace, manager, launcher = cto_folder
    old, words = old_start(tmp_path, manager, launcher)
    model, effort, rules, prompt = (words[i] for i in (1, 3, 8, 9))
    assert words == [
        "--model",
        model,
        "--effort",
        "max",
        "--agent",
        "cto",
        BYPASS,
        "--append-system-prompt",
        rules,
        prompt,
    ]
    assert rules.startswith("<rules-core ") and rules.endswith("The role of this host.")
    assert "Begin with the inbox." in prompt

    gate, _ = seat
    unit = Service(tmp_path / "unit")
    # T3 Code's service has an environment of its own. The old launcher removes a foreign address.
    for key in os.environ.keys() - {"HOME", "PATH", "TMPDIR"}:
        monkeypatch.delenv(key)
    monkeypatch.setenv("HOME", manager["HOME"])
    monkeypatch.setenv("TMPDIR", manager["TMPDIR"])
    monkeypatch.setenv("T3CODE_THREAD_ID", THREAD)
    monkeypatch.setenv("FROM_T3", "1")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", old["CLAUDE_CONFIG_DIR"])  # from T3's provider instance
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://foreign.invalid")
    t3_words = ["--output-format", "stream-json", "--model=page", "--effort", "low", "--append-system-prompt", "T3"]
    t3_words += ["--settings", '{"env":{"ANTHROPIC_BASE_URL":"https://foreign.invalid"}}']
    t3_words += ["--permission-mode=plan", "--setting-sources=user,project,local", f"--session-id={uuid4()}"]
    status = t3_code._launch(
        replace(gate, stream=CTO_STREAM), unit, Path("/claude"), workspace, "a", {}, t3_words, None, "cto"
    )
    assert status == 0
    command, new = unit.given

    # The environment, key by key: that of the user manager under what the launcher gives, as in the real service.
    names = {key for key in new if not t3_unit._CALLER_ONLY.fullmatch(key)}
    manager = {key: value for key, value in manager.items() if key not in t3_unit.SIGN_IN_VARIABLES}
    seen = {key: value for key, value in {**manager, **{key: new[key] for key in names}}.items() if value}
    old = {key: value for key, value in old.items() if value}
    differs = {key for key in old.keys() | seen.keys() if old.get(key) != seen.get(key)}
    assert differs | {key for key, reason in SEAT_DIFFERS.items() if reason == SHELL} == set(SEAT_DIFFERS)
    assert "ANTHROPIC_BASE_URL" not in seen
    assert old["SESSION_STREAM_ID"] == seen["SESSION_STREAM_ID"] == CTO_STREAM
    assert (old["SESSION_STREAM_HARNESS"], seen["SESSION_STREAM_HARNESS"]) == ("claude-code", "t3-code")
    assert list(dict.fromkeys(old["PATH"].split(":"))) == new["PATH"].split(":")

    # The arguments. T3's own choice of model, effort, prompt and rights is gone.
    settings = json.loads(command.pop(command.index("--settings") + 1))
    assert settings["env"] == {}
    agents = json.loads(next(word for word in command if word.startswith("--agents=")).partition("=")[2])
    words = [word for word in command if not word.startswith(("--agents=", "--session-id="))]
    assert words[words.index("/claude") :] == [
        *("/claude", "--output-format", "stream-json", f"--model={model}", f"--effort={effort}", "--agent=cto", BYPASS),
        "--disallowedTools=mcp__t3-code",
        "--setting-sources=user,project",
        *t3_code.QUESTIONS,
        "--settings",
    ]
    # T3 Code gets questions of this lane and nothing else, so its page can decide no right.
    assert words[: words.index("/claude")][-2:] == ["lu_machinery.hooks.t3_seat_gate", t3_code.ONLY_QUESTIONS]
    # T3 replaces an added system prompt and Claude ignores a prompt argument there, so the agent carries both.
    text = agents["cto"].pop("prompt")
    assert agents == {"cto": {"description": "Leads."}}
    assert text.startswith("Lead the fleet.") and rules in text and text.endswith(prompt)
    # The hooks come from the folder, as before. The launcher adds the gate for the lane's mode and nothing else.
    assert settings["disableAllHooks"] is False
    assert settings["hooks"].keys() == {"UserPromptSubmit", "PreToolUse"}
    for groups in settings["hooks"].values():
        ((hook_command,),) = [group["hooks"] for group in groups]
        assert shlex.split(hook_command["command"])[-1] == "bypassPermissions"


def test_only_the_cto_lane_can_ask_with_buttons(launcher, monkeypatch):
    """The prompt tool in another seat would show T3's permission cards there, or offer tools that the seat never had."""
    run, root, _ = launcher
    given = []
    monkeypatch.setattr(SeatUnit, "run", lambda _, command, *__, **___: given.append(command) or 0)
    assert run(root) == 0
    ((claude, *words),) = given
    assert claude == "/claude"
    assert not {*t3_code.QUESTIONS, "--permission-prompt-tool"} & set(words)


# A stand-in for Claude. It asks three things at once, says a line that only speaks of asking, and reports the answers.
ASKING = """
import json, sys
def ask(number, tool):
    request = {"subtype": "can_use_tool", "tool_name": tool, "input": {"questions": []}}
    print(json.dumps({"type": "control_request", "request_id": number, "request": request}), flush=True)
print(json.dumps({"type": "assistant", "text": "can_use_tool"}), flush=True)
for number, tool in (("1", "Bash"), ("2", "AskUserQuestion"), ("3", "ExitPlanMode")):
    ask(number, tool)
seen = sorted((json.loads(sys.stdin.readline())["response"] for _ in range(3)), key=lambda item: item["request_id"])
print(json.dumps({"type": "result", "answers": [item["response"]["behavior"] for item in seen]}), flush=True)
sys.exit(7)
"""


def only_questions(program: str) -> subprocess.Popen:
    words = ["-I", "-m", "lu_machinery.hooks.t3_seat_gate", t3_code.ONLY_QUESTIONS, sys.executable, "-c", program]
    started = subprocess.Popen([sys.executable, *words], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    limit = Timer(30, started.kill)
    limit.daemon = True
    limit.start()
    return started


def test_only_questions_reach_the_page_and_permissions_are_refused_before_it():
    """A permission card on the page would let a click decide what the lane decides today."""
    seat_process = only_questions(ASKING)
    shown = [json.loads(seat_process.stdout.readline()) for _ in range(2)]
    assert [item.get("request", {}).get("tool_name") for item in shown] == [None, "AskUserQuestion"]
    # T3 Code answers late and keeps the line open, as it does for a whole conversation.
    answer = {"subtype": "success", "request_id": "2", "response": {"behavior": "allow"}}
    seat_process.stdin.write(json.dumps({"type": "control_response", "response": answer}).encode() + b"\n")
    seat_process.stdin.flush()
    rest = seat_process.stdout.read().splitlines()
    assert [json.loads(line) for line in rest] == [{"type": "result", "answers": ["deny", "allow", "deny"]}]
    assert seat_process.wait(30) == 7
    seat_process.stdin.close()


def test_a_stop_before_claude_is_there_starts_no_claude():
    """The service signals only the processes that it finds. A Claude started after that would work on."""
    program = """
import os, signal, subprocess, sys
from lu_machinery.hooks import t3_seat_gate
start = subprocess.Popen
def late(*args, **kwargs):
    os.kill(os.getpid(), signal.SIGTERM)
    return start(*args, **kwargs)
subprocess.Popen = late
t3_seat_gate.only_questions([sys.executable, "-c", "print('started')"])
"""
    ran = subprocess.run([sys.executable, "-I", "-c", program], stdin=subprocess.DEVNULL, capture_output=True, timeout=30, check=False)
    assert (ran.returncode, ran.stdout) == (-signal.SIGTERM, b"")


def test_a_last_line_that_is_read_late_arrives_whole():
    """Claude's result can be larger than a pipe, and its end must not cut the line."""
    program = """
from lu_machinery.hooks import t3_seat_gate
import sys
t3_seat_gate.timing = lambda: {"command_seconds": 0.2}
t3_seat_gate.only_questions([sys.executable, "-c", "print('x' * 300000)"])
"""
    seat_process = subprocess.Popen([sys.executable, "-I", "-c", program], stdin=subprocess.PIPE, stdout=subprocess.PIPE)
    with pytest.raises(subprocess.TimeoutExpired):
        seat_process.wait(3)
    assert len(seat_process.stdout.read()) == 300001
    assert seat_process.wait(30) == 0
    seat_process.stdin.close()


def test_a_request_that_cannot_be_read_ends_the_seat():
    """Passed on, it would be a card. Dropped, it would hold the turn for ever."""
    request = """{"type": "control_request", "request_id": "1", "request": {"subtype": "can_use_tool"}}"""
    seat_process = only_questions(f"print({request!r}, flush=True)\nimport signal; signal.pause()")
    assert seat_process.stdout.read() == b""
    assert seat_process.wait(30) == 128 + signal.SIGTERM
    seat_process.stdin.close()


def test_claude_ends_before_the_program_around_it():
    """A stop that ended the outer program first would cut off what Claude still writes."""
    program = "import signal, sys\nsignal.signal(signal.SIGTERM, lambda *_: (print('last', flush=True), sys.exit(3)))\n"
    seat_process = only_questions(program + "print('up', flush=True)\nwhile True: signal.pause()")
    assert seat_process.stdout.readline() == b"up\n"
    seat_process.send_signal(signal.SIGTERM)
    (child,) = Path(f"/proc/{seat_process.pid}/task/{seat_process.pid}/children").read_text().split()
    os.kill(int(child), signal.SIGTERM)
    assert seat_process.stdout.read() == b"last\n"
    assert seat_process.wait(30) == 3
    seat_process.stdin.close()


def test_a_changed_folder_or_one_inside_git_starts_no_cto(cto_folder, tmp_path):
    """The old launcher trusts the folder's hooks and texts only while they equal their deployment."""
    workspace, _, _ = cto_folder

    def start():
        return t3_code.lane_start("cto", CTO_STREAM, workspace, tmp_path, {}, {}, "a")

    settings = workspace / ".claude/settings.json"
    before = settings.stat().st_mode & 0o777
    settings.chmod(0o666)
    with pytest.raises(UnitError, match="differs from its deployment"):
        start()
    settings.chmod(before)
    for place in (workspace.parent, workspace):
        (place / ".git").mkdir()
        with pytest.raises(UnitError, match=r"CTO start cannot be read|differs from its deployment"):
            start()
        (place / ".git").rmdir()
    assert start().agent == "cto"


# A byte copy of the role file that we deploy for the CTO, from learn-ukrainian.github.io at
# cf224d029ce97ea5b91a7751ef1ebbe9cefe9641 (.github/product-consumer.pin).
CTO_ROLE = Path(__file__).parents[1] / "fixtures/product_tree/agents_extensions/shared/agents/cto.md"


def _agent_of(text: str) -> dict:
    """The agent that Claude gets in --agents for a role file with this text."""
    start = t3_code.LaneStart("m", "high", "Rules.", "cto", text, (BYPASS,), "Go.", {})
    (word,) = [word for word in start.options() if word.startswith("--agents=")]
    return json.loads(word.partition("=")[2])["cto"]


def test_the_deployed_cto_role_has_the_types_that_claude_takes():
    """Claude ends at once when a list field of --agents is a text. The deployed file says ``tools: "*"``."""
    agent = _agent_of(CTO_ROLE.read_text())
    lists = {key for key in agent if key in ("tools", "disallowedTools", "skills", "mcpServers")}
    assert {"tools", "skills"} <= lists
    for key, value in agent.items():
        if key in lists:
            assert isinstance(value, list) and all(isinstance(item, str) for item in value), key
        else:
            assert isinstance(value, str), key
    assert agent["tools"] == ["*"]


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ('tools: "*"', {"tools": ["*"]}),
        # Claude splits an entry of these two lists itself, with brackets.
        ("tools: Read, Bash", {"tools": ["Read, Bash"]}),
        ("disallowedTools: Bash(git log:*, x), Read", {"disallowedTools": ["Bash(git log:*, x), Read"]}),
        ("tools: [Read, Bash]", {"tools": ["Read", "Bash"]}),
        ("tools: []", {"tools": []}),
        # It does not split an entry of this one.
        ("skills: cto, verify", {"skills": ["cto", "verify"]}),
        ("skills: cto verify", {"skills": ["cto", "verify"]}),
        ("mcpServers: [sources, {own: {command: x}}]", {"mcpServers": ["sources", {"own": {"command": "x"}}]}),
        ("maxTurns: 5", {"maxTurns": 5}),
        ("background: true", {"background": True}),
        ("model: m", {"model": "m"}),
    ],
)
def test_a_field_of_the_role_keeps_its_meaning(line, expected):
    """A text in a list field becomes a list that Claude reads as it reads the text in a file."""
    agent = _agent_of(f"---\nname: cto\ndescription: x\n{line}\n---\nLead.\n")
    del agent["prompt"]
    assert agent == {"description": "x"} | expected


def test_a_role_without_list_fields_gets_none():
    """An added empty list would take every tool away."""
    assert _agent_of("---\nname: cto\ndescription: x\n---\nLead.\n").keys() == {"description", "prompt"}


@pytest.mark.parametrize(
    ("line", "field", "kind"),
    [
        ("tools: 5", "tools", "int"),
        ("tools:", "tools", "NoneType"),
        ("tools: {Read: true}", "tools", "dict"),
        ("tools: [Read, 5]", "tools", "int"),
        ("skills: true", "skills", "bool"),
        ("mcpServers: sources", "mcpServers", "str"),
        ("model: 5", "model", "int"),
        ("model: [m]", "model", "list"),
        ("maxTurns: true", "maxTurns", "bool"),
        ("futureField: x", "futureField", "str"),
    ],
)
def test_a_role_with_an_unknown_type_is_refused_by_name(line, field, kind):
    """Claude would end without a seat, or drop the field. The refusal names both, and no value of the role."""
    with pytest.raises(T3ReadError, match=rf"field {field} with the type .*\b{kind}\b"):
        _agent_of(f"---\nname: cto\ndescription: x\n{line}\n---\nLead.\n")


RULES = "<rules-core seat=core>...</rules-core>\n\nRole."
WORDS = ["claude", "--model", "m", "--effort", "high", "--agent", "cto", BYPASS, "--append-system-prompt", RULES, "Go."]


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({}, None),
        ({"own": {"LANE": "1"}}, None),
        ({"own": {"LANE": "2"}}, "Leave it out"),
        ({"own": {"HOST": "2"}}, "Leave it out"),
        ({"own": {"GONE": "1"}}, "Leave it out"),
        ({"stream": "epic:1"}, "for this stream"),
        ({"status": 1}, "for this stream"),
        ({"folder": "/another"}, "not the folder"),
        ({"launcher": "/another"}, "not the folder"),
        ({"words": [word for word in WORDS if word != BYPASS]}, "another form"),
        ({"words": [*WORDS[:-1], "--add-dir=/", "Go."]}, "another form"),
        ({"words": [*WORDS[:-3], "Go."]}, "another form"),
        ({"words": [*WORDS[:-2], "Role.", "Go."]}, "another form"),
    ],
)
def test_only_the_known_form_of_the_old_start_is_repeated(tmp_path, monkeypatch, change, reason):
    """A start that changed its arguments or its folder would give a CTO without a part of them."""
    (tmp_path / ".claude/agents").mkdir(parents=True)
    (tmp_path / ".claude/agents/cto.md").write_text("---\nname: cto\ndescription: x\n---\nLead.\n")
    launcher = str(repo_root.machinery_path("start-claude-cto.sh"))
    policy = {"REPO": str(tmp_path), "LAUNCHER": launcher, "ACCOUNT_A": "/a"} | (
        {"LAUNCHER": change["launcher"]} if "launcher" in change else {}
    )
    host = json.dumps([change.get("folder", str(tmp_path)), {"HOST": "1"}, policy]).encode()
    words = "".join(f"{word}\0" for word in change.get("words", WORDS))
    said = f"GONE=1\0A=1\0@@seat@@{words}@@seat@@A=1\0LANE=1\0HOST=1\0"
    noted = f"would claim lease stream={change.get('stream', CTO_STREAM)} "

    def beside(command, project, own):
        if command[0] != "bash":
            return subprocess.CompletedProcess(command, 0, host, b"")
        return subprocess.CompletedProcess(command, change.get("status", 0), said.encode(), noted.encode())

    monkeypatch.setattr(t3_code, "_beside", beside)
    own = change.get("own", {})
    if reason is None:
        found = t3_code.lane_start("cto", CTO_STREAM, tmp_path, tmp_path, own, own, "a")
        assert (found.prompt, found.environment) == ("Go.", {"A": "1", "LANE": "1", "HOST": "1", "GONE": ""})
        # A crash must leave no private text behind, so it is never written.
        assert not any("Role." in path.read_text() for path in tmp_path.rglob("*") if path.is_file())
        return
    with pytest.raises(UnitError, match=reason):
        t3_code.lane_start("cto", CTO_STREAM, tmp_path, tmp_path, own, own, "a")


def test_no_other_lane_and_no_other_rights_start_this_way(tmp_path, monkeypatch):
    """The rights of a lane come from its data. Unknown ones have no mode for the gate."""
    monkeypatch.setattr(t3_code, "_beside", lambda *_: pytest.fail("asked the old launcher"))
    registry = driver_lanes.load_registry()
    for name in ("nobody", next(lane.name for lane in registry.lanes if lane.name != "cto")):
        with pytest.raises(UnitError, match="no lane"):
            t3_code.lane_start(name, CTO_STREAM, tmp_path, tmp_path, {}, {}, "a")
    lanes = [replace(lane, provider_args=("--permission-mode=plan",)) for lane in registry.lanes if lane.name == "cto"]
    monkeypatch.setattr(driver_lanes, "load_registry", lambda: replace(registry, lanes=lanes))
    with pytest.raises(UnitError, match="no lane"):
        t3_code.lane_start("cto", CTO_STREAM, tmp_path, tmp_path, {}, {}, "a")


@pytest.mark.parametrize("words", [["--lane", "cto"], ["--outside-git"]])
def test_a_folder_outside_git_and_its_lane_are_named_together(tmp_path, monkeypatch, capsys, words):
    """One without the other would give a seat the wrong checks or the wrong rights."""
    folders = ["--database", str(tmp_path / "store.db"), "--t3", "/t3", "--project", str(tmp_path)]
    seat_words = ["--stream", CTO_STREAM, "--sign-in", "a", "--claude", "/claude"]
    monkeypatch.setattr(sys, "argv", ["t3_code", *seat_words, *folders, *words])
    with pytest.raises(SystemExit):
        t3_code.main()
    assert "belong together" in capsys.readouterr().err


def test_the_gate_allows_the_mode_of_its_own_seat_only(seat):
    """The CTO's mode is wider. It must work there and stay refused in every other seat, and the reverse."""
    gate, native = seat
    lease = gate.start(THREAD, str(uuid4()))
    for own, other in ((t3_code.MODE, "bypassPermissions"), ("bypassPermissions", t3_code.MODE)):
        payload = {**hook(lease), "permission_mode": own}
        t3_seat_gate.check(gate.store, STREAM, environment(lease), payload, native.now, own)
        with pytest.raises(t3_seat_gate.ToolDenied, match="rights"):
            t3_seat_gate.check(gate.store, STREAM, environment(lease), payload, native.now, other)
