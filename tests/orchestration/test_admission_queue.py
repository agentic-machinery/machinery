"""A start refused for host capacity waits and starts by itself (#2996)."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import io
import json
import os
import subprocess
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from lu_machinery.config_layer import CONFIG_DIR_ENV
from lu_machinery.dispatcher import admission, cli, host_admission, placement, queue, store, worker
from lu_machinery.dispatcher.providers.claude import model_id
from lu_machinery.dispatcher.types import StartRefusal
from lu_machinery.orchestration import dead_worker_state, dispatch_isolation
from lu_machinery.orchestration import dispatch_admission as adm
from lu_machinery.orchestration.task_record_store import archived_task_record_path
from tests.dispatcher.test_core_admission import write_scaler as write_scaler
from tests.helpers.product_tree import configured_roots as configured_roots
from tests.telemetry.test_refusal_reasons import batch, dispatch  # noqa: F401

pytestmark = pytest.mark.usefixtures("configured_roots")

BRIEF = b"Map the parser flags."
FULL = store.RefusalReason.HOST_CAPACITY
_ENABLED = queue.enabled  # the ``waiting`` fixture replaces it


class _Pipe(io.BytesIO):
    def close(self) -> None:
        self.sent = self.getvalue()
        super().close()


@pytest.fixture
def waiting(tmp_path, monkeypatch):
    """The real queue over a private task store; the detached process is this test process."""
    tasks = tmp_path / "tasks"
    tasks.mkdir()
    monkeypatch.setenv("LU_TASKS_DIR", str(tasks))
    monkeypatch.delenv(queue.TICKET_ENV, raising=False)
    pauses: list[float] = []

    def sleep(seconds):
        pauses.append(seconds)
        assert len(pauses) < 20, "the waiting process never ends"

    monkeypatch.setattr(queue.time, "sleep", sleep)
    monkeypatch.setattr(queue, "enabled", lambda: True)
    # The waiting process here is this one, so its liveness can be judged also inside a sandbox's own process view.
    monkeypatch.setattr(dead_worker_state, "INITIAL_PID_NAMESPACE", dead_worker_state._pid_namespace())
    spawned: list[SimpleNamespace] = []

    def spawn(_cmd, **_kwargs):
        process = SimpleNamespace(pid=os.getpid(), stdin=_Pipe())
        spawned.append(process)
        return process, None

    monkeypatch.setattr(dispatch_isolation, "spawn_detached_worker", spawn)
    return SimpleNamespace(tasks=tasks, spawned=spawned)


def _refusal(*limits, reason=FULL, **admission_record):
    return host_admission.Refused("❌ refused", 3, refusal_reason=reason,
                                  admission_record={"limits_hit": list(limits or ["load"]), **admission_record})


def _paced(tmp_path, defer="cadence", *, cap=1, release_hold=False):
    """Admission's real refusal of a start on ``codex:b``: one started there a moment ago, or its cap is reached."""
    tasks = tmp_path / "admission"
    tasks.mkdir(exist_ok=True)
    (tasks / "last.json").write_text(json.dumps({
        "task_id": "last", "status": "running", "mode": "workspace-write", "agent": "codex", "codex_account": "b-sub",
        "pid": os.getpid(), "started_at": store.now()}))
    limits = adm.Thresholds(9, 99.0, 0.0, max_live_write_workers_per_meter=cap if defer == "cap" else 9,
                            max_live_write_workers_per_meter_unknown=9, min_meter_launch_interval_s=60)
    if release_hold:
        now = time.time()
        adm.write_release_hold(tasks, nonce="a" * 32, head="c" * 40, expires_at=now + 600, window_s=600.0, now=now)
    decision = adm.evaluate("workspace-write", tasks, thresholds=limits, meter="codex:b", placed=True,
                            pid_alive=lambda _pid: True)
    record = decision.to_record()
    assert (record["limits_hit"], record["meter_defer"]) == (["release_hold"] * release_hold + ["subscription"], defer)
    return host_admission.Refused("❌ refused", 3, admission_record=record,
                                  refusal_reason=store.RefusalReason.SUBSCRIPTION_CAPACITY)


def _submit(task_id, *flags, brief=BRIEF, model="gpt-6.2-sol", mode="workspace-write", refusal=None, repo="public",
            decision=None, confirmed=None, head="a", meanwhile=None, early=None, paced=False,
            stopped=None, meter=None, account=None, keeps_line=True):
    """Run one dispatch through the queue's real hooks up to its creation hold; returns what the submitter is told."""
    argv = ["dispatch", "--agent", "codex", "--model", model, "--mode", mode, "--task-id", task_id,
            "--prompt", brief.decode(), *flags]
    args = cli.build_parser().parse_args(argv)
    submission = queue.Submission(argv)
    try:
        submission.bind(args, "codex", repo, task_id, brief, account)
        with admission.record_refusal(args, "codex", StartRefusal.CAPACITY, submission=submission,
                                      refusal_reason=store.RefusalReason.HOST_PREFLIGHT):
            submission.arrive(args, "codex", decision)
            if early:  # before dispatch frees the id
                early()
            submission.confirmed(confirmed or decision, head, keeps_line=keeps_line)
            if (ended := store.read(task_id, missing_ok=True)) is not None:
                queue.retire(ended)  # as dispatch does for an id whose last run never started
            if meanwhile is not None:
                meanwhile()
            if refusal is not None:  # as the full check does, before anything is published
                raise refusal
            with submission.publishing("main" if decision is None else decision.server, meter):
                _hold(task_id, submission.run_nonce or "own")
            if paced:  # as ``host_admission.reserve`` does, which then drops its hold
                store.record_path(task_id).unlink()
                raise host_admission.Refused("allowance pacing: full", 3, admission_record={"limits_hit": []},
                                             refusal_reason=store.RefusalReason.SUBSCRIPTION_CAPACITY)
            if stopped is not None:  # after the reservation, whose hold then goes
                with admission.record_refusal(args, "codex", StartRefusal.CAPACITY, submission=submission,
                                              hold=store.read(task_id), refusal_reason=stopped.refusal_reason):
                    raise stopped
    except queue.Queued as queued:
        return queued
    return submission


def _full():
    raise _refusal()


def _hold(task_id, run_nonce):
    """The creation hold ``host_admission.reserve`` publishes: admitted, but no worker yet."""
    owner = adm.new_admission_hold(run_nonce)
    store._write(store.record_path(task_id), {
        "schema_version": 2, "task_id": task_id, "status": "spawning", "agent": "codex", "run_nonce": run_nonce, "pid": None,
        "mode": "workspace-write", "started_at": owner["admitted_at"], "finished_at": None, "admission_hold": owner,
    }, exclusive=True)


def _worker_starts(task_id):
    """What ``worker.start`` records once the supervisor process exists."""
    store._write(store.record_path(task_id), {**store.read(task_id), "status": "running", "pid": os.getpid(),
                                              "process_start": worker._identity(os.getpid())})


def _own(ticket):
    return f"{ticket['file']}:{ticket['run_nonce']}"


def _retry(monkeypatch, ticket, refusal=None, **options):
    monkeypatch.setenv(queue.TICKET_ENV, _own(ticket))
    return _submit(ticket["task_id"], refusal=refusal, **options)


def _wait_on(monkeypatch, waiting, index, ticket):
    """Run the process behind ``ticket`` (the ``index``-th one spawned) to its end."""
    monkeypatch.setattr("sys.stdin", io.StringIO(waiting.spawned[index].stdin.sent.decode()))
    return queue.main([ticket["file"], ticket["run_nonce"]])


def _once(failures, real):
    """``real``, which finds the disk full the first time."""
    def call(*args, **kwargs):
        if not failures:
            failures.append(True)
            raise OSError(errno.ENOSPC, "no space")
        return real(*args, **kwargs)
    return call


def _placed(server, *full, **refused):
    return placement.Decision(server, "test", {"main": 0.0, server: 1.0},
                              {**dict.fromkeys(full, "does_not_fit"), **refused})


def _lose_waiter(ticket):
    """Its waiting process is gone, as after a kill or a reboot."""
    queue._save({**queue._held(ticket), "process_start": "another-boot:1"})


@pytest.mark.parametrize(
    ("mode", "probe", "limit"),
    [
        ("workspace-write", adm.HostProbe(64 * 1024**3, 9.0, 1, True), "load"),
        ("read-only", adm.HostProbe(64 * 1024**3, 9.0, 1, True), "load"),
        ("read-only", adm.HostProbe(64 * 1024**3, None, 1, True), "host_reading"),
        ("workspace-write", adm.HostProbe(1024**3, 0.0, 1, True), "host_memory"),
        ("workspace-write", adm.HostProbe(64 * 1024**3, 0.0, 1, True), "write_workers"),
    ],
)
def test_a_refusal_names_the_limit_it_hit(tmp_path, monkeypatch, mode, probe, limit):
    """Defect class: every host refusal looks the same, so a reading that failed passes for a full host."""
    monkeypatch.setattr(adm, "probe_host", lambda *_a, **_k: probe)
    cap = 0 if limit == "write_workers" else 9
    decision = adm.evaluate(mode, tmp_path, thresholds=adm.Thresholds(cap, 3.5, 1.5))
    assert decision.limits_hit == (limit,) == tuple(decision.to_record()["limits_hit"])


@pytest.mark.parametrize("mode", ["workspace-write", "read-only"])
@pytest.mark.parametrize("unreadable", ["memory pressure", "memory authority"])
def test_state_that_cannot_be_read_is_no_full_host(tmp_path, monkeypatch, mode, unreadable):
    """Defect class: broken memory accounting queues a start that no finished worker can ever admit."""
    monkeypatch.setattr(adm, "probe_host", lambda *_a, **_k: adm.HostProbe(64 * 1024**3, 0.0, 1, True))
    if unreadable == "memory pressure":
        monkeypatch.setattr(adm, "probe_memory_pressure", lambda: adm.MemoryPressureSample(error="unavailable"))
    else:
        gib = 1024**3
        pool = adm.pool_headroom.PoolCheck(gib, adm.pool_headroom.SliceMemory(current=gib, file_cache=0, high=64 * gib, max=None))
        monkeypatch.setattr(adm, "probe_pool", lambda _reserve: pool)
        monkeypatch.setattr(adm, "probe_test_slots", lambda: adm.SlotQueueProbe(skipped="unreadable", memory_error=True))
    decision = adm.evaluate(mode, tmp_path, thresholds=adm.Thresholds(9, 3.5, 1.5))
    assert decision.limits_hit == ("host_reading",)


def test_a_start_refused_for_capacity_is_queued_and_not_dropped(waiting, capsys):
    """Defect class: a refused start leaves only a refusal record, so the job is lost unless a caller retries it."""
    queued = _submit("first", refusal=_refusal("load"))
    assert queued.report() == 0
    out, err = capsys.readouterr()
    [ticket] = queue.tickets()
    assert out.split() == ["first", ticket["run_nonce"]]
    assert "queued at position 1 (limit hit: load)" in err
    assert store.list_tasks() == []  # a queued start is no refusal
    # The brief and command reach the waiting process only; the ticket on disk names the brief by its hash.
    payload = json.loads(waiting.spawned[0].stdin.sent)
    assert payload["argv"][-1] == BRIEF.decode() and BRIEF.decode() not in json.dumps(ticket)
    assert ticket["brief_sha256"] == store.digest(BRIEF)


def test_a_full_peer_queues_the_start_it_was_pinned_to(waiting):
    """Defect class: only main's own refusals wait, so a start pinned to a full server is still dropped."""
    full = placement.PlacementError("placement_server_ineligible", "peer: does_not_fit")
    assert isinstance(_submit("pinned", "--server", "peer", refusal=full), queue.Queued)
    for code in ("hello_mismatch", "pressure_unknown"):
        error = placement.PlacementError("placement_server_ineligible", f"peer: {code}")
        ticket = _submit(code, "--server", "peer", brief=code.encode(), refusal=error).ticket
        assert ticket["limits"] == [code]
        with pytest.raises(placement.PlacementError):
            _submit("immediate", "--server", "peer", "--no-queue", brief=b"other", refusal=error)


def test_a_start_waits_while_both_servers_are_above_the_load_aim(waiting, monkeypatch):
    """Defect class: a start is dropped, or waits for main only, when main and the peer are both too busy (#2798)."""
    busy = placement.PlacementError("placement_server_ineligible", "peer: load_above_aim")
    pinned = _submit("pinned", "--server", "peer", brief=b"other", refusal=busy).ticket
    assert (pinned["limits"], pinned["holds_back"]) == (["load_above_aim"], True)
    queue.cancel("pinned")
    unknown = placement.PlacementError("placement_server_ineligible", "peer: load_unknown")
    silent = _submit("silent", "--server", "peer", brief=b"other", refusal=unknown).ticket
    assert silent["limits"] == ["load_unknown"]
    queue.cancel("silent")
    for reason in ("load_above_aim", "load_unknown"):
        ticket = _submit(reason, brief=reason.encode(), refusal=_refusal("load"), decision=_placed("main", peer=reason)).ticket
        assert ticket["servers"] == ["main", "peer"]
        assert isinstance(_retry(monkeypatch, ticket, brief=reason.encode(), decision=_placed("peer")), queue.Submission)
        assert store.read(reason)["run_nonce"] == ticket["run_nonce"]


def test_a_refusal_waiting_cannot_fix_is_not_queued(waiting):
    """Defect class: a full disk or a subscription limit is queued as if a finished worker could free it."""
    for index, limits in enumerate((["disk", "load"], ["subscription"], ["release_hold"], ["release_pause", "load"],
                                    ["host_reading", "load"])):
        with pytest.raises(host_admission.Refused):
            _submit(f"no-{index}", brief=b"%d" % index, refusal=_refusal(*limits))  # whatever reason it was given
    assert queue.tickets() == [] and len(store.list_tasks()) == 5
    # A host limit is worth waiting for even if another limit is named as the reason.
    both = _refusal("write_workers", "subscription", reason=store.RefusalReason.SUBSCRIPTION_CAPACITY)
    assert _submit("both", refusal=both).ticket["limits"] == ["write_workers", "subscription"]


def test_a_waiting_start_keeps_the_code_of_a_placement_failure_and_not_its_text(waiting, monkeypatch):
    """Defect class (#3325): a private path from a failed try is stored as a limit, which a peer's wait can read."""
    ticket = _submit("job", refusal=_refusal()).ticket
    unset = placement.PlacementError("placement_disabled", "no settings file at /private/x")
    with pytest.raises(placement.PlacementError):  # the surrounding host preflight cannot make this retryable
        _retry(monkeypatch, ticket, unset)
    kept = queue._held(ticket)
    assert kept["limits"] == ["placement_disabled"] and "/private" not in json.dumps(kept)


def test_a_reservation_never_waits_for_another_runs_record(waiting, monkeypatch):
    """Defect class (#3325): two starts block each other for good. One holds a writer's record lock and waits for the
    queue; the other holds the queue and waits for that record, to mark its dead writer. The first check, before any
    queue lock, still marks it, and never waits for a placed run's record, which only the placement observer ends."""
    dead = {"schema_version": 2, "status": "running", "mode": "workspace-write", "agent": "codex", "pid": 2**30,
            "started_at": store.now()}
    store.replace({**dead, "task_id": "local", "run_nonce": "a" * 32})
    store.replace({**dead, "task_id": "placed", "run_nonce": "b" * 32, "placement": {"server": "peer"}})
    locked, real = [], dead_worker_state.task_state_lock
    monkeypatch.setattr(dead_worker_state, "task_state_lock", lambda path: locked.append(path.stem) or real(path))

    first = host_admission.evaluate("read-only", sweep=False)
    assert sorted(first.dead_task_ids) == ["local", "placed"]
    with host_admission.reserve("next", "read-only", first, agent="codex", disk_guard=lambda: False,
                                force_reason="only the locks matter here"):
        assert locked == [] and store.read("local")["status"] == "running"
    assert host_admission.evaluate("read-only", sweep=True).swept_task_ids == ("local",)
    assert locked == ["local"]


def test_the_same_brief_joins_the_queued_job_and_another_model_does_not(waiting):
    """Defect class: a hand retry starts the job twice, or one brief sent to two models becomes one job."""
    first = _submit("first", refusal=_refusal())
    again = _submit("retry", refusal=_refusal())
    assert again.joined and again.ticket["run_nonce"] == first.ticket["run_nonce"] and len(waiting.spawned) == 1
    other = _submit("second-model", model="gpt-6.3-astra", refusal=_refusal())
    assert not other.joined and len(queue.tickets()) == 2
    with pytest.raises(ValueError, match="start_already_queued"):  # forcing it would run the job twice
        _submit("forced", "--force-admission", "operator order")


def test_one_task_id_cannot_name_two_queued_jobs(waiting):
    """Defect class: two queued jobs share an id, so the second can never start."""
    _submit("first", refusal=_refusal())
    with pytest.raises(ValueError, match="task id already queued"):
        _submit("first", brief=b"another job", refusal=_refusal())


def test_a_task_id_taken_during_the_checks_is_named_as_the_reason(waiting):
    """Defect class (#3325): two starts ask for one id at once, and the second hears "no capacity" and tries again."""
    def another_job_takes_it():
        _submit("same", brief=b"first job", refusal=_refusal())

    # (F8 of #3348) The other one got its slot before this one could wait.
    with pytest.raises(queue.Conflict, match=r"^task id already exists"):
        _submit("started", meanwhile=lambda: _hold("started", "f" * 32), refusal=_refusal())
    with pytest.raises(queue.Conflict, match=r"^task_id_queued"):
        _submit("same", brief=b"second job", meanwhile=another_job_takes_it, refusal=_refusal())


def test_another_spelling_of_the_same_job_joins_it(waiting):
    """Defect class: a job repeated with a model alias or an upper-case head waits, and later runs, twice."""
    newest = model_id("opus")
    _submit("plain", "--pinned-head", "AB" * 20, model="opus", refusal=_refusal())
    assert _submit("spelled", "--pinned-head", "ab" * 20, model=newest, refusal=_refusal()).joined
    assert not _submit("elsewhere", "--pinned-head", "ab" * 20, model=newest, repo="other", refusal=_refusal()).joined


def test_a_start_that_asks_for_anything_else_is_another_job(waiting, tmp_path, monkeypatch):
    """Defect class (F5 of #3346): the second caller gets the first run's id, and what it asked for never runs."""
    _submit("paced", refusal=_paced(tmp_path), account="b-sub")
    assert isinstance(_submit("other-subscription", account="sub", meter="codex:a"), queue.Submission)
    store.record_path("other-subscription").unlink()

    def job(*flags, account=None):
        argv = ["dispatch", "--agent", "codex", "--model", "m", "--prompt", "x", *flags]
        submission = queue.Submission(argv)
        submission.bind(cli.build_parser().parse_args(argv), "codex", "public", "id", b"x", account)
        return submission.request["file"]

    # Every option of dispatch, so that one added later is asked about too.
    takes_no_part = queue._NOT_THE_JOB | {"help", "agent", "model", "mode", "repo", "conflicting_account", "job_kind"}
    [commands] = [action for action in cli.build_parser()._actions if action.dest == "command"]
    options = [action for action in commands.choices["dispatch"]._actions if action.dest not in takes_no_part]
    asked = {action.dest: job(action.option_strings[0], *(
        [] if action.nargs == 0 else [str(next(iter(action.choices or ["7"])))])) for action in options}
    asked.update(plain=job(), mode=job("--mode", "workspace-write"), sub=job(account="sub"), b_sub=job(account="b-sub"))
    assert {"effort", "server", "branch", "pinned_head", "owned_path"} < asked.keys()
    assert len(set(asked.values())) == len(asked)
    # The same job again: another name, reason or spelling.
    assert job("--task-id", "again", "--initiator", "me", "--no-queue", "--hard-timeout", "7200") == asked["plain"]
    monkeypatch.chdir(tmp_path)
    assert job("--cwd", "tree") == job("--cwd", str(tmp_path / "tree"))


def test_a_try_that_is_refused_again_keeps_waiting_and_a_final_refusal_is_recorded_once(waiting, monkeypatch):
    """Defect class: a second refusal drops the job, or a job that can never start waits forever and unreported."""
    ticket = _submit("job", refusal=_refusal("load")).ticket
    again = _retry(monkeypatch, ticket, _refusal("write_workers"))
    assert again.report() == os.EX_TEMPFAIL
    assert queue.TICKET_ENV not in os.environ  # else the worker's own dispatches would claim this ticket
    [now] = queue.tickets()
    assert (now["limits"], now["tries"]) == (["write_workers"], 1)
    assert isinstance(_submit("later", brief=b"later"), queue.Queued)  # it holds this one back
    queue.cancel("later")
    assert _retry(monkeypatch, ticket, _refusal("subscription", reason=store.RefusalReason.SUBSCRIPTION_CAPACITY)).again
    assert isinstance(_submit("later-still", brief=b"still"), queue.Submission)  # still waiting, but in nobody's way
    for name in ("later", "later-still"):
        store.record_path(name).unlink()
    with pytest.raises(host_admission.Refused):  # (F13) the host was full and now cannot be read: it could wait for ever
        _retry(monkeypatch, ticket, _refusal("host_reading"))

    def attempt(*_args):
        with pytest.raises(host_admission.Refused):
            _retry(monkeypatch, ticket, _refusal("disk", reason=store.RefusalReason.DISK_PRESSURE))
        assert store.list_tasks() == []  # the waiting process records it, once
        return subprocess.CompletedProcess([], 4, b"", b"x\ndisk is full\n")

    monkeypatch.setattr(queue, "_attempt", attempt)
    assert _wait_on(monkeypatch, waiting, 0, ticket) == 0
    [record] = store.list_tasks()
    assert (record["task_id"], record["run_nonce"], record["status"]) == ("job", ticket["run_nonce"], "failed")
    assert record["refusal_reason"] == "disk_pressure" and record["error"].endswith("disk is full")
    assert adm.is_unspawned_terminal_record(record) and queue.tickets() == []


def test_cancel_drops_a_queued_start_and_its_next_try(waiting, monkeypatch):
    """Defect class: a queued job cannot be stopped, or starts after its submitter cancelled it."""
    ticket = _submit("job", refusal=_refusal()).ticket
    assert queue.find("job", ticket["run_nonce"])["status"] == "queued"
    assert queue.cancel("job", ticket["run_nonce"])["status"] == "cancelled"
    assert queue.find("job") is None and store.read("job", ticket["run_nonce"])["status"] == "cancelled"
    monkeypatch.setenv(queue.TICKET_ENV, _own(ticket))
    with pytest.raises(ValueError, match="queue_ticket_gone"):
        queue.Submission([])


@pytest.mark.parametrize("release_pause", [False, True])
def test_a_ticket_outlives_a_hold_that_can_still_be_dropped(waiting, monkeypatch, release_pause):
    """Defect class (F3): a look at the queue removes the ticket for a mere hold, the hold is dropped, the start is lost."""
    ticket = _submit("job", refusal=_refusal()).ticket
    _retry(monkeypatch, ticket)
    _lose_waiter(ticket)
    assert queue.find("job", ticket["run_nonce"])["status"] == "queued"  # this look sweeps
    assert _submit("again", refusal=_refusal()).joined  # and so does this one
    if release_pause:
        host_admission._discard_unused_hold("job", store.read("job"), yielded=True)
        assert store.read("job", missing_ok=True) is None
        assert queue.find("job") is None and "queue_waiter_lost" in store.read("job", ticket["run_nonce"])["error"]
    else:
        _worker_starts("job")
        assert queue.find("job") is None and store.read("job")["status"] == "running"
        _submit("next", brief=b"next", refusal=_refusal())
        assert [open_ticket["task_id"] for open_ticket in queue.tickets()] == ["next"]


def test_a_repeat_does_not_join_a_run_that_already_ended(waiting, monkeypatch):
    """Defect class: the first run just failed, its process has not tidied up, and the repeat is told to wait for it."""
    ticket = _submit("job", refusal=_refusal()).ticket
    _retry(monkeypatch, ticket)
    store._write(store.record_path("job"), {**store.read("job"), "status": "failed", "error": "checkout failed"})
    repeat = _submit("repeat", refusal=_refusal())
    assert not repeat.joined and [open_ticket["task_id"] for open_ticket in queue.tickets()] == ["repeat"]


def test_a_try_that_dies_with_its_hold_ends_the_start(waiting, monkeypatch):
    """Defect class: the try is killed after its reservation, and its start waits for ever or vanishes."""
    ticket = _submit("job", refusal=_refusal()).ticket

    def killed(*_args):
        _retry(monkeypatch, ticket)
        monkeypatch.setattr(adm.worktree_prep, "owner_gone", lambda _hold: True)
        return subprocess.CompletedProcess([], -9, b"", b"")

    monkeypatch.setattr(queue, "_attempt", killed)
    assert _wait_on(monkeypatch, waiting, 0, ticket) == 0
    assert store.read("job", ticket["run_nonce"])["status"] == "crashed" and queue.tickets() == []


def test_a_cancel_before_the_supervisor_starts_stops_the_try(waiting, monkeypatch):
    """Defect class (F12): a cancel between the reservation and the start is refused or lost, and the job runs."""
    ticket = _submit("job", refusal=_refusal()).ticket
    submission = _retry(monkeypatch, ticket)
    assert queue.cancel("job", ticket["run_nonce"])["cancelling"] is True
    with pytest.raises(ValueError, match="cancelled while queued"):
        submission.launching()
    host_admission._discard_unused_hold("job", store.read("job"), yielded=True)
    monkeypatch.setattr(queue, "_attempt", lambda *_a: pytest.fail("a cancelled start was tried again"))
    assert _wait_on(monkeypatch, waiting, 0, ticket) == 0
    assert store.read("job")["status"] == "cancelled" and queue.tickets() == []


@pytest.mark.parametrize("end", ["it stops itself", "it dies first"])
def test_a_cancel_the_try_missed_reaches_the_supervisor(waiting, monkeypatch, end):
    """Defect class (F12): try and waiting process die, or a look at the queue drops the mark, and the worker runs on."""
    ticket = _submit("job", refusal=_refusal()).ticket
    submission = _retry(monkeypatch, ticket)
    submission.launching()
    assert not queue.cancelled("job", ticket["run_nonce"])
    queue.cancel("job")
    _worker_starts("job")
    _lose_waiter(ticket)
    with pytest.raises(ValueError, match="is being cancelled"):  # nobody joins it, and this look keeps the mark
        _submit("again", refusal=_refusal())
    assert queue.cancelled("job", ticket["run_nonce"]) and not queue.cancelled("job", "another run")
    if end == "it stops itself":
        store._write(store.record_path("job"), {**store.read("job"), "status": "cancelled"})
    else:
        store._write(store.record_path("job"), {**store.read("job"), "process_start": "another-boot:1"})
    _submit("next", brief=b"next", refusal=_refusal())
    assert [open_ticket["task_id"] for open_ticket in queue.tickets()] == ["next"]


def test_a_cancel_after_the_pid_is_known_goes_to_the_task(waiting, monkeypatch):
    """Defect class: the ticket still answers for a running task, so a late cancel only marks a file."""
    ticket = _submit("job", refusal=_refusal()).ticket
    _retry(monkeypatch, ticket)
    _worker_starts("job")
    assert queue.cancel("job") is None and queue.find("job") is None
    assert not queue.cancelled("job", ticket["run_nonce"])


@pytest.mark.parametrize("last_moment", [False, True])
def test_no_start_is_queued_under_an_id_another_run_took(waiting, monkeypatch, last_moment):
    """Defect class (F18): two jobs with one id pass the early check, one starts, the other waits and can never end."""
    def the_other_job_starts():
        _hold("job", "other")
        _worker_starts("job")

    if last_moment:  # after this start found the id free
        monkeypatch.setattr(queue.Submission, "_join", lambda _self, request: "run_nonce" in request and the_other_job_starts())
    with pytest.raises(queue.Conflict, match=r"^task id already exists"):
        _submit("job", refusal=_refusal(), meanwhile=None if last_moment else the_other_job_starts)
    assert queue.tickets() == [] == waiting.spawned and store.read("job")["run_nonce"] == "other"


@pytest.mark.parametrize("archived", [False, True])
def test_a_start_is_queued_only_under_an_id_it_can_use(waiting, archived):
    """Defect class (F18): the id's last run never started, but its record is archived, so nothing can replace it."""
    _lose_waiter(_submit("job", refusal=_refusal()).ticket)
    assert queue.find("job") is None and adm.is_unspawned_terminal_record(store.read("job"))
    if archived:
        path = archived_task_record_path(waiting.tasks, "job")
        path.parent.mkdir(parents=True, exist_ok=True)
        store.record_path("job").rename(path)
        with pytest.raises(queue.Conflict, match=r"^task id already exists"):
            _submit("job", brief=b"again", early=_full)
        assert queue.tickets() == []
    else:
        ticket = _submit("job", brief=b"again", early=_full).ticket
        assert store.read("job", missing_ok=True) is None  # the last run's record is out of the way
        assert queue.cancel("job")["run_nonce"] == ticket["run_nonce"]


@pytest.mark.parametrize("refused", [False, True])
def test_a_repeat_does_not_join_a_run_that_just_crashed_under_the_same_id(waiting, monkeypatch, refused):
    """Defect class (F21): freeing the id first hides that the queued run ended, so the repeat waits for a dead run."""
    first = []

    def queued_and_crashed():
        first.append(_submit("job", refusal=_refusal()).ticket)
        _retry(monkeypatch, first[0])
        with monkeypatch.context() as gone:
            gone.setattr(adm.worktree_prep, "owner_gone", lambda _hold: True)
            assert worker._observe(store.read("job"))["status"] == "crashed"
        if refused:
            raise _refusal()

    repeat = _submit("job", early=queued_and_crashed)
    if refused:
        assert not repeat.joined and [ticket["run_nonce"] for ticket in queue.tickets()] == [repeat.ticket["run_nonce"]]
        assert repeat.ticket["run_nonce"] != first[0]["run_nonce"] and len(waiting.spawned) == 2
    else:
        assert isinstance(repeat, queue.Submission) and queue.tickets() == [] and store.read("job")["run_nonce"] == "own"
    assert store.read_for_wait("job", first[0]["run_nonce"])["status"] == "crashed"


def test_a_start_that_never_waits_cannot_take_a_queued_id(waiting, monkeypatch):
    """Defect class (F18): a relayed start publishes a record under a waiting start's id, which can then never end."""
    _submit("job", refusal=_refusal())
    with pytest.raises(ValueError, match="task id already queued"), queue.unclaimed("job"):
        pytest.fail("published")
    with queue.unclaimed("other"):
        pass
    monkeypatch.setattr(queue, "enabled", lambda: False)
    monkeypatch.setenv("LU_TASKS_DIR", str(waiting.tasks / "unused"))
    assert queue.unclaimed("job") is None  # with the queue off and never used, nothing is locked


def test_the_waiting_process_tries_until_the_job_started(waiting, monkeypatch):
    """Defect class: a queued start needs someone to run it again, or is tried once more after it started."""
    ticket = _submit("job", refusal=_refusal()).ticket
    tries = []

    def attempt(_payload, brief, own):
        tries.append((own, brief))
        if len(tries) < 3:
            return subprocess.CompletedProcess([], os.EX_TEMPFAIL, b"", b"")
        _hold("job", ticket["run_nonce"])
        _worker_starts("job")
        return subprocess.CompletedProcess([], 0, b"", b"")

    monkeypatch.setattr(queue, "_attempt", attempt)
    assert _wait_on(monkeypatch, waiting, 0, ticket) == 0
    assert tries == [(_own(ticket), BRIEF)] * 3
    assert queue.tickets() == [] and store.read("job")["status"] == "running"


def test_a_brief_that_cannot_reach_the_waiting_process_is_refused(waiting, monkeypatch):
    """Defect class: the submitter is told "refused" while a ticket without a brief stays behind."""
    monkeypatch.setattr(_Pipe, "write", lambda *_a: (_ for _ in ()).throw(BrokenPipeError()), raising=False)
    with pytest.raises(host_admission.Refused):
        _submit("job", refusal=_refusal())
    assert queue.tickets() == [] and [record["requested_task_id"] for record in store.list_tasks()] == ["job"]


def test_the_setting_turns_the_queue_off(waiting, monkeypatch):
    """Defect class: an operator who turns the queue off still gets waiting starts, or it is shipped off."""
    monkeypatch.undo()
    monkeypatch.setenv("LU_TASKS_DIR", str(waiting.tasks))
    assert queue.submission(["dispatch"]) is not None
    monkeypatch.setattr(adm, "limits_section", lambda _env: {"queue_starts": False})
    assert queue.submission(["dispatch"]) is None


def test_a_start_for_a_caller_that_collects_no_later_one_is_never_queued(waiting):
    """Defect class: a caller that plans on an immediate start is told "started" and its job runs hours later."""
    with pytest.raises(host_admission.Refused):
        _submit("now", "--no-queue", refusal=_refusal("memory_pressure"))
    assert queue.tickets() == [] and [record["status"] for record in store.list_tasks()] == ["failed"]
    _submit("waits", brief=b"other", refusal=_refusal())
    with pytest.raises(host_admission.Refused, match="queue_order"):  # only a forced start passes the line
        _submit("passes", "--no-queue")


def test_programs_that_cannot_follow_a_queued_start_ask_for_none(tmp_path):
    """Defect class (F11, F16): a canary, evaluation or ledger entry names a run that waits, joined another or runs unseen."""
    from lu_machinery.agent_runtime.retired_seat_admission import REVIEW_MODE
    from lu_machinery.agent_runtime.target_admission import resolve_and_admit
    from lu_machinery.ai_agent_bridge import _dispatch_wrappers
    from lu_machinery.bakeoff import review_eval
    from lu_machinery.ops import tool_readiness
    from lu_machinery.orchestration import orchestrator_control
    from lu_machinery.review.planted_defects import runner

    brief, seat = tmp_path / "brief.md", SimpleNamespace(agent="codex", model="m", effort="high")
    case = SimpleNamespace(task_family="code", risk="low")
    config = tool_readiness.load_config()
    plan = {"agent": "codex", "model": "m", "effort": "high", "review_role": True}
    evalset = SimpleNamespace(protocol={"seats": {"s": plan}, "repositories": {"r": "machinery"},
                                        "limits": {"review_hard_timeout_s": 600, "judge_hard_timeout_s": 600}})
    item = SimpleNamespace(seat="s", entry={"head_sha": "a" * 40, "repository": "r"})
    (asked,) = resolve_and_admit(("agy",), mode=REVIEW_MODE, review=True)
    ledger = orchestrator_control.build_parser().parse_args(
        ["dispatch", "--run-id", "r", "--task-id", "t", "--agent", "codex", "--model", "m"])
    commands = [
        tool_readiness._launch_args(config, config.seats[0], "main", "t", brief, (1, None)),
        runner.dispatch_argv(seat, case, brief, "t", hard_timeout=600), runner.judge_argv(seat, brief, "t", hard_timeout=600),
        review_eval.review_argv(evalset, item, brief, "t"), review_eval.judge_argv(evalset, plan, "t", brief),
        _dispatch_wrappers.build_ask_review_dispatch_command(asked, "t", brief, effort=None),
        orchestrator_control.build_dispatch_command(ledger, brief),
    ]
    parser = cli.build_parser()
    assert all(parser.parse_args(argv[argv.index("dispatch"):]).no_queue for argv in commands)


def test_a_start_left_from_before_the_queue_was_turned_off_is_not_run_twice(waiting, monkeypatch):
    """Defect class: turning the queue off hides the waiting starts, and a repeated brief runs beside them."""
    _submit("waits", refusal=_refusal())
    monkeypatch.setattr(queue, "enabled", lambda: False)
    assert queue.submission(["dispatch"]) is not None
    with pytest.raises(ValueError, match="start_already_queued"):
        _submit("repeat", refusal=_refusal())
    with pytest.raises(host_admission.Refused):
        _submit("new", brief=b"new", refusal=_refusal())
    assert [ticket["task_id"] for ticket in queue.tickets()] == ["waits"]


def test_starts_keep_their_order_and_a_new_one_cannot_pass(waiting):
    """Defect class: a start that arrives when capacity frees takes it from one that has waited longer."""
    _submit("oldest", brief=b"1", refusal=_refusal("write_workers"))
    # It would have been admitted, but the queue is ahead of it; it learns so before its costly checks.
    second = _submit("second", brief=b"2", meanwhile=lambda: pytest.fail("went on"))
    assert isinstance(second, queue.Queued) and second.ticket["limits"] == ["queue_order"]
    assert [queue.view(ticket)["position"] for ticket in queue.tickets()] == [1, 2]
    # A read-only start does not need the write slot they wait for.
    assert isinstance(_submit("reader", brief=b"3", mode="read-only"), queue.Submission)
    # Only a forced start passes the line.
    assert isinstance(_submit("forced", "--force-admission", "operator order", brief=b"4"), queue.Submission)


@pytest.mark.parametrize("limit", ["load", "host_memory", "memory_pressure", "worker_memory_pool"])
@pytest.mark.parametrize("later", ["workspace-write", "read-only"])
def test_a_waiting_review_goes_before_every_other_start_on_its_server(waiting, limit, later):
    """Defect class (F17): a writer takes the memory a review waits for, because only starts of one kind keep order."""
    _submit("older", brief=b"1", mode=later, refusal=_refusal(limit))
    _submit("review", "--review-profile", "code", brief=b"2", mode="read-only", refusal=_refusal(limit))
    assert [(ticket["task_id"], queue.view(ticket)["position"]) for ticket in queue.tickets()] == [("review", 1), ("older", 2)]
    queue.cancel("older")
    assert _submit("newer", brief=b"3", mode=later).ticket["limits"] == ["queue_order"]


@pytest.mark.parametrize("defer", ["cadence", "cap"])
def test_a_start_waits_for_its_turn_on_a_subscription_and_in_order(waiting, monkeypatch, tmp_path, defer):
    """Defect class (#3325): a start 21 s too early is dropped, or a later one takes the turn it waited for."""
    first = _submit("first", brief=b"1", refusal=_paced(tmp_path, defer)).ticket
    second = _submit("second", brief=b"2", meter="codex:b").ticket  # the interval is over, but it is not first
    assert (second["limits"], queue.view(second)["position"]) == (["subscription_pace"], 2)
    # Nobody else waits: not on another subscription, not where no such limit holds, and not a forced start.
    assert isinstance(_submit("other", brief=b"3", meter="codex:a"), queue.Submission)
    assert isinstance(_submit("reader", brief=b"4", mode="read-only"), queue.Submission)
    assert isinstance(_submit("forced", "--force-admission", "operator order", brief=b"5", meter="codex:b"), queue.Submission)
    assert _retry(monkeypatch, second, meter="codex:b").again
    assert isinstance(_retry(monkeypatch, first, meter="codex:b"), queue.Submission)
    assert isinstance(_retry(monkeypatch, second, meter="codex:b"), queue.Submission)


@pytest.mark.parametrize("beside", [{"defer": "cap", "cap": 0}, {"release_hold": True}], ids=["cap of zero", "release hold"])
def test_a_turn_that_no_wait_brings_is_refused_at_once(waiting, tmp_path, beside):
    """Defect class (#3325): a start queues for a turn that never comes, and every later one waits behind it."""
    with pytest.raises(host_admission.Refused):
        _submit("never", brief=b"1", refusal=_paced(tmp_path, **beside))
    assert queue.tickets() == []
    assert isinstance(_submit("later", brief=b"2", meter="codex:b"), queue.Submission)


@pytest.mark.parametrize("before", [None, "host was full", "host was full too"])
def test_a_start_whose_subscription_closes_while_it_waits_for_its_turn_ends(waiting, monkeypatch, tmp_path, before):
    """Defect class (#3325): the submitter waits on without an answer while the subscription stays closed."""
    ticket = _submit("job", brief=b"1", refusal=_paced(tmp_path)).ticket
    closed = _refusal("subscription", reason=store.RefusalReason.SUBSCRIPTION_CAPACITY, meter="codex:b", meter_defer="conserve")
    if before == "host was full":
        assert _retry(monkeypatch, ticket, early=_full).again
    if before == "host was full too":
        assert _retry(monkeypatch, ticket, _refusal("load", "subscription", meter="codex:b", meter_defer="conserve")).again
    with pytest.raises(host_admission.Refused):
        _retry(monkeypatch, ticket, closed)
    kept = queue._held(ticket)  # what the process behind the ticket then writes into the final record
    assert (kept["limits"], kept["refusal_reason"], kept["tries"]) == (
        ["subscription"], "subscription_capacity", 1 + (before is not None))


def test_a_start_that_cannot_use_its_turn_leaves_it_to_the_next(waiting, monkeypatch, tmp_path):
    """Defect class (#3325): a subscription stands idle, because the first in line waits for a slot of its own turn."""
    ticket = _submit("child", brief=b"1", refusal=_paced(tmp_path)).ticket
    child_cap = _refusal(reason=store.RefusalReason.TURN_CHILD_CAP)
    child_cap.admission_record["limits_hit"] = []  # as ``host_admission.check_turn_child_cap`` refuses

    def turn_is_full():
        raise child_cap

    paused = _refusal("release_pause", reason=store.RefusalReason.RELEASE_PAUSED)
    for name, end in (("a", {"early": turn_is_full}), ("b", {"refusal": paused})):  # a pause changes nothing
        assert _retry(monkeypatch, ticket, **end).again
        assert isinstance(_submit(name, brief=name.encode(), meter="codex:b"), queue.Submission)
    assert _retry(monkeypatch, ticket, _paced(tmp_path)).again  # its turn has a slot again
    assert _retry(monkeypatch, ticket, paused).again
    assert _submit("later", brief=b"3", meter="codex:b").ticket["limits"] == ["subscription_pace"]


@pytest.mark.parametrize("stop", ["order lock", "reservation lock", "pause after the reservation"])
@pytest.mark.parametrize("waits_for", [["subscription_pace"], ["subscription"], ["load", "subscription"]])
def test_a_try_that_stops_after_the_full_check_keeps_only_the_place_it_had(waiting, monkeypatch, tmp_path, stop, waits_for):
    """Defect class (#3325): a busy lock turns a start's place on its subscription into a place on the whole host."""
    ticket = _submit("job", brief=b"1", refusal=_paced(tmp_path)).ticket
    pace, load = waits_for == ["subscription_pace"], "load" in waits_for
    queue._save({**queue._held(ticket), "waits_for": waits_for, "holds_turn": pace, "for_turn": pace})
    busy = _refusal(reason=store.RefusalReason.ADMISSION_LOCK)
    busy.admission_record["limits_hit"] = []

    def lock_is_busy(*_args):
        raise busy

    with monkeypatch.context() as patch:
        if stop == "pause after the reservation":
            ending = {"stopped": _refusal("release_pause", reason=store.RefusalReason.RELEASE_PAUSED)}
        else:
            ending = {}
            if stop == "order lock":
                patch.setattr(queue.Submission, "_in_order", lock_is_busy)
            else:
                patch.setitem(globals(), "_hold", lock_is_busy)
        assert _retry(patch, ticket, meter="codex:b", **ending).again
    store.record_path("job").unlink(missing_ok=True)
    monkeypatch.delenv(queue.TICKET_ENV, raising=False)
    held = queue._held(ticket)
    assert (held["holds_turn"], held["holds_back"]) == (pace, load)
    same = _submit("same", brief=b"2", meter="codex:b", decision=_placed("peer"))  # the subscription, on another server
    assert (same.ticket["limits"] == ["subscription_pace"]) if pace else isinstance(same, queue.Submission)
    other = _submit("other", brief=b"3", meter="claude:a")  # another subscription, on the same server
    assert (other.ticket["limits"] == ["queue_order"]) if load else isinstance(other, queue.Submission)


def _ahead_of_line(tmp_path, *, used=40.0, mode="workspace-write", placed=True, thresholds=None):
    """Admission's real refusal of ordinary work on ``codex:b``, 42 hours into its week: the even line is at 25%."""
    start = datetime.now(UTC) - timedelta(hours=42)
    decision = adm.evaluate(mode, tmp_path / "admission", placed=placed, thresholds=thresholds, meter="codex:b", keeps_line=True, meter_budget={
        "generated_at": store.now(), "pools": {"codex:b": {
            "status": "cool", "used_pct": used, "window_started_at": start.isoformat(),
            "weekly_resets_at": (start + timedelta(hours=168)).isoformat(), "target_reason": "reset"}}})
    return host_admission.Refused("❌ refused", 3, admission_record=decision.to_record(),
                                  refusal_reason=store.RefusalReason.SUBSCRIPTION_CAPACITY)


def test_a_start_waits_for_the_even_line_and_the_queue_says_why_and_until_when(waiting, monkeypatch, tmp_path, capsys):
    """Defect class: ordinary work on an account ahead of its line is dropped, or waits without a reason and a time."""
    ticket = _submit("ordinary", brief=b"1", refusal=_ahead_of_line(tmp_path)).ticket
    shown = queue.view(ticket)
    assert (shown["limits"], shown["line"]["meter"], shown["line"]["used_pct"], shown["line"]["line_pct"]) == (
        ["subscription_pace"], "codex:b", 40.0, 25.0)
    starts_in = datetime.fromisoformat(shown["line"]["starts_at"]) - datetime.now(UTC)
    assert timedelta(hours=23) < starts_in < timedelta(hours=24)
    queue.Queued(ticket).report()
    told = capsys.readouterr().err
    assert "codex:b is 40% used, its even line is at 25%" in told and shown["line"]["starts_at"] in told
    # Work the line does not hold passes, and another account is free. A later ordinary start keeps the order.
    assert isinstance(_submit("helper", brief=b"3", meter="codex:b", keeps_line=False), queue.Submission)
    assert isinstance(_submit("other", brief=b"4", meter="codex:a"), queue.Submission)
    later = _submit("later", brief=b"2", meter="codex:b")
    assert later.ticket["limits"] == ["subscription_pace"]
    # It still waits for the line at the next try, and starts by itself once a try is admitted.
    assert _retry(monkeypatch, ticket, _ahead_of_line(tmp_path, used=39.0)).again
    assert queue._held(ticket)["line"]["used_pct"] == 39.0
    assert isinstance(_retry(monkeypatch, ticket, meter="codex:b"), queue.Submission)


def test_a_writer_cap_of_zero_does_not_drop_a_reader_that_waits_for_the_line(waiting, tmp_path):
    """Defect class: a reader ahead of the line is refused for a cap that never applies to it, or a writer waits in vain."""
    limits = replace(adm.load_thresholds(), max_live_write_workers_per_meter=0)
    reader = _ahead_of_line(tmp_path, mode="read-only", placed=False, thresholds=limits)
    assert _submit("reader", brief=b"1", refusal=reader).ticket["limits"] == ["subscription_pace"]
    writer = _ahead_of_line(tmp_path, thresholds=limits)
    with pytest.raises(host_admission.Refused):
        _submit("writer", brief=b"2", refusal=writer)


def test_a_caller_that_never_queues_learns_when_to_ask_again(tmp_path):
    """Defect class: a turn's child is refused for the line and its caller cannot tell a wait of hours from one of seconds."""
    soon = cli._classify_dispatch_exception(_ahead_of_line(tmp_path, used=30.0))
    assert (soon.code, soon.defer) == ("subscription_capacity", "ahead_of_line")
    assert soon.retry_after_s == pytest.approx(4 * 1.68 * 3600, abs=60)
    # The relay carries a day at most: a longer wait asks again then.
    assert cli._classify_dispatch_exception(_ahead_of_line(tmp_path, used=60.0)).retry_after_s == 86_400


def test_a_start_free_of_the_line_does_not_take_the_turn_of_a_writer_that_waits_for_another_reason(waiting, tmp_path):
    """Defect class: a helper passes a writer that waits for the launch interval, and restarts that writer's wait."""
    _submit("writer", brief=b"1", refusal=_paced(tmp_path))
    helper = _submit("helper", brief=b"2", meter="codex:b", keeps_line=False)
    assert helper.ticket["limits"] == ["subscription_pace"]


def test_a_writer_whose_line_has_opened_keeps_its_turn(waiting, monkeypatch, tmp_path):
    """Defect class: a writer that now waits only for the one before it still counts as held by the line: helpers pass it."""
    _submit("first", brief=b"1", refusal=_paced(tmp_path))
    second = _submit("second", brief=b"2", refusal=_ahead_of_line(tmp_path)).ticket
    assert _retry(monkeypatch, second, brief=b"2", meter="codex:b").again  # its check passed; "first" is still ahead
    monkeypatch.delenv(queue.TICKET_ENV, raising=False)
    queue.cancel("first")
    helper = _submit("helper", brief=b"3", meter="codex:b", keeps_line=False)
    assert helper.ticket["limits"] == ["subscription_pace"]


def test_a_turns_child_that_waits_for_the_line_starts_after_its_turn_has_ended(
        waiting, dispatch, monkeypatch, tmp_path, capsys):  # noqa: F811
    """Defect class: a queued child is lost when its orchestrator turn ends, or an ended turn can still dispatch new work."""
    from lu_machinery.dispatcher import ownership
    from lu_machinery.orchestration import coordinator_handoff

    turn = {"schema_version": 2, "task_id": "turn", "run_nonce": "b" * 32, "status": "running", "agent": "claude",
            "mode": "workspace-write", "pid": os.getpid(), "started_at": store.now(), "orchestrator": {"stream": "epic:1"}}
    monkeypatch.setenv("LU_TASKS_DIR", str(waiting.tasks))
    monkeypatch.setenv(ownership.TASK_ID_ENV, "turn")
    monkeypatch.setattr(cli, "_initialize_process_roots", lambda: None)
    monkeypatch.setattr(ownership, "placed_parent", lambda _task: None)  # the tests may run inside a placed task
    handoff_due = []
    monkeypatch.setattr(coordinator_handoff, "child_dispatch_refusal", lambda *_a, **_k: "handoff" if handoff_due else None)
    refusals = [_ahead_of_line(tmp_path), _ahead_of_line(tmp_path, used=39.0)]
    monkeypatch.setattr(host_admission, "check", lambda *_a, **_k: (_ for _ in ()).throw(refusals.pop(0)))

    def start(task_id):
        code = cli.main(["dispatch", "--agent", "sol", "--model", "gpt-6.2-sol", "--mode", "read-only", "--repo", "public",
                         "--task-id", task_id, "--prompt", task_id], initialize_process=True)
        return code, capsys.readouterr().err

    store._write(store.record_path("turn"), turn)
    assert start("child")[0] == 0
    [ticket] = queue.tickets()
    handoff_due.append(True)
    store._write(store.record_path("turn"), {**turn, "status": "done", "finished_at": store.now()})
    assert "orchestrator_parent_not_running" in start("late")[1]
    monkeypatch.setenv(queue.TICKET_ENV, _own(ticket))
    monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(b"child")))  # the waiting process hands over the brief
    assert start("child") == (os.EX_TEMPFAIL, "")  # it waits on: only the account's line, read again, holds it
    assert queue._held(ticket)["line"]["used_pct"] == 39.0


def test_an_override_never_starts_a_job_twice(waiting, tmp_path):
    """Defect class: an override of a waiting job joins the wait in silence, or runs beside it."""
    _submit("ordinary", refusal=_ahead_of_line(tmp_path))
    with pytest.raises(queue.Conflict, match="cancel ordinary before starting the same job at once"):
        _submit("now", "--pace-override", "operator order")
    queue.cancel("ordinary")
    assert isinstance(_submit("now", "--pace-override", "operator order", meter="codex:b", keeps_line=False), queue.Submission)


@pytest.mark.parametrize("release", ["open", "stale"])
@pytest.mark.parametrize("mode", ["read-only", "workspace-write"])
def test_a_pinned_account_that_is_still_ahead_skips_dispatch_but_a_stale_reading_cannot_hold_it(
        waiting, monkeypatch, tmp_path, release, mode):
    """The waiter launches a dispatcher for a closed line, or relies on the ticket after the reading changes."""
    from lu_machinery.dispatcher import pool_selector

    start = datetime.now(UTC) - timedelta(hours=42)
    row = {"status": "cool", "used_pct": 40.0, "window_started_at": start.isoformat(),
           "weekly_resets_at": (start + timedelta(hours=168)).isoformat(), "target_reason": "reset"}
    budget = {"generated_at": store.now(), "pools": {"codex:b": row}}
    decision = adm.evaluate(mode, tmp_path / "admission", meter="codex:b", keeps_line=True, meter_budget=budget)
    refusal = host_admission.Refused("ahead", 3, admission_record=decision.to_record(),
                                    refusal_reason=store.RefusalReason.SUBSCRIPTION_CAPACITY)
    ticket = _submit("line", "--codex-account", "b", account="b", mode=mode, refusal=refusal).ticket
    ticks = []

    def tick(seconds):
        ticks.append(seconds)
        assert len(ticks) <= 2
        if len(ticks) == 2:
            if release == "open":
                row["used_pct"] = 20.0
            else:
                budget["generated_at"] = start.isoformat()

    def attempt(*_args):
        assert len(ticks) == 2
        return subprocess.CompletedProcess([], 2, b"", b"refused")

    monkeypatch.setattr(pool_selector, "read_budget", lambda: budget)
    monkeypatch.setattr(queue.time, "sleep", tick)
    monkeypatch.setattr(queue, "_attempt", attempt)
    _wait_on(monkeypatch, waiting, 0, ticket)


def test_the_five_minute_sleep_does_not_miss_an_imminent_line_opening(waiting, monkeypatch):
    """An account that catches up in seconds used to miss its opportunity for another five minutes."""
    pauses = []
    monkeypatch.setattr(queue.time, "sleep", pauses.append)
    queue._pause({"line": {"starts_at": (datetime.now(UTC) + timedelta(seconds=10)).isoformat()}})
    assert 0 < pauses[0] <= 30


def test_a_start_that_waits_for_the_line_looks_again_only_every_few_minutes(waiting, monkeypatch, tmp_path):
    """Defect class: a wait of many hours runs every check of the whole dispatch every few seconds."""
    line = _submit("line", brief=b"1", refusal=_ahead_of_line(tmp_path)).ticket
    load = _submit("load", brief=b"2", refusal=_refusal()).ticket
    monkeypatch.setattr(queue, "_attempt", lambda *_a: subprocess.CompletedProcess([], 2, b"", b"x"))
    pauses = {}
    for index, ticket in enumerate((line, load)):
        monkeypatch.setattr(queue.time, "sleep", lambda seconds, name=ticket["task_id"]: pauses.setdefault(name, seconds))
        _wait_on(monkeypatch, waiting, index, ticket)
    assert pauses["line"] >= 300 > pauses["load"]


@pytest.mark.parametrize(("flags", "linkage", "held"), [
    (("--mode", "workspace-write"), {}, True),
    (("--mode", "read-only"), {}, True),
    (("--mode", "workspace-write"), {"parent_task_id": "turn", "parent_run_nonce": "n", "parent_stream": "epic:1"}, True),
    (("--mode", "read-only"), {"parent_task_id": "worker"}, True),  # its parent has ended
    (("--mode", "read-only"), {"parent_task_id": "worker", "parent_run_nonce": "n"}, False),
    (("--mode", "workspace-write"), {"parent_task_id": "worker", "parent_run_nonce": "n"}, False),
    (("--mode", "read-only", "--review-profile", "code"), {}, False),
    (("--mode", "workspace-write", "--pace-override", "operator order"), {}, False),
], ids=["writer", "reader", "a turn's child", "child of an ended task", "helper that reads", "helper that writes", "review",
        "override"])
def test_only_new_ordinary_work_keeps_to_the_line(dispatch, monkeypatch, flags, linkage, held):  # noqa: F811
    """Defect class: a coordinator's new work passes the line, or a review or a running task's helper waits for it."""
    from lu_machinery.orchestration import coordinator_handoff

    monkeypatch.setattr(cli, "_parent_linkage", lambda *_a: dict(linkage))
    monkeypatch.setattr(coordinator_handoff, "child_dispatch_refusal", lambda *_a, **_k: None)
    monkeypatch.setattr(host_admission, "check_turn_child_cap", lambda *_a, **_k: None)
    asked = []

    def check(_mode, *, keeps_line=False, **_kwargs):
        asked.append(keeps_line)
        raise host_admission.Refused("stop", 3)

    monkeypatch.setattr(host_admission, "check", check)
    dispatch(*flags[2:], mode=flags[1], expected=3)
    assert asked == [held]


def test_an_override_needs_a_reason(dispatch, capsys):  # noqa: F811
    """Defect class: an account runs ahead and nobody can say on whose word."""
    dispatch("--pace-override", " ", mode="workspace-write")
    assert "--pace-override requires a non-empty reason" in capsys.readouterr().err


def test_a_waiting_review_takes_the_next_turn_on_its_subscription(waiting, tmp_path):
    """Defect class (#3325): on one subscription a writer that came first starts before a review."""
    _submit("writer", brief=b"1", refusal=_paced(tmp_path))
    review = _submit("review", "--review-profile", "code", brief=b"2", mode="read-only", refusal=_paced(tmp_path)).ticket
    assert queue.view(review)["position"] == 1
    assert [ticket["task_id"] for ticket in queue.tickets()] == ["review", "writer"]


def test_a_start_that_waits_for_more_than_its_turn_leaves_the_turn_to_others(waiting):
    """Defect class (#3325): a subscription stands idle, because the first in line could not start anyway."""
    ticket = _submit("both", brief=b"1", refusal=_refusal("subscription", "load", meter="codex:b", meter_defer="cadence")).ticket
    assert ticket["waits_for"] == ["load", "subscription_pace"]
    assert isinstance(_submit("fits", brief=b"2", meter="codex:b"), queue.Submission)


def test_a_reader_waits_behind_an_older_writer_only_for_what_both_need(waiting):
    """Defect class: later readers keep the host too loaded for a writer, or a writer's own limit stops all readers."""
    writer = _submit("writer", brief=b"1", refusal=_refusal("write_workers", "load")).ticket
    assert _submit("reader", brief=b"2", mode="read-only").ticket["limits"] == ["queue_order"]
    queue.cancel("reader")
    queue._save({**writer, "waits_for": ["write_workers"]})
    assert isinstance(_submit("other-reader", brief=b"3", mode="read-only"), queue.Submission)


def test_a_writer_that_lacks_a_slot_on_main_still_holds_the_peer_it_waits_for(waiting):
    """Defect class: its limits name only main's slot, so later readers keep taking the peer's room before it."""
    _submit("writer", brief=b"1", refusal=_refusal("write_workers"), decision=_placed("main", "peer"))
    assert isinstance(_submit("on-main", brief=b"2", mode="read-only", decision=_placed("main")), queue.Submission)
    assert _submit("on-peer", brief=b"3", mode="read-only", decision=_placed("peer")).ticket["limits"] == ["queue_order"]


@pytest.mark.parametrize("release", ["room", "unknown", "unreadable", "disk", "unknown_disk"])
def test_a_full_host_avoids_dispatch_until_room_or_a_reading_needs_the_full_check(waiting, monkeypatch, release):
    """A waiter burns a dispatch per tick, or hides a hard refusal or an unknown reading behind an old load."""
    ticket = _submit("first", "--server", "main", refusal=_refusal()).ticket
    busy = adm.HostProbe(64 * 1024**3, 2.0, 1, True)
    ticks = []

    def tick(seconds):
        ticks.append(seconds)
        assert len(ticks) <= 2
        if len(ticks) == 2:
            if release == "disk":
                monkeypatch.setattr(adm, "probe_disk", lambda: adm.DiskProbe(used_bytes=99, free_bytes=1))
            elif release == "unknown_disk":
                monkeypatch.setattr(adm, "probe_disk", lambda: adm.DiskProbe(skipped="unreadable"))
            elif release == "unreadable":
                monkeypatch.setattr(adm, "probe_host", _once([], adm.probe_host))
            else:
                monkeypatch.setattr(adm, "probe_host", lambda: replace(busy, load1=None if release == "unknown" else 0.0))

    def attempt(*_args):
        assert len(ticks) == 2
        if release == "room":
            _hold("first", ticket["run_nonce"])
            _worker_starts("first")
            return subprocess.CompletedProcess([], 0, b"", b"")
        return subprocess.CompletedProcess([], 4, b"", b"final refusal")

    monkeypatch.setattr(adm, "probe_disk", lambda: adm.DiskProbe(used_bytes=1, free_bytes=99))
    monkeypatch.setattr(adm, "probe_host", lambda: busy)
    monkeypatch.setattr(queue.time, "sleep", tick)
    monkeypatch.setattr(queue, "_attempt", attempt)
    assert _wait_on(monkeypatch, waiting, 0, ticket) == 0
    assert max(ticks) <= 30
    assert store.read("first")["status"] == ("running" if release == "room" else "failed")


@pytest.mark.parametrize("limit", ["host_memory", "write_workers", "memory_pressure", "full_pool", "unknown_pool"])
def test_a_waiter_skips_full_tries_only_until_its_limit_clears(waiting, monkeypatch, limit):
    """A waiter retries each tick, misses a free slot or lets readers pass a newly pool-limited writer."""
    monkeypatch.setattr(adm, "probe_disk", lambda: adm.DiskProbe(used_bytes=1, free_bytes=99))
    capped = limit in ("write_workers", "full_pool", "unknown_pool")
    ticket = _submit("job", "--server", "main", refusal=_refusal("write_workers" if capped else limit)).ticket
    ticks = []

    def pool(reserve):
        gib = 1024**3
        if len(ticks) == 2 and limit == "unknown_pool":
            return adm.pool_headroom.PoolCheck(int(reserve * gib), skipped="unreadable")
        used = 64 if len(ticks) == 2 and limit == "full_pool" else 1
        memory = adm.pool_headroom.SliceMemory(current=used * gib, file_cache=0, high=64 * gib, max=None)
        return adm.pool_headroom.PoolCheck(int(reserve * gib), memory)

    def tick(seconds):
        ticks.append(seconds)
        if limit == "full_pool" and len(ticks) == 3:
            assert isinstance(_submit("reader", brief=b"2", mode="read-only"), queue.Queued)
            queue.cancel("job")
            return
        assert len(ticks) <= 2
        if capped:
            monkeypatch.setattr(adm, "probe_pool", pool)
            monkeypatch.setenv("DISPATCH_MAX_LIVE_WRITE_WORKERS", "1" if limit == "write_workers" and len(ticks) == 2 else "0")
        elif limit == "host_memory":
            memory = 1 if len(ticks) == 1 else 64
            monkeypatch.setattr(adm, "probe_host", lambda: adm.HostProbe(memory * 1024**3, 0, 1, True))
        elif len(ticks) == 1:
            sample = replace(adm.probe_memory_pressure(), avg10=95.0)
            monkeypatch.setattr(adm, "probe_memory_pressure", lambda: sample)
        else:
            monkeypatch.setattr(adm, "probe_memory_pressure", lambda: adm.MemoryPressureSample(error="stale"))

    def attempt(*_args):
        assert len(ticks) == 2
        if limit == "full_pool":
            decision = adm.evaluate("workspace-write", waiting.tasks, agent="codex")
            assert set(decision.limits_hit) == {"worker_memory_pool", "write_workers"}
            _retry(monkeypatch, ticket, _refusal(*decision.limits_hit))
            return subprocess.CompletedProcess([], os.EX_TEMPFAIL, b"", b"")
        return subprocess.CompletedProcess([], 2, b"", b"refused")

    monkeypatch.setattr(queue.time, "sleep", tick)
    monkeypatch.setattr(queue, "_attempt", attempt)
    _wait_on(monkeypatch, waiting, 0, ticket)


@pytest.mark.parametrize("behind", [True, False])
def test_a_new_reader_cannot_pass_a_writer_whose_wait_changed_to_load(waiting, monkeypatch, behind):
    """Skipping the first shared refusal leaves a stale writer-only wait that later readers can bypass."""
    if behind:
        _submit("first", brief=b"1", refusal=_refusal())
    ticket = _submit("writer", refusal=_refusal("write_workers")).ticket
    if behind:
        queue.cancel("first")
    ticks = []

    def tick(seconds):
        ticks.append(seconds)
        if len(ticks) == 3:
            monkeypatch.setattr(adm, "probe_host", lambda: adm.HostProbe(64 * 1024**3, 0, 1, True))
            assert isinstance(_submit("reader", brief=b"2", mode="read-only"), queue.Queued)
            queue.cancel("writer")
        assert len(ticks) <= 3

    def attempt(*_args):
        assert len(ticks) == 1
        _retry(monkeypatch, ticket, _refusal("load"))
        return subprocess.CompletedProcess([], os.EX_TEMPFAIL, b"", b"")

    monkeypatch.setattr(adm, "probe_host", lambda: adm.HostProbe(64 * 1024**3, 2, 1, True))
    monkeypatch.setattr(adm, "probe_disk", lambda: adm.DiskProbe(used_bytes=1, free_bytes=99))
    monkeypatch.setattr(queue.time, "sleep", tick)
    monkeypatch.setattr(queue, "_attempt", attempt)
    _wait_on(monkeypatch, waiting, int(behind), ticket)


def test_skipping_a_queued_writer_must_not_starve_the_scaler_of_pressure_samples(waiting, write_scaler, monkeypatch):
    """The first waiting writer must still lower the dynamic cap while the host is overloaded."""
    write_scaler.occupy(1)
    assert write_scaler.at(0)["max_live_write_workers"] == 2
    write_scaler.occupy(0)
    write_scaler.inputs.load = 2
    ticket = _submit("first", "--server", "main", refusal=_refusal()).ticket
    ticks = []

    def tick(seconds):
        ticks.append(seconds)
        if len(ticks) == 2:
            queue.cancel("first")
        assert len(ticks) <= 2

    def attempt(*_args):
        assert write_scaler.at(30)["write_scaler"]["reason"] == "pressure"
        return subprocess.CompletedProcess([], os.EX_TEMPFAIL, b"", b"")

    monkeypatch.setattr(queue.time, "sleep", tick)
    monkeypatch.setattr(queue, "_attempt", attempt)
    _wait_on(monkeypatch, waiting, 0, ticket)
    assert json.loads(write_scaler.state.read_text())["limit"] == 1


@pytest.mark.parametrize("opens", ["peer", "refused"])
def test_an_automatic_second_start_uses_new_room_or_a_permanently_refused_firsts_place(waiting, monkeypatch, opens):
    """The second runs every tick behind the first, or misses a new peer or the end of the first's wait."""
    first = _submit("first", brief=b"1", refusal=_refusal()).ticket
    second = _submit("second", brief=b"2", refusal=_refusal()).ticket
    peers = {}
    settings = placement.PlacementConfiguration(placement.PlacementSettings(enabled=True), servers=peers)
    monkeypatch.setattr(placement.PlacementConfiguration, "load", lambda: settings)
    ticks = []

    def tick(seconds):
        ticks.append(seconds)
        assert len(ticks) <= 2
        if len(ticks) == 2:
            if opens == "peer":
                peers["new"] = SimpleNamespace(weight="normal", classes=("codex:workspace-write",))
            else:
                with pytest.raises(host_admission.Refused):
                    _retry(monkeypatch, first, _refusal("disk", reason=store.RefusalReason.DISK_PRESSURE))
                with queue._locked():
                    assert queue._settle(queue._held(first), "disk full")

    def attempt(*_args):
        assert len(ticks) == 2
        decision = _placed("new") if opens == "peer" else None
        assert isinstance(_retry(monkeypatch, second, decision=decision), queue.Submission)
        _worker_starts("second")
        return subprocess.CompletedProcess([], 0, b"", b"")

    monkeypatch.setattr(queue.time, "sleep", tick)
    monkeypatch.setattr(queue, "_attempt", attempt)
    _wait_on(monkeypatch, waiting, 1, second)
    assert store.read("second")["status"] == "running" and max(ticks) <= 30
    if opens == "refused":
        assert store.read("first")["status"] == "failed"


def test_the_waiting_process_tries_only_in_its_turn(waiting, monkeypatch):
    """Defect class: a queued start tries out of turn, so each pause runs every waiting job's checks on a full host."""
    _submit("first", brief=b"1", refusal=_refusal())
    second = _submit("second", "--server", "main", brief=b"2", refusal=_refusal()).ticket
    tries, looked = [], []

    def sleep(_seconds):
        looked.append(len(tries))
        if len(looked) == 3:
            queue.cancel("first")

    monkeypatch.setattr(queue, "_attempt", lambda *a: tries.append(a) or subprocess.CompletedProcess([], 2, b"", b"x"))
    monkeypatch.setattr(queue.time, "sleep", sleep)
    _wait_on(monkeypatch, waiting, 1, second)
    assert looked == [0, 0, 0] and len(tries) == 1


@pytest.mark.parametrize("server", [(), ("--server", "main")])
def test_a_start_is_tried_when_its_last_try_no_longer_tells_where_it_can_run(waiting, monkeypatch, server):
    """Defect class (F21): a start waits behind another for main while a peer is back, or after the queue was turned off."""
    _submit("first", brief=b"1", refusal=_refusal())
    second = _submit("second", *server, brief=b"2", refusal=_refusal()).ticket
    if server:
        monkeypatch.setattr(queue, "enabled", lambda: False)
    tries = []
    monkeypatch.setattr(queue, "_attempt", lambda *a: tries.append(a) or subprocess.CompletedProcess([], 2, b"", b"x"))
    _wait_on(monkeypatch, waiting, 1, second)
    assert len(tries) == 1 and [ticket["task_id"] for ticket in queue.tickets()] == ["first"]


def test_a_malformed_limits_file_does_not_end_a_wait(waiting, tmp_path, monkeypatch):
    """Defect class: one typo in the limits file ends every waiting start as failed, or hides a start's final answer."""
    override = tmp_path / "config" / "admission_limits.json"
    override.parent.mkdir(mode=0o700)
    monkeypatch.setenv(CONFIG_DIR_ENV, str(override.parent))
    monkeypatch.setattr(queue, "enabled", _ENABLED)
    monkeypatch.setattr(adm, "keep_last_good", lambda *_: None)  # no copy stands in for it
    job = _submit("job", "--server", "main", refusal=_refusal()).ticket
    override.write_text("{")
    tries, looked = [], []

    def sleep(_seconds):
        looked.append(len(tries))
        if len(looked) == 3:
            override.unlink()

    def attempt(*_args):
        tries.append(True)
        override.write_text("{")  # too late to be why this try failed
        return subprocess.CompletedProcess([], 2, b"", b"its own answer")

    monkeypatch.setattr(queue.time, "sleep", sleep)
    monkeypatch.setattr(queue, "_attempt", attempt)
    _wait_on(monkeypatch, waiting, 0, job)
    assert looked == [0, 0, 0] and len(tries) == 1
    assert "its own answer" in store.read("job")["error"]


def test_a_settings_error_behind_a_check_s_own_refusal_goes_on_waiting(waiting, tmp_path, monkeypatch):
    """Defect class: a check that reports a broken settings file as its own refusal ends the waiting start."""
    from lu_machinery.review import record_cf_verdict

    job = _submit("job", refusal=_refusal()).ticket
    monkeypatch.setenv(queue.TICKET_ENV, _own(job))
    submission = queue.Submission(["dispatch"])
    config = tmp_path / "config"
    config.mkdir(mode=0o700)
    (config / "review_budget_policy.yaml").write_text("{")
    monkeypatch.setenv(CONFIG_DIR_ENV, str(config))

    @submission.trying()
    def check():
        try:
            record_cf_verdict._load_budget_policy_document(record_cf_verdict._PACKAGED_REVIEW_BUDGET_POLICY)
        except record_cf_verdict.RecordError as exc:  # as checks.check_review_budget does
            raise store.RefusalError(store.RefusalReason.REVIEW_BUDGET_UNAVAILABLE, str(exc)) from None

    with pytest.raises(queue.Queued) as waits:
        check()
    assert waits.value.report() == os.EX_TEMPFAIL
    with pytest.raises(ValueError, match="other"), submission.trying():
        raise ValueError("other")


def test_only_a_start_that_can_still_take_the_capacity_holds_others_back(waiting, monkeypatch):
    """Defect class: a dead entry, or a job that has its capacity and prepares its tree, keeps the next one waiting."""
    ahead, behind = (_submit(name, brief=name.encode(), refusal=_refusal()).ticket for name in ("ahead", "behind"))
    assert queue._ahead(behind, ["main"]) == [ahead]
    _retry(monkeypatch, ahead)  # it holds its capacity now
    assert queue._ahead(behind, ["main"]) == []
    store.record_path("ahead").unlink()  # the hold was dropped, so it waits again
    assert queue._ahead(behind, ["main"]) == [ahead]
    _lose_waiter(ahead)
    assert queue._ahead(behind, ["main"]) == []


@pytest.mark.parametrize("other", ["subscription", "release_hold"])
def test_a_start_that_freed_capacity_would_not_start_holds_nobody_back(waiting, monkeypatch, other):
    """Defect class (F20): capacity stays unused, because the first in line also waits for something else."""
    paused = _refusal("release_pause", reason=store.RefusalReason.RELEASE_PAUSED)
    ticket = _submit("both", brief=b"1", refusal=_refusal("worker_memory_pool", other)).ticket
    assert isinstance(_submit("fits", brief=b"2"), queue.Submission)
    # Tries that end before the subscription is read again: at the early checks, at a release pause, and both.
    for name, again in (("a", {"early": _full}), ("b", {"refusal": paused}), ("c", {"early": _full})):
        assert _retry(monkeypatch, ticket, **again).again
        assert isinstance(_submit(name, brief=name.encode()), queue.Submission)
    _retry(monkeypatch, ticket, _refusal("load"))  # only the host is full now
    _retry(monkeypatch, ticket, paused)  # which a pause does not change
    assert _submit("behind", brief=b"4").ticket["limits"] == ["queue_order"]


def test_a_start_that_waits_for_its_allowance_holds_nobody_back(waiting, monkeypatch):
    """Defect class (F20): the allowance refusal names no limit, so the next full host hides it and capacity stays unused."""
    ticket = _submit("job", brief=b"1", refusal=_refusal()).ticket

    def a_review_queues():  # after the full check, so the try ends at the order check
        _submit("review", "--review-profile", "code", brief=b"2", mode="read-only", refusal=_refusal())

    for name, again in (("a", {"paced": True}), ("b", {"refusal": _refusal()}), ("c", {"early": _full}),
                        ("d", {"meanwhile": a_review_queues})):
        assert _retry(monkeypatch, ticket, **again).again
        queue.cancel("review")
        assert isinstance(_submit(name, brief=name.encode()), queue.Submission)
    # The allowance has room, and a release pause stops the start after that.
    paused = _refusal("release_pause", reason=store.RefusalReason.RELEASE_PAUSED)
    assert _retry(monkeypatch, ticket, stopped=paused).again
    store.record_path("job").unlink()
    assert _submit("behind", brief=b"3").ticket["limits"] == ["queue_order"]


@pytest.mark.parametrize("stale", [{"waits_for": ["load", "subscription"]}, {"waits_for": ["allowance", "load"]},
                                   {"unfit": {"peer": "a"}}])
def test_a_start_is_tried_in_full_while_only_that_renews_what_it_remembers(waiting, monkeypatch, stale):
    """Defect class (F19, F20): a try ends early at a full host or its place, so an old refusal costs the start its turn."""
    _submit("first", brief=b"1", refusal=_refusal())
    job = _submit("job", "--server", "main", brief=b"2", refusal=_refusal()).ticket
    reached = []

    def tries(**changes):
        queue._save({**queue._held(job), "waits_for": ["load"], "unfit": {}, **changes})
        reached.clear()
        assert _retry(monkeypatch, queue._held(job), refusal=_refusal(), meanwhile=lambda: reached.append(True)).again
        return bool(reached)

    assert not tries() and tries(**stale)
    assert tries(**stale, pinned_head="a") is ("waits_for" in stale)  # a pinned commit cannot move
    queue._save({**queue._held(job), "waits_for": ["load"], "unfit": {}, "pinned_head": None, **stale})
    tried = []
    monkeypatch.setattr(queue, "_attempt", lambda *a: tried.append(a) or subprocess.CompletedProcess([], 2, b"", b"x"))
    _wait_on(monkeypatch, waiting, 1, job)  # its waiting process does not wait for its turn either
    assert len(tried) == 1


def test_a_start_that_only_its_place_stops_no_longer_waits_for_a_subscription(waiting, monkeypatch):
    """Defect class (F20): the full check admits a start, an old subscription limit stays, and later ones pass it."""
    ticket = _submit("job", brief=b"1", refusal=_refusal("load", "subscription")).ticket
    review = ("--review-profile", "code")
    assert _retry(monkeypatch, ticket, meanwhile=lambda: _submit(
        "review", *review, brief=b"2", mode="read-only", refusal=_refusal())).again
    queue.cancel("review")
    assert _submit("behind", brief=b"3").ticket["limits"] == ["queue_order"]


@pytest.mark.parametrize("published", [False, True])
def test_a_try_that_ends_at_the_order_check_keeps_what_the_start_waits_for(waiting, monkeypatch, published):
    """Defect class (F21): a writer waits for memory, its try ends behind another writer, and a later reader takes it."""
    def another_writer_queues_first():
        _submit("slot", brief=b"1", refusal=_refusal("write_workers"))
        raise _refusal("worker_memory_pool")

    def a_review_queues():  # after the full check
        _submit("review", "--review-profile", "code", brief=b"4", mode="read-only", refusal=_refusal())

    memory = _submit("memory", brief=b"2", early=another_writer_queues_first).ticket
    if published:
        queue.cancel("slot")
    assert _retry(monkeypatch, memory, meanwhile=a_review_queues if published else None).again
    assert queue._held(memory)["limits"] == ["queue_order"]
    queue.cancel("review" if published else "slot")
    assert _submit("reader", brief=b"3", mode="read-only").ticket["limits"] == ["queue_order"]


def test_a_peer_that_refused_the_commit_is_not_held_until_it_accepts_one(waiting, monkeypatch):
    """Defect class (F19): a try that finds the peer too full for this start forgets the refusal, and the peer idles."""
    def after(server="main", full=("peer",), code=None, head="a"):
        to_main = placement.Decision("main", "main fallback", {"main": 0.0}, {"peer": code})
        _retry(monkeypatch, ticket, _refusal(), decision=_placed(server, *full), confirmed=code and to_main, head=head)
        return queue._held(ticket)["servers"]

    ticket = _submit("big", refusal=_refusal(), decision=_placed("main", "peer")).ticket
    assert ticket["servers"] == ["main", "peer"]
    assert after("peer", (), "placed_site_deps_invalid") == ["main"]
    assert after() == after() == ["main"]  # too full for this start, so nobody asks the peer again
    assert after("peer", (), "can_run_unknown") == after() == ["main"]  # no answer takes nothing back
    small = _submit("small", "--server", "peer", brief=b"small", decision=_placed("peer"))
    assert isinstance(small, queue.Submission)
    assert after("peer", ()) == after() == ["main", "peer"]  # it accepted the commit
    assert after("peer", (), "commit_unreadable") == ["main"]
    assert after(head="b") == ["main", "peer"]  # another commit
    assert after("peer", (), "can_run_timeout", head="b") == ["main"] and after(head="b") == ["main", "peer"]


def test_a_job_waits_only_behind_those_that_can_use_the_same_server(waiting, monkeypatch):
    """Defect class: a job that can run only on main holds back one a peer has room for."""
    _submit("main-only", brief=b"1", refusal=_refusal(), decision=placement.Decision("main", "class not placeable"))
    assert isinstance(_submit("fits-peer", brief=b"2", decision=_placed("peer")), queue.Submission)
    # Full, both wait; the second is still tried, because nobody is ahead of it on the peer.
    second = _submit("either", brief=b"3", decision=_placed("main", "peer", other="class_not_placeable")).ticket
    assert second["servers"] == ["main", "peer"] and queue.view(second)["position"] == 2
    tried = []
    monkeypatch.setattr(queue, "_attempt", lambda *a: tried.append(a) or subprocess.CompletedProcess([], 2, b"", b"x"))
    _wait_on(monkeypatch, waiting, 1, second)
    assert len(tried) == 1
    # And a later one cannot take the peer from an earlier one that could use it.
    both = _submit("both", brief=b"4", refusal=_refusal(), decision=_placed("main", "peer")).ticket
    assert _submit("pinned", "--server", "peer", brief=b"5", decision=_placed("peer")).ticket["limits"] == ["queue_order"]
    _retry(monkeypatch, both, _refusal())  # placement was turned off: no peer can run it now
    assert queue._held(both)["servers"] == ["main"]


@pytest.mark.parametrize(("flags", "server"), [((), "main"), (("--force-admission", "operator order"), "peer")])
def test_placement_passes_over_a_server_an_earlier_start_waits_for(waiting, flags, server):
    """Defect class: a small job is sent again and again to the peer a bigger one waits for, while main has room."""
    _submit("big", "--server", "peer", brief=b"1",
            refusal=placement.PlacementError("placement_server_ineligible", "peer: does_not_fit"))
    argv = ["dispatch", "--agent", "codex", "--model", "gpt-6.2-sol", "--mode", "read-only", "--prompt", "x", *flags]
    small = queue.Submission(argv)
    small.bind(cli.build_parser().parse_args(argv), "codex", "public", "small", b"x")
    room = placement.Snapshot("peer", 0, True, 8, classes=frozenset({"c"}), memory_psi_some_avg10=0.0,
                              memory_psi_some_avg60=0.0, memory_psi_some_avg300=0.0, memory_psi_age_s=0.0)
    decision = placement.place(placement.PlacementSettings(enabled=True), task_class=placement.ClassReserve("c", 1),
                               snapshots=lambda: {"peer": room}, quarantined=lambda _: False, now=0, awaited=small.awaited())
    assert (decision.server, decision.refused) == (server, {"peer": "queue_order"} if server == "main" else {})


def test_a_waiting_reader_looks_at_the_host_before_its_costly_checks(waiting, monkeypatch):
    """Defect class: a review in the queue asks GitHub and fetches again at every pause while main is still full."""
    ticket = _submit("job", mode="read-only", refusal=_refusal()).ticket
    full = adm.AdmissionDecision("read-only", False, failures=(adm.LimitFailure("load", "full"),))
    monkeypatch.setattr(host_admission, "evaluate", lambda *_a, **_k: full)
    assert _retry(monkeypatch, ticket, mode="read-only", meanwhile=lambda: pytest.fail("went on")).again
    # Unless it also waits for a subscription, which only the full check reads (F20).
    queue._save({**ticket, "waits_for": ["load", "subscription"]})
    assert isinstance(_retry(monkeypatch, ticket, mode="read-only"), queue.Submission)
    store.record_path("job").unlink()
    queue._save(ticket)
    monkeypatch.setattr(host_admission, "evaluate", lambda *_a, **_k: SimpleNamespace(admitted=True))
    assert isinstance(_retry(monkeypatch, ticket, mode="read-only"), queue.Submission)


def test_a_start_whose_waiting_process_died_is_reported(waiting):
    """Defect class: after a reboot the submitter waits for ever for a start that nobody will try again."""
    ticket = _submit("lost", refusal=_refusal()).ticket
    _lose_waiter(ticket)
    assert not _submit("next", brief=b"next", refusal=_refusal()).joined
    record = store.read("lost", ticket["run_nonce"])
    assert record["status"] == "failed" and "queue_waiter_lost" in record["error"]


def test_an_old_waiting_process_leaves_the_job_queued_again_alone(waiting, monkeypatch):
    """Defect class: the process of a cancelled start finds its successor under the same file name and ends it."""
    old = _submit("old", refusal=_refusal()).ticket
    queue.cancel("old", old["run_nonce"])
    new = _submit("new", refusal=_refusal()).ticket
    assert new["file"] == old["file"] and new["run_nonce"] != old["run_nonce"]
    monkeypatch.setattr(queue, "_attempt", lambda *_a: pytest.fail("the cancelled start was tried again"))
    assert _wait_on(monkeypatch, waiting, 0, old) == 0
    monkeypatch.setenv(queue.TICKET_ENV, _own(old))
    with pytest.raises(ValueError, match="queue_ticket_gone"):
        queue.Submission([])
    assert queue.tickets() == [new] and store.read("new", missing_ok=True) is None


@pytest.mark.parametrize("end", ["failed", "cancelled"])
def test_a_try_whose_job_ended_and_was_queued_again_does_not_run_or_change_the_new_one(waiting, monkeypatch, end):
    """Defect class: a try outlives its cancelled or lost ticket and starts it after all, or changes the new job's."""
    old = _submit("old", refusal=_refusal()).ticket

    def replace():
        if end == "cancelled":
            queue.cancel("old", old["run_nonce"])
        else:
            queue._save({**old, "process_start": "another-boot:1"})
        _submit("new", refusal=_refusal("write_workers"))

    assert _retry(monkeypatch, old, meanwhile=replace).again  # its process then finds no ticket of its own
    [new] = queue.tickets()
    assert (new["task_id"], new["limits"], new["tries"]) == ("new", ["write_workers"], 0)
    assert store.read("old")["status"] == end


def test_the_last_check_and_the_start_are_one_step(waiting):
    """Defect class: two starts pass the early checks together, one queues, and the other runs it twice or passes it (F18)."""
    copy = _submit("copy", meanwhile=lambda: _submit("first", refusal=_refusal()))
    assert copy.joined and copy.ticket["task_id"] == "first" and store.read("copy", missing_ok=True) is None
    queue.cancel("first")

    late = _submit("late", brief=b"late", meanwhile=lambda: _submit("earlier", brief=b"earlier", refusal=_refusal()))
    assert late.ticket["limits"] == ["queue_order"] and store.read("late", missing_ok=True) is None
    assert [ticket["task_id"] for ticket in queue.tickets()] == ["earlier", "late"]


def test_the_reservation_publishes_inside_the_queue_lock(waiting, monkeypatch):
    """Defect class: the start is published after the queue lock is gone, so a copy can queue in between."""
    argv = ["dispatch", "--agent", "codex", "--model", "gpt-6.2-sol", "--mode", "read-only", "--prompt", "x"]
    args = cli.build_parser().parse_args(argv)
    submission = queue.Submission(argv)
    submission.bind(args, "codex", "public", "held", b"x")
    locked = []

    def look(*_args, **_kwargs):
        with (queue.directory() / "queue.lock").open("rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                locked.append(True)
                return adm.AdmissionDecision(admitted=False, mode="read-only", failures=("full",))
        raise AssertionError("the queue lock is free while the reservation decides")

    decision = SimpleNamespace(thresholds=None)
    monkeypatch.setattr(host_admission, "evaluate", look)
    monkeypatch.setattr(host_admission, "_capacity_lock", lambda _placed: contextlib.nullcontext())
    with pytest.raises(host_admission.Refused), host_admission.reserve(
            "held", "read-only", decision, agent="codex", disk_guard=lambda: False,
            gate=submission.publishing("main")):
        pass
    assert locked == [True]
    assert isinstance(_submit("next", brief=b"next", refusal=_refusal()), queue.Queued)  # and released with it


def test_the_reservation_names_an_id_that_another_start_took(waiting, monkeypatch):
    """Defect class (F8 of #3348): two starts ask for one id at once, and the second hears of a failed slot reservation."""
    admitted = adm.AdmissionDecision(admitted=True, mode="read-only", failures=())
    monkeypatch.setattr(host_admission, "evaluate", lambda *_a, **_k: admitted)
    monkeypatch.setattr(host_admission, "_capacity_lock", lambda _placed: contextlib.nullcontext())
    _hold("same", "f" * 32)
    # The other run may hold its record's lock while it waits for the queue, which this reservation holds.
    monkeypatch.setattr(host_admission, "task_state_lock", lambda _path: pytest.fail("waits for the other run"))
    with pytest.raises(ValueError, match=r"^task id already exists") as refused, host_admission.reserve(
            "same", "read-only", SimpleNamespace(thresholds=None), agent="codex", disk_guard=lambda: False):
        pass
    assert cli._classify_dispatch_exception(refused.value).code == "task_id_exists"


def test_a_lost_run_relaunched_under_its_id_stays_ended(waiting, monkeypatch):
    """Defect class: a try sees no record, because a relaunch just moved it aside, and starts the ended run."""
    old = _submit("job", refusal=_refusal()).ticket

    def lost_and_moved_aside():
        _lose_waiter(old)
        assert queue.find("job") is None
        worker.retire_unspawned_run(store.read("job"))

    assert _retry(monkeypatch, old, meanwhile=lost_and_moved_aside).again
    assert store.read("job", missing_ok=True) is None


def test_a_setup_failure_that_leaves_a_tree_ends_the_start_with_that_failure(waiting, monkeypatch, tmp_path):
    """Defect class: the record of such a start stays "spawning" until a cleanup reports a crash instead."""
    ticket = _submit("job", refusal=_refusal()).ticket
    submission = _retry(monkeypatch, ticket)
    hold = {**store.read("job"), "worktree_path": str(tmp_path), "repo": "public"}
    store._write(store.record_path("job"), hold)
    args = cli.build_parser().parse_args(["dispatch", "--agent", "codex", "--model", "m", "--mode", "read-only", "--prompt", "x"])
    with pytest.raises(ValueError, match="checkout failed"), admission.record_refusal(
            args, "codex", StartRefusal.SETUP, task_id="job", hold=hold, submission=submission):
        raise ValueError("checkout failed")
    [record] = store.list_tasks()
    assert (record["task_id"], record["status"], record["never_started_reason"]) == ("job", "failed", "setup_refusal")
    assert "checkout failed" in record["error"]


@pytest.mark.parametrize("end", ["cancelled", "lost", "refused", "previous run"])
def test_a_ticket_stays_until_its_record_is_written(waiting, monkeypatch, end):
    """Defect class: the store is full for a moment, the ticket goes without a record, and the job vanishes."""
    ticket = _submit("job", refusal=_refusal()).ticket
    failures: list[bool] = []
    full_once = _once(failures, store._write)
    if end == "previous run":  # the id's earlier run cannot be moved aside for a moment
        store._write(store.record_path("job"), {
            "schema_version": 2, "task_id": "job", "run_nonce": "earlier", "status": "failed", "pid": None,
            "never_started_reason": "setup_refusal", "requested_task_id": "job"}, exclusive=True)
        monkeypatch.setattr(store, "archive_superseded", _once(failures, store.archive_superseded))
        with pytest.raises((OSError, ValueError)):
            queue.cancel("job")
        assert queue.find("job")["status"] == "queued" and queue.cancel("job")["status"] == "cancelled"
        assert failures and queue.tickets() == []
        return
    monkeypatch.setattr(store, "_write", full_once)
    if end == "cancelled":
        with pytest.raises(OSError, match="no space"):
            queue.cancel("job")
        assert queue.find("job")["status"] == "queued"
        assert queue.cancel("job")["status"] == "cancelled"
    elif end == "lost":
        queue._save({**ticket, "process_start": "another-boot:1"})
        assert queue.find("job")["waiter_alive"] is False
        assert queue.find("job") is None and "queue_waiter_lost" in store.read("job")["error"]
    else:
        monkeypatch.setattr(queue, "_attempt", lambda *_a: subprocess.CompletedProcess([], 2, b"", b"no such model\n"))
        assert _wait_on(monkeypatch, waiting, 0, ticket) == 0
        assert store.read("job")["error"].endswith("no such model")
    assert failures and queue.tickets() == []


@pytest.mark.parametrize(("typed", "bucket"), [(True, "route_eligibility"), (False, "setup_refusal")])
def test_a_try_refused_before_the_queue_step_ends_under_its_own_id_and_reason(waiting, monkeypatch, typed, bucket):
    """Defect class: such a try leaves a second record under a new id and blames the capacity it first waited for."""
    ticket = _submit("job", refusal=_refusal()).ticket

    def attempt(payload, _brief, own):
        monkeypatch.setenv(queue.TICKET_ENV, own)
        submission = queue.Submission(payload["argv"])
        args = cli.build_parser().parse_args(payload["argv"])
        args.task_id = None
        if typed:
            with pytest.raises(host_admission.Refused), admission.record_refusal(
                    args, "codex", StartRefusal.ELIGIBILITY, submission=submission):
                raise host_admission.Refused("safe mode", 2)
        return subprocess.CompletedProcess([], 2, b"", b"safe mode\n")

    monkeypatch.setattr(queue, "_attempt", attempt)
    _wait_on(monkeypatch, waiting, 0, ticket)
    [record] = store.list_tasks()
    assert (record["task_id"], record["never_started_reason"]) == ("job", bucket) and "refusal_reason" not in record


def _isolated_dispatch_host(tmp_path, monkeypatch, waiting):
    """Wire real cli.main -> host_admission.check -> host_admission.reserve over synthetic host probes."""
    from lu_machinery.dispatcher import agy_sandbox, checks, git, headroom, ownership, pool_selector, providers
    from lu_machinery.orchestration import release_pause

    for var in (
        ownership.TASK_ID_ENV, "LU_FLEET_COMMS_RELAY", "LU_PLACED_WORKTREE", "LU_PLACED_LAUNCH",
        "LU_AGY_REVIEW_BROKER", "LU_WRITE_BOUNDARY_BROKER", "SESSION_SEAT", "SESSION_EPIC",
    ):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("LU_TASKS_DIR", str(waiting.tasks))
    monkeypatch.setenv("DISPATCH_MIN_METER_LAUNCH_INTERVAL_S", "0")
    monkeypatch.setattr(cli, "_initialize_process_roots", lambda: None)
    monkeypatch.setattr(cli, "choose_account", lambda *_a, **_k: None)
    monkeypatch.setattr(ownership, "placed_parent", lambda _task: None)
    monkeypatch.setattr(placement.PlacementConfiguration, "load", lambda: placement.PlacementConfiguration(placement.PlacementSettings()))
    repo_root = tmp_path / "repo"
    (repo_root / ".git").mkdir(parents=True)
    repo_info = {"key": "public", "github": "example/public"}
    monkeypatch.setattr(git, "resolve_repo", lambda _repo: (repo_root, repo_info))
    monkeypatch.setattr(git, "verifiable_origin_base", lambda _base: "origin/main")
    monkeypatch.setattr(git, "worktree_plan", lambda *_a, **_k: (tmp_path / "wt", "codex/queued", "a" * 40))
    monkeypatch.setattr(git, "verification_origin", lambda _path: "https://example.invalid/public.git")
    monkeypatch.setattr(git, "canonical_origins", lambda _info: {"https://example.invalid/public.git"})
    monkeypatch.setattr(agy_sandbox, "native_unavailable", lambda: None)
    monkeypatch.setattr(providers, "read_only_refusal", lambda *_a: None)
    monkeypatch.setattr(providers, "workspace_sources_refusal", lambda *_a: None)
    monkeypatch.setattr(headroom, "check_plan", lambda *_a, **_k: None)
    monkeypatch.setattr(headroom, "check_runtime", lambda *_a, **_k: None)
    monkeypatch.setattr(host_admission, "check_credit", lambda *_a, **_k: None)
    monkeypatch.setattr(host_admission, "pace_decision", lambda *_a, **_k: {"mode": "shadow", "admit": True, "reason": "ok"})
    monkeypatch.setattr(checks, "check_trial_shadow", lambda *_a, **_k: {})
    monkeypatch.setattr(checks, "check_model_admission", lambda *_a, **_k: None)
    monkeypatch.setattr(checks, "check_bounded_advisory", lambda *_a, **_k: {})
    monkeypatch.setattr(checks, "check_advisory_role", lambda *_a, **_k: {})
    monkeypatch.setattr(checks, "check_helper_admission", lambda *_a, **_k: False)
    monkeypatch.setattr(checks, "check_private_input", lambda *_a, **_k: None)
    monkeypatch.setattr(admission, "worker_scope_memory_limits", lambda *_a, **_k: None)
    monkeypatch.setattr(store, "capture_task_start_remote_refs", lambda record: record.setdefault("task_start_remote_refs", {}))
    monkeypatch.setattr(release_pause, "evaluate_dispatch_admission", lambda *_a, **_k: (None, None))
    monkeypatch.setattr(adm, "release_pause_refusal", lambda *_a, **_k: None)
    monkeypatch.setattr(adm, "probe_host", lambda *_a, **_k: adm.HostProbe(64 * 1024**3, 0.0, 4, True))
    monkeypatch.setattr(adm, "probe_disk", lambda *_a, **_k: adm.DiskProbe(used_bytes=1, free_bytes=99))
    monkeypatch.setattr(adm, "probe_memory_pressure", lambda *_a, **_k: adm.MemoryPressureSample(
        avg10=0.0, avg60=0.0, avg300=0.0, total=0, sampled_at=time.monotonic()))
    monkeypatch.setattr(
        adm, "probe_test_slots",
        lambda *_a, **_k: adm.SlotQueueProbe(depth=0, pool_size=4, holder_task_ids=frozenset(), locked=0),
    )
    gib = 1024**3
    healthy_slice = adm.pool_headroom.SliceMemory(current=gib, file_cache=0, high=64 * gib, max=None)
    monkeypatch.setattr(adm, "probe_pool", lambda reserve: adm.pool_headroom.PoolCheck(int(reserve * gib), healthy_slice))
    monkeypatch.setattr(adm, "slice_usage_clause", lambda *_a, **_k: None)
    window_start = datetime.now(UTC) - timedelta(hours=42)
    monkeypatch.setattr(pool_selector, "read_budget", lambda: {
        "generated_at": store.now(),
        "codex_accounts": {"codex:a": {"status": "cool", "freshness": "fresh", "age_s": 1, "remaining_pct": 80}},
        "pools": {"codex:a": {
            "status": "cool", "spend_down": False, "used_pct": 10.0, "window_started_at": window_start.isoformat(),
            "weekly_resets_at": (window_start + timedelta(hours=168)).isoformat(), "target_reason": "reset",
        }},
    })
    monkeypatch.setattr(pool_selector, "shared_budget", pool_selector.read_budget)
    monkeypatch.setattr(pool_selector, "shadow_decision", lambda *_a, **_k: {})
    monkeypatch.setattr("lu_machinery.fleet_comms.authority.stop_refusal", lambda *_a, **_k: None)
    return git


def _listed_ids(capsys, status: str) -> list[str]:
    capsys.readouterr()
    assert cli.main(["list", "--status", status]) == 0
    return [row["task_id"] for row in json.loads(capsys.readouterr().out)]


def test_queued_start_losing_capacity_between_readiness_probe_and_launch_requeues_and_preserves_provider_failure(
    waiting, monkeypatch, tmp_path, capsys,
):
    """Defect class (#3325 AC-06): a queued start that loses capacity between readiness probe and launch leaves a
    failed record, drops or duplicates its queue entry, or hides a genuine provider failure after it starts."""
    from lu_machinery.orchestration.task_record_store import display_status

    git = _isolated_dispatch_host(tmp_path, monkeypatch, waiting)
    monkeypatch.setenv("DISPATCH_MAX_LIVE_WRITE_WORKERS", "0")
    created_worktrees: list[str] = []
    launched_workers: list[str] = []

    def create_worktree(_repo, worktree, *_a, on_reserved=None, **_k):
        created_worktrees.append(str(worktree))
        if on_reserved is not None:
            on_reserved()

    def start_with_provider_failure(spec, record, _prompt, _timeout, **_k):
        launched_workers.append(spec.task_id)
        now = store.now()
        settled = {
            **record, "status": "failed", "pid": os.getpid(), "process_start": worker._identity(os.getpid()),
            "provider_started_at": now, "finished_at": now, "returncode": 1, "never_started_reason": None,
            "error": "provider exited 1: synthetic failure", "usage": {"input_tokens": 120, "output_tokens": 45},
        }
        store._write(store.record_path(spec.task_id), settled)

    monkeypatch.setattr(git, "create_worktree", create_worktree)
    monkeypatch.setattr(worker, "start", start_with_provider_failure)

    argv = [
        "dispatch", "--agent", "sol", "--model", "gpt-6.2-sol", "--mode", "workspace-write",
        "--repo", "public", "--server", "main", "--task-id", "queued-job", "--prompt", "synthetic brief",
    ]
    assert cli.main(argv, initialize_process=True) == 0
    [ticket] = queue.tickets()
    assert ticket["task_id"] == "queued-job" and ticket["limits"] == ["write_workers"] and ticket["tries"] == 0
    assert store.list_tasks() == [] and _listed_ids(capsys, "failed") == []

    competitor = {
        "schema_version": 2, "task_id": "competitor", "run_nonce": "c" * 32, "status": "running",
        "agent": "codex", "mode": "workspace-write", "pid": os.getpid(),
        "process_start": worker._identity(os.getpid()), "started_at": store.now(),
    }
    real_evaluate = host_admission.evaluate
    steal_slot_before_reserve = [False]
    late_pause_active = [False]
    check_admitted_before_steal: list[bool] = []
    late_pause_saw_hold: list[bool] = []

    def evaluate_with_slot_race(mode, **kwargs):
        if steal_slot_before_reserve[0] and kwargs.get("trial_phase") == "locked":
            # A competing writer claims the lone write slot after check() admitted and before reserve() locks.
            steal_slot_before_reserve[0] = False
            store.replace(competitor)
        decision = real_evaluate(mode, **kwargs)
        if steal_slot_before_reserve[0] and kwargs.get("trial_phase") is None:
            check_admitted_before_steal.append(decision.admitted)
        return decision

    def late_pause_check(*_a, **_k):
        if not late_pause_active[0]:
            return None
        held = store.read("queued-job", ticket["run_nonce"], missing_ok=True)
        if held is None:
            return None  # pause arrives only after reserve() publishes the creation hold
        assert held["status"] == "spawning" and held["pid"] is None
        late_pause_saw_hold.append(True)
        return "release_pause_active: cut in progress"

    monkeypatch.setattr(host_admission, "evaluate", evaluate_with_slot_race)
    monkeypatch.setattr(adm, "release_pause_refusal", late_pause_check)

    ticks: list[int] = []
    attempts: list[int] = []

    def tick(_seconds):
        ticks.append(len(ticks) + 1)
        assert len(ticks) <= 4, "waiter looped past deterministic phases"
        if len(ticks) == 2:
            # Readiness probe sees 0/1 write workers and launches; competitor steals the slot before reserve().
            monkeypatch.setenv("DISPATCH_MAX_LIVE_WRITE_WORKERS", "1")
            steal_slot_before_reserve[0] = True
        elif len(ticks) == 3:
            # Competitor settles so readiness probe sees 0/1 again; a late release pause arrives after reserve().
            store.replace({**competitor, "status": "done", "finished_at": store.now()})
            late_pause_active[0] = True
        elif len(ticks) == 4:
            # Release pause lifts; the queued start launches and hits a genuine provider failure.
            late_pause_active[0] = False

    def run_real_attempt(payload, brief, own):
        monkeypatch.setenv(queue.TICKET_ENV, own)
        monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(brief)))
        capsys.readouterr()
        rc = cli.main(payload["argv"], initialize_process=True)
        captured = capsys.readouterr()
        attempts.append(rc)
        if len(attempts) == 1:
            assert rc == os.EX_TEMPFAIL and check_admitted_before_steal == [True]
            assert store.read("queued-job", missing_ok=True) is None
            assert _listed_ids(capsys, "failed") == []
            assert [(t["task_id"], t["run_nonce"], t["tries"], t["limits"]) for t in queue.tickets()] == [
                ("queued-job", ticket["run_nonce"], 1, ["write_workers"]),
            ]
            assert created_worktrees == [] and launched_workers == []
        elif len(attempts) == 2:
            # Hold published by reserve() was discarded on late release pause without creating any failed record.
            assert rc == os.EX_TEMPFAIL and late_pause_saw_hold == [True]
            assert store.read("queued-job", missing_ok=True) is None
            assert _listed_ids(capsys, "failed") == []
            assert [(t["task_id"], t["run_nonce"], t["tries"]) for t in queue.tickets()] == [
                ("queued-job", ticket["run_nonce"], 2),
            ]
            assert created_worktrees == [] and launched_workers == []
        return subprocess.CompletedProcess(payload["argv"], rc, captured.out.encode(), captured.err.encode())

    monkeypatch.setattr(queue.time, "sleep", tick)
    monkeypatch.setattr(queue, "_attempt", run_real_attempt)
    assert _wait_on(monkeypatch, waiting, 0, ticket) == 0

    assert ticks == [1, 2, 3, 4] and attempts == [os.EX_TEMPFAIL, os.EX_TEMPFAIL, 0]
    assert launched_workers == ["queued-job"] and queue.tickets() == []

    # Genuine provider failure evidence is preserved intact and still reported as failed.
    record = store.read("queued-job", ticket["run_nonce"])
    assert (record["status"], record["never_started_reason"], record["returncode"]) == ("failed", None, 1)
    assert record["provider_started_at"] is not None
    assert record["error"] == "provider exited 1: synthetic failure"
    assert record["usage"] == {"input_tokens": 120, "output_tokens": 45}
    assert display_status(record) == "failed"
    assert _listed_ids(capsys, "failed") == ["queued-job"]
    assert _listed_ids(capsys, "never_started") == []
    capsys.readouterr()
    assert cli.main(["status", "queued-job", "--run-nonce", ticket["run_nonce"]]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["status"] == "failed" and "display_status" not in shown


@pytest.mark.parametrize("case", ["unqueued_dry_run_slot_lost", "queued_non_retryable_disk_refusal"])
def test_refused_or_deferred_start_after_readiness_probe_leaves_no_failed_task_record(
    waiting, monkeypatch, tmp_path, capsys, case,
):
    """Defect class (#3325 AC-06): a --no-queue probe that loses its slot after --dry-run or a queued start that
    hits a non-retryable refusal after its readiness probe shows up as a failed task instead of never_started."""
    from lu_machinery.orchestration.task_record_store import display_status
    from lu_machinery.tools.failure_causes import classify_failure_cause

    git = _isolated_dispatch_host(tmp_path, monkeypatch, waiting)
    monkeypatch.setattr(git, "create_worktree", lambda *_a, **_k: None)
    monkeypatch.setattr(worker, "start", lambda *_a, **_k: pytest.fail("refused start launched a worker"))

    if case == "unqueued_dry_run_slot_lost":
        monkeypatch.setenv("DISPATCH_MAX_LIVE_WRITE_WORKERS", "1")
        base_argv = [
            "dispatch", "--agent", "sol", "--model", "gpt-6.2-sol", "--mode", "workspace-write",
            "--repo", "public", "--server", "main", "--task-id", "probe-job", "--prompt", "synthetic probe",
            "--no-queue",
        ]
        assert cli.main([*base_argv, "--dry-run"], initialize_process=True) == 0
        assert store.list_tasks() == [] and queue.tickets() == []

        # Another writer claims the slot between the readiness dry-run and launch.
        store.replace({
            "schema_version": 2, "task_id": "competitor", "run_nonce": "c" * 32, "status": "running",
            "agent": "codex", "mode": "workspace-write", "pid": os.getpid(),
            "process_start": worker._identity(os.getpid()), "started_at": store.now(),
        })
        assert cli.main(base_argv, initialize_process=True) == 3
        assert queue.tickets() == []
        assert store.read("probe-job", missing_ok=True) is None
        [refusal] = [r for r in store.list_tasks() if r.get("requested_task_id") == "probe-job"]
        assert (refusal["never_started_reason"], refusal["refusal_reason"]) == ("admission_capacity", "host_capacity")
        assert refusal["admission_class"] == adm.ADMISSION_CLASS_DEFERRED
        assert display_status(refusal) == "never_started"
        assert classify_failure_cause(refusal) == (None, None)
        assert _listed_ids(capsys, "failed") == []
        assert _listed_ids(capsys, "never_started") == [refusal["task_id"]]
        return

    # Queued start passes readiness probe on write_workers, then hits non-retryable disk_pressure at reserve().
    monkeypatch.setenv("DISPATCH_MAX_LIVE_WRITE_WORKERS", "0")
    argv = [
        "dispatch", "--agent", "sol", "--model", "gpt-6.2-sol", "--mode", "workspace-write",
        "--repo", "public", "--server", "main", "--task-id", "probe-job", "--prompt", "synthetic probe",
    ]
    assert cli.main(argv, initialize_process=True) == 0
    [ticket] = queue.tickets()

    disk_full = [False]
    check_admitted_before_disk_full: list[bool] = []
    real_evaluate = host_admission.evaluate

    def evaluate_with_disk_full(mode, **kwargs):
        if disk_full[0] and kwargs.get("trial_phase") == "locked":
            monkeypatch.setattr(adm, "probe_disk", lambda *_a, **_k: adm.DiskProbe(used_bytes=99, free_bytes=1))
        decision = real_evaluate(mode, **kwargs)
        if disk_full[0] and kwargs.get("trial_phase") is None:
            check_admitted_before_disk_full.append(decision.admitted)
        return decision

    monkeypatch.setattr(host_admission, "evaluate", evaluate_with_disk_full)

    def tick(_seconds):
        monkeypatch.setenv("DISPATCH_MAX_LIVE_WRITE_WORKERS", "1")
        disk_full[0] = True

    def run_real_attempt(payload, brief, own):
        monkeypatch.setenv(queue.TICKET_ENV, own)
        monkeypatch.setattr("sys.stdin", io.TextIOWrapper(io.BytesIO(brief)))
        capsys.readouterr()
        rc = cli.main(payload["argv"], initialize_process=True)
        captured = capsys.readouterr()
        assert rc == 4
        return subprocess.CompletedProcess(payload["argv"], rc, captured.out.encode(), captured.err.encode())

    monkeypatch.setattr(queue.time, "sleep", tick)
    monkeypatch.setattr(queue, "_attempt", run_real_attempt)
    assert _wait_on(monkeypatch, waiting, 0, ticket) == 0

    assert check_admitted_before_disk_full == [True] and queue.tickets() == []
    [record] = store.list_tasks()
    assert (record["task_id"], record["run_nonce"], record["pid"]) == ("probe-job", ticket["run_nonce"], None)
    assert (record["never_started_reason"], record["refusal_reason"]) == ("admission_capacity", "disk_pressure")
    assert display_status(record) == "never_started"
    assert _listed_ids(capsys, "failed") == []
    assert _listed_ids(capsys, "never_started") == ["probe-job"]
    capsys.readouterr()
    assert cli.main(["status", "probe-job", "--run-nonce", ticket["run_nonce"]]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert shown["display_status"] == "never_started"

