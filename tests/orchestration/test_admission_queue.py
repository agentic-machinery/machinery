"""A start refused for host capacity waits in one ordered queue and starts by itself (#2996)."""

from __future__ import annotations

import io
import json
import os
import subprocess
from types import SimpleNamespace

import pytest

from lu_machinery import config
from lu_machinery.dispatcher import admission, cli, host_admission, placement, queue, store
from lu_machinery.dispatcher.types import StartRefusal
from lu_machinery.orchestration import dispatch_admission as adm
from lu_machinery.orchestration import dispatch_isolation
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
    monkeypatch.setattr(config, "DISPATCH_QUEUE_POLL_S", 0.0, raising=False)
    spawned: list[SimpleNamespace] = []

    def spawn(_cmd, **_kwargs):
        process = SimpleNamespace(pid=os.getpid(), stdin=_Pipe())
        spawned.append(process)
        return process, None

    monkeypatch.setattr(dispatch_isolation, "spawn_detached_worker", spawn)
    return SimpleNamespace(tasks=tasks, spawned=spawned)


def _refusal(limit="load", reason=FULL):
    return host_admission.Refused("❌ refused", 3, admission_record={"limits_hit": [limit]}, refusal_reason=reason)


def _submit(task_id, *flags, brief=BRIEF, model="gpt-6.2-sol", mode="workspace-write", refusal=None, target="main"):
    """Run one dispatch through the queue's real hooks up to a refusal; returns what the submitter is told."""
    argv = ["dispatch", "--agent", "codex", "--model", model, "--mode", mode, "--task-id", task_id,
            "--prompt", brief.decode(), *flags]
    args = cli.build_parser().parse_args(argv)
    submission = queue.Submission(argv)
    try:
        submission.bind(args, "codex", task_id, brief)
        with admission.record_refusal(args, "codex", StartRefusal.CAPACITY, submission=submission,
                                      refusal_reason=store.RefusalReason.HOST_PREFLIGHT):
            submission.arrive(args, "codex", target)
            if refusal is not None:
                raise refusal
    except queue.Queued as queued:
        return queued
    return submission


def _retry(monkeypatch, name, refusal):
    monkeypatch.setenv(queue.TICKET_ENV, name)
    monkeypatch.setattr(host_admission, "evaluate", lambda *_a, **_k: SimpleNamespace(admitted=True))
    ticket = json.loads((queue.directory() / name).read_text())
    return _submit(ticket["task_id"], refusal=refusal)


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
    for index, reason in enumerate((store.RefusalReason.DISK_PRESSURE, store.RefusalReason.SUBSCRIPTION_CAPACITY)):
        with pytest.raises(host_admission.Refused):
            _submit(f"no-{index}", brief=b"%d" % index, refusal=_refusal("disk", reason))
    assert not queue.directory().exists() and len(store.list_tasks()) == 2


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
    second = _submit("second", brief=b"2")  # no refusal of its own: the queue is ahead of it
    assert isinstance(second, queue.Queued) and second.ticket["limits"] == ["queue_order"]
    assert [queue.view(ticket)["position"] for ticket in queue.tickets()] == [1, 2]
    # A read-only start does not need the write slot they wait for; a peer with room is used by a pinned one.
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
    again = _retry(monkeypatch, ticket["file"], _refusal("write_workers"))
    assert again.report() == os.EX_TEMPFAIL
    assert queue.TICKET_ENV not in os.environ  # else the worker's own dispatches would claim this ticket
    [now] = queue.tickets()
    assert (now["limits"], now["tries"], now["host_full"]) == (["write_workers"], 1, True)
    _retry(monkeypatch, ticket["file"], _refusal("subscription", store.RefusalReason.SUBSCRIPTION_CAPACITY))
    assert queue.tickets()[0]["host_full"] is False  # still waiting, but in nobody's way
    with pytest.raises(host_admission.Refused):
        _retry(monkeypatch, ticket["file"], _refusal("disk", store.RefusalReason.DISK_PRESSURE))
    assert store.list_tasks() == []  # the waiting process records it, once
    monkeypatch.setattr(queue, "_attempt", lambda *_a: subprocess.CompletedProcess([], 4, b"", b"x\ndisk is full\n"))
    monkeypatch.setattr("sys.stdin", io.StringIO(waiting.spawned[0].stdin.sent.decode()))
    assert queue.main([ticket["file"]]) == 0
    [record] = store.list_tasks()
    assert (record["task_id"], record["run_nonce"], record["status"]) == ("job", ticket["run_nonce"], "failed")
    assert record["refusal_reason"] == "disk_pressure" and record["error"].endswith("disk is full")
    assert adm.is_unspawned_terminal_record(record) and queue.tickets() == []


def test_the_waiting_process_tries_only_in_its_turn_and_ends_when_the_job_started(waiting, monkeypatch):
    """Defect class: a queued start needs someone to run it again, or tries out of turn and passes an earlier one."""
    first = _submit("first", brief=b"1", refusal=_refusal()).ticket
    second = _submit("second", brief=b"2", refusal=_refusal()).ticket
    tries = []

    def attempt(payload, brief, name):
        tries.append((name, brief))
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
    monkeypatch.setattr("sys.stdin", io.StringIO(waiting.spawned[1].stdin.sent.decode()))
    assert queue.main([second["file"]]) == 0
    assert looked == [0, 0, 0, 1] and tries == [(second["file"], b"2")] * 2
    assert queue.tickets() == [] and store.read("second")["status"] == "running"


def test_cancel_drops_a_queued_start_and_its_next_try(waiting, monkeypatch):
    """Defect class: a queued job cannot be stopped, or starts after its submitter cancelled it."""
    ticket = _submit("job", refusal=_refusal()).ticket
    assert queue.find("job", ticket["run_nonce"])["status"] == "queued"
    assert queue.cancel("job", ticket["run_nonce"])["status"] == "cancelled"
    assert queue.find("job") is None and store.read("job", ticket["run_nonce"])["status"] == "cancelled"
    monkeypatch.setenv(queue.TICKET_ENV, ticket["file"])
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
    assert queue._ahead(behind, None) == [ahead]
    queue._save({**ahead, "process_start": "another-boot:1"})
    assert queue._ahead(behind, None) == []
