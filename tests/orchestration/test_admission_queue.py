"""A start refused for host capacity waits in one ordered queue and starts by itself (#2996)."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import io
import json
import os
import subprocess
from types import SimpleNamespace

import pytest

from lu_machinery.dispatcher import admission, cli, host_admission, placement, queue, store, worker
from lu_machinery.dispatcher.providers.claude import model_id
from lu_machinery.dispatcher.types import StartRefusal
from lu_machinery.orchestration import dead_worker_state, dispatch_isolation
from lu_machinery.orchestration import dispatch_admission as adm
from tests.helpers.product_tree import configured_roots as configured_roots

pytestmark = pytest.mark.usefixtures("configured_roots")

BRIEF = b"Map the parser flags."
FULL = store.RefusalReason.HOST_CAPACITY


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
    monkeypatch.setattr(queue.time, "sleep", lambda _seconds: None)
    # The waiting process here is this one, so its liveness can be judged also inside a sandbox's own process view.
    monkeypatch.setattr(dead_worker_state, "INITIAL_PID_NAMESPACE", dead_worker_state._pid_namespace())
    spawned: list[SimpleNamespace] = []

    def spawn(_cmd, **_kwargs):
        process = SimpleNamespace(pid=os.getpid(), stdin=_Pipe())
        spawned.append(process)
        return process, None

    monkeypatch.setattr(dispatch_isolation, "spawn_detached_worker", spawn)
    return SimpleNamespace(tasks=tasks, spawned=spawned)


def _refusal(*limits, reason=FULL):
    return host_admission.Refused("❌ refused", 3, admission_record={"limits_hit": list(limits or ["load"])},
                                  refusal_reason=reason)


def _submit(task_id, *flags, brief=BRIEF, model="gpt-6.2-sol", mode="workspace-write", refusal=None, repo="public",
            decision=None, before=None, meanwhile=None):
    """Run one dispatch through the queue's real hooks up to a refusal; returns what the submitter is told."""
    argv = ["dispatch", "--agent", "codex", "--model", model, "--mode", mode, "--task-id", task_id,
            "--prompt", brief.decode(), *flags]
    args = cli.build_parser().parse_args(argv)
    submission = queue.Submission(argv)
    try:
        submission.bind(args, "codex", repo, task_id, brief)
        with admission.record_refusal(args, "codex", StartRefusal.CAPACITY, submission=submission,
                                      refusal_reason=store.RefusalReason.HOST_PREFLIGHT):
            if before is not None:
                before()
            submission.arrive(args, "codex", decision)
            if (ended := store.read(task_id, missing_ok=True)) is not None:
                worker.retire_unspawned_run(ended)  # as dispatch does for an id whose last run never started
            if meanwhile is not None:
                meanwhile()
            with submission.publishing(args, "main" if decision is None else decision.server):
                if refusal is None:
                    _publish(task_id, submission.run_nonce)
            if refusal is not None:
                raise refusal
    except queue.Queued as queued:
        return queued
    return submission


def _publish(task_id, run_nonce):
    """The hold ``host_admission.reserve`` publishes: from here the start has its capacity."""
    store._write(store.record_path(task_id), {"schema_version": 2, "task_id": task_id, "status": "running", "agent": "codex",
                                              "run_nonce": run_nonce or "own", "pid": os.getpid()}, exclusive=True)


def _own(ticket):
    return f"{ticket['file']}:{ticket['run_nonce']}"


def _retry(monkeypatch, ticket, refusal=None, now=None, **options):
    monkeypatch.setenv(queue.TICKET_ENV, _own(ticket))
    monkeypatch.setattr(host_admission, "evaluate", lambda *_a, **_k: now or SimpleNamespace(admitted=True))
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


@pytest.mark.parametrize(
    ("mode", "probe", "limit"),
    [
        ("workspace-write", adm.HostProbe(64 * 1024**3, 9.0, 1, True), "load"),
        ("read-only", adm.HostProbe(64 * 1024**3, 9.0, 1, True), "load"),
        ("workspace-write", adm.HostProbe(1024**3, 0.0, 1, True), "host_memory"),
        ("workspace-write", adm.HostProbe(64 * 1024**3, 0.0, 1, True), "write_workers"),
    ],
)
def test_a_refusal_names_the_limit_it_hit(tmp_path, monkeypatch, mode, probe, limit):
    """Defect class: every host refusal carries one message, so nobody can tell load from the write-worker cap."""
    monkeypatch.setattr(adm, "probe_host", lambda *_a, **_k: probe)
    cap = 0 if limit == "write_workers" else 9
    decision = adm.evaluate(mode, tmp_path, thresholds=adm.Thresholds(cap, 3.5, 1.5))
    assert decision.limits_hit == (limit,) == tuple(decision.to_record()["limits_hit"])
    assert f"limit hit: {limit}; " in decision.refusal_line()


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
    missing = placement.PlacementError("placement_server_ineligible", "peer: hello_mismatch")
    with pytest.raises(placement.PlacementError):
        _submit("broken", "--server", "peer", brief=b"other", refusal=missing)


def test_a_refusal_waiting_cannot_fix_is_not_queued(waiting):
    """Defect class: a full disk or a subscription limit is queued as if a finished worker could free it."""
    for index, limits in enumerate((["disk", "load"], ["subscription"], ["release_hold"], ["release_pause", "load"])):
        with pytest.raises(host_admission.Refused):
            _submit(f"no-{index}", brief=b"%d" % index, refusal=_refusal(*limits))  # whatever reason it was given
    assert queue.tickets() == [] and len(store.list_tasks()) == 4
    # A host limit is worth waiting for even if another limit is named as the reason.
    both = _refusal("write_workers", "subscription", reason=store.RefusalReason.SUBSCRIPTION_CAPACITY)
    assert _submit("both", refusal=both).ticket["limits"] == ["write_workers", "subscription"]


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


def test_starts_keep_their_order_and_a_new_one_cannot_pass(waiting):
    """Defect class: a start that arrives when capacity frees takes it from one that has waited longer."""
    _submit("oldest", brief=b"1", refusal=_refusal())
    second = _submit("second", brief=b"2")  # it would have been admitted: the queue is ahead of it
    assert isinstance(second, queue.Queued) and second.ticket["limits"] == ["queue_order"]
    assert [queue.view(ticket)["position"] for ticket in queue.tickets()] == [1, 2]
    # A read-only start does not need the write slot they wait for.
    assert isinstance(_submit("reader", brief=b"3", mode="read-only"), queue.Submission)


def test_a_review_goes_first_and_a_subscription_wait_blocks_nobody(waiting, monkeypatch):
    """Defect class: a review waits behind ordinary reads, or one job's empty subscription stops the whole queue."""
    _submit("read", brief=b"1", mode="read-only", refusal=_refusal())
    _submit("review", "--review-profile", "code", brief=b"2", mode="read-only", refusal=_refusal())
    assert [ticket["task_id"] for ticket in queue.tickets()] == ["review", "read"]
    _submit("held", brief=b"3", refusal=_refusal())
    [held] = [ticket for ticket in queue.tickets() if ticket["task_id"] == "held"]
    held["host_full"] = False
    queue._save(held)
    assert isinstance(_submit("later", brief=b"4"), queue.Submission)


def test_a_try_that_is_refused_again_keeps_waiting_and_a_final_refusal_is_recorded_once(waiting, monkeypatch):
    """Defect class: a second refusal drops the job, or a job that can never start waits forever and unreported."""
    ticket = _submit("job", refusal=_refusal("load")).ticket
    again = _retry(monkeypatch, ticket, _refusal("write_workers"))
    assert again.report() == os.EX_TEMPFAIL
    assert queue.TICKET_ENV not in os.environ  # else the worker's own dispatches would claim this ticket
    [now] = queue.tickets()
    assert (now["limits"], now["tries"], now["host_full"]) == (["write_workers"], 1, True)
    _retry(monkeypatch, ticket, _refusal("subscription", reason=store.RefusalReason.SUBSCRIPTION_CAPACITY))
    assert queue.tickets()[0]["host_full"] is False  # still waiting, but in nobody's way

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


def test_the_waiting_process_tries_only_in_its_turn_and_ends_when_the_job_started(waiting, monkeypatch):
    """Defect class: a queued start needs someone to run it again, or tries out of turn and passes an earlier one."""
    first = _submit("first", brief=b"1", refusal=_refusal()).ticket
    second = _submit("second", brief=b"2", refusal=_refusal()).ticket
    tries = []

    def attempt(_payload, brief, own):
        tries.append((own, brief))
        if len(tries) == 1:
            return subprocess.CompletedProcess([], os.EX_TEMPFAIL, b"", b"")
        store._write(store.record_path("second"), {"schema_version": 2, "task_id": "second", "status": "running",
                                                   "run_nonce": second["run_nonce"], "pid": os.getpid()}, exclusive=True)
        return subprocess.CompletedProcess([], 0, b"", b"")

    looked = []

    def sleep(_seconds):
        looked.append(len(tries))
        if len(looked) == 3:
            queue.cancel("first", first["run_nonce"])

    monkeypatch.setattr(queue, "_attempt", attempt)
    monkeypatch.setattr(queue.time, "sleep", sleep)
    assert _wait_on(monkeypatch, waiting, 1, second) == 0
    assert looked == [0, 0, 0, 1] and tries == [(_own(second), b"2")] * 2
    assert queue.tickets() == [] and store.read("second")["status"] == "running"


def test_cancel_drops_a_queued_start_and_its_next_try(waiting, monkeypatch):
    """Defect class: a queued job cannot be stopped, or starts after its submitter cancelled it."""
    ticket = _submit("job", refusal=_refusal()).ticket
    assert queue.find("job", ticket["run_nonce"])["status"] == "queued"
    assert queue.cancel("job", ticket["run_nonce"])["status"] == "cancelled"
    assert queue.find("job") is None and store.read("job", ticket["run_nonce"])["status"] == "cancelled"
    monkeypatch.setenv(queue.TICKET_ENV, _own(ticket))
    with pytest.raises(ValueError, match="queue_ticket_gone"):
        queue.Submission([])


def test_a_start_whose_waiting_process_died_is_reported_and_blocks_nobody(waiting):
    """Defect class: after a reboot the queue holds a dead entry that blocks later starts, and its submitter waits on."""
    ticket = _submit("lost", refusal=_refusal()).ticket
    queue._save({**ticket, "process_start": "another-boot:1"})
    assert isinstance(_submit("next", brief=b"next"), queue.Submission)
    record = store.read("lost", ticket["run_nonce"])
    assert record["status"] == "failed" and "queue_waiter_lost" in record["error"]
    # A waiting process only looks at the line, so a dead entry must not hold it there until someone cleans up.
    [ahead, behind] = [_submit(name, brief=name.encode(), refusal=_refusal()).ticket for name in ("ahead", "behind")]
    assert queue._ahead(behind, ["main"]) == [ahead]
    queue._save({**ahead, "process_start": "another-boot:1"})
    assert queue._ahead(behind, ["main"]) == []


def test_another_spelling_of_the_same_job_joins_it(waiting):
    """Defect class: a job repeated with a model alias or an upper-case head waits, and later runs, twice."""
    newest = model_id("opus")
    _submit("plain", "--pinned-head", "AB" * 20, model="opus", refusal=_refusal())
    assert _submit("spelled", "--pinned-head", "ab" * 20, model=newest, refusal=_refusal()).joined
    assert not _submit("elsewhere", "--pinned-head", "ab" * 20, model=newest, repo="other", refusal=_refusal()).joined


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

    # A lost run may be relaunched under its id, so this try must notice before it retires the record.
    when = "meanwhile" if end == "cancelled" else "before"
    assert _retry(monkeypatch, old, **{when: replace}).again  # its process then finds no ticket of its own
    [new] = queue.tickets()
    assert (new["task_id"], new["limits"], new["tries"]) == ("new", ["write_workers"], 0)
    assert store.read("old")["status"] == end


def test_the_last_check_and_the_start_are_one_step(waiting):
    """Defect class: two copies pass the early checks together, one queues, the other starts, and the job runs twice."""
    copy = _submit("copy", meanwhile=lambda: _submit("first", refusal=_refusal()))
    assert copy.joined and copy.ticket["task_id"] == "first" and store.read("copy", missing_ok=True) is None
    queue.cancel("first")

    def an_earlier_one_queues():
        queue._save({**_submit("earlier", brief=b"earlier", refusal=_refusal()).ticket, "order": 0})

    late = _submit("late", brief=b"late", meanwhile=an_earlier_one_queues)
    assert late.ticket["limits"] == ["queue_order"] and store.read("late", missing_ok=True) is None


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
            gate=submission.publishing(args, "main")):
        pass
    assert locked == [True]
    assert isinstance(_submit("next", brief=b"next", refusal=_refusal()), queue.Queued)  # and released with it


def test_a_job_that_got_its_capacity_holds_nobody_back(waiting, monkeypatch):
    """Defect class: a started job still counts as waiting while its worktree is made, so the next one stays put."""
    ticket = _submit("job", refusal=_refusal()).ticket
    _retry(monkeypatch, ticket)
    assert store.read("job")["run_nonce"] == ticket["run_nonce"] and queue.tickets()[0]["host_full"] is False
    assert len(queue.tickets()) == 1 and isinstance(_submit("next", brief=b"next"), queue.Submission)


def test_a_lost_run_relaunched_under_its_id_stays_ended(waiting, monkeypatch):
    """Defect class: a try sees no record, because a relaunch just moved it aside, and starts the ended run."""
    old = _submit("job", refusal=_refusal()).ticket

    def lost_and_moved_aside():
        queue._save({**old, "process_start": "another-boot:1"})
        assert queue.find("job") is None
        worker.retire_unspawned_run(store.read("job"))

    assert _retry(monkeypatch, old, meanwhile=lost_and_moved_aside).again
    assert store.read("job", missing_ok=True) is None


def test_a_cancel_while_the_tree_is_made_stops_the_start_before_its_worker(waiting, monkeypatch):
    """Defect class: cancel is refused between the reservation and the worker, and the job runs after it."""
    ticket = _submit("job", refusal=_refusal()).ticket
    submission = _retry(monkeypatch, ticket)
    assert queue.cancel("job")["cancelling"] is True
    with pytest.raises(ValueError, match="cancelled while queued"):
        submission.launching()
    # Its hold is discarded with the failed try; the waiting process then ends the job as cancelled.
    store.record_path("job").unlink()
    monkeypatch.setattr(queue, "_attempt", lambda *_a: pytest.fail("a cancelled start was tried again"))
    assert _wait_on(monkeypatch, waiting, 0, ticket) == 0
    assert store.read("job")["status"] == "cancelled" and queue.tickets() == []


def test_a_cancel_after_the_worker_was_handed_over_goes_to_the_task(waiting, monkeypatch):
    """Defect class: the last look and the cancel miss each other, so a late cancel stops nothing."""
    submission = _retry(monkeypatch, _submit("job", refusal=_refusal()).ticket)
    submission.launching()
    assert queue.cancel("job") is None


def test_a_setup_failure_that_leaves_a_tree_ends_the_start_with_that_failure(waiting, monkeypatch, tmp_path):
    """Defect class: the record of such a start stays "spawning" until a cleanup reports a crash instead."""
    ticket = _submit("job", refusal=_refusal()).ticket
    submission = _retry(monkeypatch, ticket)
    hold = {**store.read("job"), "status": "spawning", "admission_hold": {"id": "h"}, "worktree_path": str(tmp_path),
            "started_at": store.now(), "repo": "public", "pid": None}
    store._write(store.record_path("job"), hold)
    args = cli.build_parser().parse_args(["dispatch", "--agent", "codex", "--model", "m", "--mode", "read-only", "--prompt", "x"])
    with pytest.raises(ValueError, match="checkout failed"), admission.record_refusal(
            args, "codex", StartRefusal.SETUP, task_id="job", hold=hold, submission=submission):
        raise ValueError("checkout failed")
    [record] = store.list_tasks()
    assert (record["task_id"], record["status"], record["never_started_reason"]) == ("job", "failed", "setup_refusal")
    assert "checkout failed" in record["error"]


@pytest.mark.parametrize("scaler", [None, object()])
def test_a_waiting_writer_reaches_the_check_that_can_raise_the_limit(waiting, monkeypatch, scaler):
    """Defect class: the queue's own early look refuses at the stored limit, so the write scaler never samples."""
    ticket = _submit("job", refusal=_refusal("write_workers")).ticket
    monkeypatch.setattr(adm, "load_thresholds", lambda: SimpleNamespace(write_scaler=scaler))
    full = adm.AdmissionDecision("workspace-write", False, failures=(adm.LimitFailure("write_workers", "full"),))
    result = _retry(monkeypatch, ticket, decision=None, now=full)
    assert isinstance(result, queue.Queued if scaler is None else queue.Submission)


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
        monkeypatch.setattr(queue, "_alive", lambda _ticket: False)
        assert queue.find("job")["waiter_alive"] is False
        assert queue.find("job") is None and "queue_waiter_lost" in store.read("job")["error"]
    else:
        monkeypatch.setattr(queue, "_attempt", lambda *_a: subprocess.CompletedProcess([], 2, b"", b"no such model\n"))
        assert _wait_on(monkeypatch, waiting, 0, ticket) == 0
        assert store.read("job")["error"].endswith("no such model")
    assert failures and queue.tickets() == []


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
    _submit("both", brief=b"4", refusal=_refusal(), decision=_placed("main", "peer"))
    assert _submit("pinned", "--server", "peer", brief=b"5", decision=_placed("peer")).ticket["limits"] == ["queue_order"]


@pytest.mark.parametrize("mode", ["workspace-write", "read-only"])
def test_placement_passes_over_a_server_an_earlier_start_waits_for(waiting, mode):
    """Defect class: a small job is sent again and again to the peer a bigger one waits for, while main has room."""
    _submit("big", "--server", "peer", brief=b"1",
            refusal=placement.PlacementError("placement_server_ineligible", "peer: does_not_fit"))
    argv = ["dispatch", "--agent", "codex", "--model", "gpt-6.2-sol", "--mode", mode, "--prompt", "x"]
    small = queue.Submission(argv)
    small.bind(cli.build_parser().parse_args(argv), "codex", "public", "small", b"x")
    room = placement.Snapshot("peer", 0, True, 8, classes=frozenset({"c"}), memory_psi_some_avg10=0.0,
                              memory_psi_some_avg60=0.0, memory_psi_some_avg300=0.0, memory_psi_age_s=0.0)
    decision = placement.place(placement.PlacementSettings(enabled=True), task_class=placement.ClassReserve("c", 1),
                               snapshots=lambda: {"peer": room}, quarantined=lambda _: False, now=0, awaited=small.awaited())
    # A reader does not compete with the writer that waits, so the peer stays its first choice.
    assert (decision.server, decision.refused) == (
        ("main", {"peer": "queue_order"}) if mode == "workspace-write" else ("peer", {}))


@pytest.mark.parametrize("flags", [("--force-admission", "operator order"), ("--no-queue",)])
def test_a_start_that_must_run_at_once_or_not_at_all_is_never_queued(waiting, flags):
    """Defect class: a caller that plans on an immediate start is told "started" and its job runs hours later."""
    with pytest.raises(host_admission.Refused):
        _submit("now", *flags, refusal=_refusal("memory_pressure"))
    assert queue.tickets() == [] and [record["status"] for record in store.list_tasks()] == ["failed"]
    _submit("waits", brief=b"other", refusal=_refusal())
    if flags[0] == "--no-queue":  # only force passes the line
        with pytest.raises(host_admission.Refused, match="queue_order"):
            _submit("passes", *flags)
    else:
        assert isinstance(_submit("passes", *flags), queue.Submission)


def test_the_limit_is_the_servers_answer_and_not_the_phase(waiting):
    """Defect class: a peer slot lost to a parallel start is reported as slot_reservation, which names no limit."""
    lost = placement.PlacementError("placement_server_ineligible", "peer: does_not_fit")
    lost.refusal_reason = store.RefusalReason.SLOT_RESERVATION
    assert _submit("raced", refusal=lost, decision=_placed("peer")).ticket["limits"] == ["does_not_fit"]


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


def test_programs_that_stop_waiting_do_not_leave_a_queued_start_behind(tmp_path):
    """Defect class: a canary or evaluation case starts after its caller gave up, and its result is collected by nobody."""
    from lu_machinery.bakeoff import review_eval
    from lu_machinery.ops import tool_readiness
    from lu_machinery.review.planted_defects import runner

    brief, seat = tmp_path / "brief.md", SimpleNamespace(agent="codex", model="m", effort="high")
    case = SimpleNamespace(task_family="code", risk="low")
    config = tool_readiness.load_config()
    plan = {"agent": "codex", "model": "m", "effort": "high", "review_role": True}
    evalset = SimpleNamespace(protocol={"seats": {"s": plan}, "repositories": {"r": "machinery"},
                                        "limits": {"review_hard_timeout_s": 600, "judge_hard_timeout_s": 600}})
    item = SimpleNamespace(seat="s", entry={"head_sha": "a" * 40, "repository": "r"})
    commands = [
        tool_readiness._launch_args(config, config.seats[0], "main", "t", brief, (1, None)),
        runner.dispatch_argv(seat, case, brief, "t", hard_timeout=600), runner.judge_argv(seat, brief, "t", hard_timeout=600),
        review_eval.review_argv(evalset, item, brief, "t"), review_eval.judge_argv(evalset, plan, "t", brief),
    ]
    parser = cli.build_parser()
    assert all(parser.parse_args(argv[argv.index("dispatch"):]).no_queue for argv in commands)
